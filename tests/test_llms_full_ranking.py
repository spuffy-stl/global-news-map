"""SMA-1061: /llms-full.txt ranks each country like its country page
(SMA-1054 ranking: opinion deferral, category boosts, corroboration /
near-duplicate merging) instead of pure recency."""
from datetime import datetime, timedelta, timezone

from app import config, db, main
from tests.test_ranking import _DBCase

C = "El Salvador"
OTHER = "Guatemala"


def _seed(country, title, source, hours, categories=None, n=0):
    cont, region = next((c["slug"], r["slug"]) for c, r, ct in config.iter_countries()
                        if ct["name"] == country)
    db.upsert_headline(
        cont, region, country, title, "Summary of %s." % title,
        "https://%s.example/%d-%s" % (source.lower().replace(" ", ""), n, abs(hash(title))),
        source,
        (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(),
        categories=categories)


class LlmsFullRankingTest(_DBCase):
    def setUp(self):
        super().setUp()
        db.init_db()

    def seed_fixture(self):
        # Under pure recency the top 3 would be: the opinion column (0.5h),
        # then the budget story and its near-duplicate from another outlet
        # (1h / 1.5h) — one story twice, plus an opinion piece.
        _seed(C, "Columna: el país que queremos construir juntos", "Diario A", 0.5,
              "opinión")
        _seed(C, "Asamblea Legislativa aprueba presupuesto 2027 de $9,600 millones",
              "Diario B", 1)
        _seed(C, "Asamblea aprueba el presupuesto de 2027 por $9,600 millones",
              "Diario C", 1.5)
        _seed(C, "Gobierno inaugura nuevo hospital nacional en San Miguel", "Diario A", 4,
              "nacionales")
        _seed(C, "Tormenta tropical deja lluvias intensas en la zona oriental", "Diario D", 5)
        _seed(OTHER, "Congreso guatemalteco discute reforma electoral", "Prensa G", 2)

    def test_ranked_news_before_opinion_and_duplicates(self):
        self.seed_fixture()
        by_country = db.get_headlines_by_country(3)
        titles = [r["title"] for r in by_country[C]]
        self.assertEqual(len(titles), 3)
        self.assertNotIn("Columna: el país que queremos construir juntos", titles)
        budget = [t for t in titles if "presupuesto" in t]
        self.assertEqual(len(budget), 1, titles)  # near-duplicates merged
        self.assertIn("Gobierno inaugura nuevo hospital nacional en San Miguel", titles)
        # Same order the country page shows.
        page = [r["title"] for r in db.get_headlines("country", C, limit=3)]
        self.assertEqual(titles, page)
        self.assertEqual([r["title"] for r in by_country[OTHER]],
                         ["Congreso guatemalteco discute reforma electoral"])

    def test_internal_fields_stripped(self):
        self.seed_fixture()
        for rows in db.get_headlines_by_country(3).values():
            for row in rows:
                for key in ("categories", "title_norm", "_opinion"):
                    self.assertNotIn(key, row)
                for key in ("title", "source", "url", "published_at"):
                    self.assertIn(key, row)

    def test_thin_country_still_backfills_opinion(self):
        _seed(C, "Editorial: una mirada al futuro del transporte público", "Diario A", 0.5,
              "editorial")
        _seed(C, "Gobierno inaugura nuevo hospital nacional en San Miguel", "Diario B", 3)
        titles = [r["title"] for r in db.get_headlines_by_country(3)[C]]
        self.assertEqual(titles, ["Gobierno inaugura nuevo hospital nacional en San Miguel",
                                  "Editorial: una mirada al futuro del transporte público"])

    def test_llms_full_output_shape(self):
        self.seed_fixture()
        text = main.llms_full_txt().body.decode("utf-8")
        self.assertIn("#### El Salvador — https://globalnewsmap.net/country/el-salvador", text)
        block = text.split("#### El Salvador — ")[1].split("\n#### ")[0]
        items = [l for l in block.splitlines() if l.startswith("- ")]
        self.assertEqual(len(items), 3)
        self.assertNotIn("Columna:", block)
        self.assertEqual(sum("presupuesto" in l for l in items), 1)
