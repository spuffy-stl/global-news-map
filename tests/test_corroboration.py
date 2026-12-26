"""SMA-1054 PR C: cross-source corroboration boost + near-duplicate merge."""
import unittest
from urllib.parse import quote
from xml.sax.saxutils import escape

from app import corroboration, db, ranking
from tests.test_ranking import NOW, _DBCase, _ago_rfc, _row

C = "El Salvador"


def _r(hours, title, source, categories=None, country=C):
    return _row(hours, categories, title=title, source=source, country=country)


def _titles(rows):
    return [r["title"] for r in rows]


def _rss(slug, items):
    body = "".join(
        "<item><title>{0}</title><link>https://{1}.example/{2}</link>"
        "<pubDate>{3}</pubDate>{4}</item>".format(
            escape(title), slug, quote(title), _ago_rfc(h),
            "".join("<category>%s</category>" % c for c in cats))
        for title, h, cats in items)
    return ("<?xml version='1.0'?><rss version='2.0'><channel><title>T</title>"
            + body + "</channel></rss>").encode()


class SimilarityTest(unittest.TestCase):
    def match(self, a, b, country=C):
        return corroboration.similar(corroboration.title_tokens(a, country),
                                     corroboration.title_tokens(b, country))

    def test_tokens(self):
        toks = corroboration.title_tokens(
            "Asamblea aprueba presupuesto de $9,600 millones para 2027 en El Salvador", C)
        self.assertEqual(toks, {"asamblea", "aprueba", "presupuesto", "9,600",
                                "millone", "2027"})

    def test_paraphrases_match(self):
        pairs = [
            ("Asamblea Legislativa aprueba presupuesto 2027 de $9,600 millones",
             "Asamblea aprueba el presupuesto de 2027 por $9,600 millones"),
            ("Sismo de magnitud 5.8 sacude la costa de El Salvador",
             "Sismo de 5.8 sacude costa salvadoreña"),
            ("ÚLTIMA HORA: Bukele anuncia nuevo ministro de Hacienda",
             "Bukele nombra a nuevo ministro de Hacienda"),
        ]
        for a, b in pairs:
            with self.subTest(a=a):
                self.assertTrue(self.match(a, b))

    def test_hard_negatives(self):
        pairs = [
            # same team, different match
            ("Alianza vence 2-1 a FAS en el Cuscatlán",
             "Alianza cae 0-1 ante Águila en el Cuscatlán"),
            ("Alianza FAS empatan en la final del Apertura 2026",
             "Alianza FAS jugarán la final del Clausura 2027"),
            # same city, different incident
            ("Incendio en San Salvador deja dos muertos",
             "Tiroteo en San Salvador deja un herido"),
            ("Accidente en carretera a San Miguel deja tres heridos",
             "Capturan a pandilleros en San Miguel"),
            # same institution, different story
            ("Asamblea aprueba presupuesto de 2027",
             "Asamblea elige nuevos magistrados de la Corte Suprema"),
        ]
        for a, b in pairs:
            with self.subTest(a=a):
                self.assertFalse(self.match(a, b))

    def test_translated_titles(self):
        # Enough proper nouns carry over -> match.
        self.assertTrue(self.match("Bukele y Petro firman acuerdo comercial en Bogotá",
                                   "Bukele and Petro sign trade deal in Bogota acuerdo"))
        # Too little shared vocabulary -> gracefully stay separate.
        self.assertFalse(self.match("Sismo de magnitud 5.8 sacude la costa salvadoreña",
                                    "Magnitude 5.8 earthquake shakes Salvadoran coast"))

    def test_weak_paraphrase_stays_separate(self):
        # Only 2 shared tokens: conservative by design (no merge, no boost).
        self.assertFalse(self.match("Sismo de magnitud 5.8 sacude la costa de El Salvador",
                                    "Fuerte sismo de 5.8 se siente en El Salvador"))

    def test_short_titles_never_match(self):
        self.assertFalse(self.match("Bukele habla", "Bukele habla"))

    def test_boost_units(self):
        self.assertEqual(corroboration.boost_for(1), 0.0)
        self.assertEqual(corroboration.boost_for(2), 0.75)
        self.assertEqual(corroboration.boost_for(3), 1.0)
        self.assertEqual(corroboration.boost_for(9), corroboration.BOOST_CAP)


class CorroborateTest(unittest.TestCase):
    STORY = ["Asamblea aprueba presupuesto 2027 de $9,600 millones",
             "Asamblea Legislativa aprueba presupuesto 2027 por $9,600 millones",
             "Aprueban presupuesto 2027 de $9,600 millones en la Asamblea"]

    def test_corroborated_beats_single_similar_age(self):
        rows = [_r(2, "Capturan a pandilleros en San Miguel tras operativo", "A"),
                _r(3, self.STORY[0], "B"), _r(4, self.STORY[1], "C")]
        out = corroboration.corroborate(rows, NOW)
        self.assertEqual(_titles(out)[0], self.STORY[0])
        self.assertEqual(len(out), 2)

    def test_corroboration_does_not_beat_much_fresher(self):
        rows = [_r(1, "Capturan a pandilleros en San Miguel tras operativo", "A"),
                _r(30, self.STORY[0], "B"), _r(31, self.STORY[1], "C")]
        out = corroboration.corroborate(rows, NOW)
        self.assertEqual(_titles(out)[0], "Capturan a pandilleros en San Miguel tras operativo")

    def test_near_dupes_merged_to_best_scored(self):
        rows = [_r(1, self.STORY[0], "A"),
                _r(3, self.STORY[1], "B", categories="portada"),
                _r(2, self.STORY[2], "C")]
        out = corroboration.corroborate(rows, NOW)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["source"], "B")  # front-page version wins

    def test_three_sources_outrank_two(self):
        two = ["Tormenta tropical Pilar provoca inundaciones en La Libertad",
               "Inundaciones en La Libertad por tormenta tropical Pilar"]
        rows = [_r(2, two[0], "A"), _r(2, two[1], "B")]
        rows += [_r(2.5, t, s) for t, s in zip(self.STORY, "CDE")]
        out = corroboration.corroborate(rows, NOW)
        self.assertEqual(_titles(out), [self.STORY[0], two[0]])

    def test_same_source_repost_merges_without_boost(self):
        rows = [_r(2, "Capturan a pandilleros en San Miguel tras operativo", "A"),
                _r(3, self.STORY[0], "B"), _r(3.5, self.STORY[1], "B")]
        out = corroboration.corroborate(rows, NOW)
        self.assertEqual(_titles(out), ["Capturan a pandilleros en San Miguel tras operativo",
                                        self.STORY[0]])

    def test_other_country_does_not_corroborate(self):
        rows = [_r(2, "Capturan a pandilleros en San Miguel tras operativo", "A"),
                _r(3, self.STORY[0], "B"),
                _r(4, self.STORY[1], "C", country="Honduras")]
        out = corroboration.corroborate(rows, NOW)
        self.assertEqual(len(out), 3)
        self.assertEqual(_titles(out)[0], "Capturan a pandilleros en San Miguel tras operativo")

    def test_opinion_not_clustered(self):
        rows = [_r(1, self.STORY[0], "A"),
                _r(1, "Opinión: " + self.STORY[1], "B", categories="opinión")]
        out = corroboration.corroborate(rows, NOW)
        self.assertEqual(len(out), 2)

    def test_no_chaining_through_leader(self):
        a = "Gobierno anuncia plan de seguridad para Soyapango y Apopa"
        b = "Plan de seguridad para Soyapango y Apopa incluye 5,000 soldados"
        c = "Llegan 5,000 soldados a Apopa para cerco militar"
        rows = [_r(1, a, "A"), _r(2, b, "B"), _r(3, c, "C")]
        t = {k: corroboration.title_tokens(v, C) for k, v in (("a", a), ("b", b), ("c", c))}
        self.assertTrue(corroboration.similar(t["a"], t["b"]))
        self.assertFalse(corroboration.similar(t["a"], t["c"]))
        self.assertEqual(len(corroboration.corroborate(rows, NOW)), 2)

    def test_uncorroborated_pool_keeps_rank_order(self):
        rows = [_r(h, "Noticia-%d" % h, "S%d" % (h % 3)) for h in range(10)]
        self.assertEqual(corroboration.corroborate(rows, NOW), ranking.rank(rows, NOW))

    def test_large_pool_guard(self):
        rows = [_r(i * 0.01, "Historia numero %d distinta de las demas" % i, "S")
                for i in range(corroboration.MAX_CLUSTER_ROWS + 50)]
        out = corroboration.corroborate(rows, NOW)
        self.assertEqual(len(out), len(rows))


class PanelCorroborationTest(_DBCase):
    def feeds(self, by_source):
        return {"https://%s.example/rss" % s.lower(): (s, _rss(s.lower(), items))
                for s, items in by_source.items()}

    def test_country_panel_merges_and_boosts(self):
        self.crawl(self.feeds({
            "A": [("Capturan a pandilleros en San Miguel tras operativo", 2, []),
                  ("Asamblea aprueba presupuesto 2027 de $9,600 millones", 3, [])],
            "B": [("Asamblea Legislativa aprueba presupuesto 2027 por $9,600 millones", 3.5, []),
                  ("Incendio en San Salvador deja dos muertos", 4, [])],
            "C": [("Tiroteo en San Salvador deja un herido", 4.5, [])],
        }))
        titles = _titles(db.get_headlines("country", C, limit=10))
        self.assertEqual(titles[0], "Asamblea aprueba presupuesto 2027 de $9,600 millones")
        self.assertNotIn("Asamblea Legislativa aprueba presupuesto 2027 por $9,600 millones", titles)
        self.assertIn("Incendio en San Salvador deja dos muertos", titles)
        self.assertIn("Tiroteo en San Salvador deja un herido", titles)
        self.assertEqual(len(titles), 4)

    def test_world_list_merges(self):
        self.crawl(self.feeds({
            "A": [("Asamblea aprueba presupuesto 2027 de $9,600 millones", 3, [])],
            "B": [("Asamblea Legislativa aprueba presupuesto 2027 por $9,600 millones", 3.5, [])],
        }))
        self.assertEqual(len(db.get_top_headlines(limit=15)), 1)

    def test_opinion_and_diversity_still_hold(self):
        self.crawl(self.feeds({
            "A": [("A-front-%d" % i, 1 + i * 0.1, ["Portada"]) for i in range(8)]
                 + [("Columna sobre presupuesto 2027 de $9,600 millones", 0.5, ["Opinión"])],
            "B": [("B-plain-%d" % i, 5 + i, []) for i in range(4)],
        }))
        titles = _titles(db.get_headlines("country", C, limit=10))
        self.assertGreaterEqual(sum(t.startswith("B-") for t in titles), 4)
        self.assertNotIn("Columna sobre presupuesto 2027 de $9,600 millones", titles)


if __name__ == "__main__":
    unittest.main()
