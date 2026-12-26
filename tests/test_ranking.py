"""SMA-1054: feed categories are stored and drive headline scoring —
front-page beats a newer opinion column, national beats sport at similar
age, recency still matters, opinion still backfills a thin pool.

Offline: inline RSS/Atom through a patched fetch into a throwaway SQLite
file.

Run: python -m unittest discover -s tests -t .
"""
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import feedparser

from app import config, crawler, db, ranking

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _row(hours, categories=None, **kw):
    row = {"published_at": (NOW - timedelta(hours=hours)).isoformat(),
           "fetched_at": NOW.isoformat(), "categories": categories}
    row.update(kw)
    return row


class CategoryParsingTest(unittest.TestCase):
    def test_rss_categories(self):
        feed = feedparser.parse(
            "<?xml version='1.0'?><rss version='2.0'><channel><item>"
            "<title>T</title><link>https://x.example/1</link>"
            "<category>Nacionales</category><category>  Política </category>"
            "<category>nacionales</category></item></channel></rss>")
        self.assertEqual(ranking.entry_categories(feed.entries[0]),
                         "nacionales|política")

    def test_atom_term_and_label(self):
        feed = feedparser.parse(
            "<?xml version='1.0'?><feed xmlns='http://www.w3.org/2005/Atom'>"
            "<entry><title>T</title><link href='https://x.example/1'/>"
            "<category term='opinion' label='Opinión'/></entry></feed>")
        self.assertEqual(ranking.entry_categories(feed.entries[0]), "opinion|opinión")

    def test_no_categories_is_none(self):
        self.assertIsNone(ranking.entry_categories({}))
        self.assertIsNone(ranking.normalize_categories(["", "  "]))

    def test_pipe_and_limits(self):
        self.assertEqual(ranking.normalize_categories(["a|b"]), "a b")
        many = ranking.normalize_categories(["c%d" % i for i in range(30)])
        self.assertEqual(len(many.split("|")), ranking.MAX_CATEGORIES)


class ClassifyTest(unittest.TestCase):
    def test_opinion_accent_insensitive(self):
        for cat in ("Opinión", "OPINION", "Opinião", "Éditorial", "Artículos",
                    "Columnas", "Columna", "Opinion pieces", "Op-Ed"):
            self.assertTrue(ranking.classify(ranking.normalize_categories([cat]))["opinion"], cat)

    def test_not_opinion(self):
        for cat in ("Nacionales", "Deportes", "Distribución", "Tribunal"):
            self.assertFalse(ranking.classify(ranking.normalize_categories([cat]))["opinion"], cat)

    def test_prominence(self):
        for cat in ("Portada", "Titular principal", "Front page", "top-stories",
                    "Destaque", "Manchete", "À la une", "Une", "Principal"):
            self.assertTrue(ranking.classify(ranking.normalize_categories([cat]))["prominent"], cat)
        # "une"/"principal" are whole-category only; no substring hits.
        for cat in ("Tribune de Genève", "Liga principal de fútbol", "Fortune"):
            self.assertFalse(ranking.classify(ranking.normalize_categories([cat]))["prominent"], cat)

    def test_sections(self):
        cases = {"Política": "national", "Economía": "national", "Économie": "national",
                 "Sucesos": "incident", "Fútbol": "sport", "Esporte": "sport",
                 "Espectáculos": "entertainment"}
        for cat, sec in cases.items():
            self.assertEqual(ranking.classify(ranking.normalize_categories([cat]))["sections"],
                             {sec}, cat)


class ScoreOrderTest(unittest.TestCase):
    def _order(self, rows):
        return [r["id"] for r in ranking.rank(rows, NOW)]

    def test_front_page_6h_beats_opinion_1h(self):
        rows = [_row(1, "opinión", id="op"), _row(6, "portada", id="fp")]
        self.assertEqual(self._order(rows), ["fp", "op"])

    def test_national_beats_sport_similar_age(self):
        rows = [_row(3, "deportes", id="sport"), _row(4, "nacionales", id="nat")]
        self.assertEqual(self._order(rows), ["nat", "sport"])

    def test_national_beats_incident_beats_sport(self):
        rows = [_row(2, "deportes", id="s"), _row(2, "sucesos", id="i"),
                _row(2, "política", id="n")]
        self.assertEqual(self._order(rows), ["n", "i", "s"])

    def test_recency_still_matters(self):
        rows = [_row(48, "nacionales", id="old"), _row(2, None, id="new")]
        self.assertEqual(self._order(rows), ["new", "old"])
        rows = [_row(40, "portada", id="oldfp"), _row(2, None, id="new")]
        self.assertEqual(self._order(rows), ["new", "oldfp"])

    def test_uncategorized_keeps_recency_order(self):
        rows = [_row(h, None, id=h) for h in (5, 1, 30, 2)]
        self.assertEqual(self._order(rows), [1, 2, 5, 30])

    def test_extra_term_hook(self):
        rows = [_row(1, None, id="a"), _row(3, None, id="b")]
        self.assertEqual(
            [r["id"] for r in ranking.rank(rows, NOW, extra=lambda r: 1.0 if r["id"] == "b" else 0)],
            ["b", "a"])


def _ago_rfc(hours):
    from email.utils import format_datetime
    return format_datetime(datetime.now(timezone.utc) - timedelta(hours=hours))


def _rss(items):
    body = "".join(
        "<item><title>{0}</title><link>https://ex.example/{0}</link>"
        "<pubDate>{1}</pubDate>{2}</item>".format(
            title, _ago_rfc(h), "".join("<category>%s</category>" % c for c in cats))
        for title, h, cats in items)
    return ("<?xml version='1.0'?><rss version='2.0'><channel><title>T</title>"
            + body + "</channel></rss>").encode()


class _DBCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def crawl(self, feeds):
        """feeds: {url: (source_name, rss_bytes)} all for El Salvador."""
        db.init_db()
        cfg = [{"url": u, "name": n, "subscribers": [{
            "continent": "north-america", "region": "central-america",
            "country": "El Salvador", "source_name": n}]} for u, (n, _) in feeds.items()]
        with mock.patch.object(config, "iter_feeds", return_value=cfg), \
                mock.patch.object(crawler, "_fetch", side_effect=lambda f: feeds[f["url"]][1]), \
                mock.patch.object(crawler.time, "sleep"):
            crawler.crawl_all()


class StorageTest(_DBCase):
    def test_crawl_stores_categories(self):
        self.crawl({"https://a.example/rss": ("A", _rss([
            ("Story-one", 1, ["Nacionales", "Política"]), ("Story-two", 2, [])]))})
        conn = sqlite3.connect(db.DB_PATH)
        got = dict(conn.execute("SELECT title, categories FROM headlines").fetchall())
        conn.close()
        self.assertEqual(got, {"Story-one": "nacionales|política", "Story-two": None})

    def test_migration_adds_column_to_old_db(self):
        os.makedirs(self.tmp, exist_ok=True)
        conn = sqlite3.connect(db.DB_PATH)
        conn.execute(
            "CREATE TABLE headlines (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " continent TEXT NOT NULL, region TEXT NOT NULL, country TEXT NOT NULL,"
            " title TEXT NOT NULL, summary TEXT, url TEXT NOT NULL, source TEXT,"
            " published_at TEXT, fetched_at TEXT NOT NULL, title_norm TEXT,"
            " image_url TEXT, UNIQUE(url, country))")
        conn.execute(
            "INSERT INTO headlines (continent, region, country, title, url, fetched_at)"
            " VALUES ('north-america','central-america','El Salvador','Old','https://o/1',?)",
            (datetime.now(timezone.utc).isoformat(),))
        conn.commit()
        conn.close()
        db.init_db()
        db.init_db()  # idempotent
        conn = sqlite3.connect(db.DB_PATH)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(headlines)")]
        val = conn.execute("SELECT categories FROM headlines").fetchone()[0]
        conn.close()
        self.assertIn("categories", cols)
        self.assertIsNone(val)
        self.assertEqual(len(db.get_headlines("country", "El Salvador")), 1)

    def test_recrawl_backfills_categories(self):
        db.init_db()
        args = ("north-america", "central-america", "El Salvador", "T1", "",
                "https://b.example/1", "B", None)
        db.upsert_headline(*args)
        db.upsert_headline(*args, categories="portada")
        conn = sqlite3.connect(db.DB_PATH)
        val = conn.execute("SELECT categories FROM headlines").fetchone()[0]
        conn.close()
        self.assertEqual(val, "portada")

    def test_categories_not_in_api_rows(self):
        self.crawl({"https://a.example/rss": ("A", _rss([("S", 1, ["Portada"])]))})
        row = db.get_headlines("country", "El Salvador")[0]
        self.assertNotIn("categories", row)
        self.assertNotIn("categories", db.get_top_headlines()[0])


class PanelTest(_DBCase):
    def test_panel_order(self):
        self.crawl({
            "https://a.example/rss": ("A", _rss([
                ("Columna-reciente", 1, ["Opinión"]),
                ("Gol-del-domingo", 2, ["Deportes"]),
                ("Portada-del-dia", 6, ["Portada", "Nacionales"]),
            ])),
            "https://b.example/rss": ("B", _rss([
                ("Choque-en-carretera", 1, ["Sucesos"]),
                ("Presupuesto-aprobado", 3, ["Política"]),
                ("Editorial-del-lunes", 0.5, ["Editorial"]),
            ])),
        })
        titles = [r["title"] for r in db.get_headlines("country", "El Salvador", limit=6)]
        self.assertEqual(titles[0], "Portada-del-dia")
        self.assertLess(titles.index("Presupuesto-aprobado"), titles.index("Gol-del-domingo"))
        # Opinion only backfills: last two slots.
        self.assertEqual(set(titles[-2:]), {"Columna-reciente", "Editorial-del-lunes"})

    def test_opinion_excluded_when_pool_is_full(self):
        items = [("News-%d" % i, i + 2, ["Nacionales"]) for i in range(5)]
        items.append(("Mi-columna", 0.2, ["Columnas"]))
        self.crawl({"https://a.example/rss": ("A", _rss(items[:3] + items[5:])),
                    "https://b.example/rss": ("B", _rss(items[3:5]))})
        titles = [r["title"] for r in db.get_headlines("country", "El Salvador", limit=5)]
        self.assertNotIn("Mi-columna", titles)
        self.assertEqual(len(titles), 5)

    def test_thin_pool_falls_back_to_opinion(self):
        self.crawl({"https://a.example/rss": ("A", _rss([
            ("Op-uno", 1, ["Opinión"]), ("Op-dos", 2, ["Opinión"]),
            ("Unica-noticia", 5, ["Nacionales"])]))})
        titles = [r["title"] for r in db.get_headlines("country", "El Salvador", limit=10)]
        self.assertEqual(titles, ["Unica-noticia", "Op-uno", "Op-dos"])

    def test_source_diversity_preserved(self):
        self.crawl({
            "https://a.example/rss": ("A", _rss(
                [("A-front-%d" % i, 1 + i * 0.1, ["Portada"]) for i in range(8)])),
            "https://b.example/rss": ("B", _rss(
                [("B-plain-%d" % i, 5 + i, []) for i in range(4)])),
        })
        rows = db.get_headlines("country", "El Salvador", limit=10)
        self.assertGreaterEqual(sum(r["source"] == "B" for r in rows), 4)

    def test_world_list_defers_opinion(self):
        self.crawl({"https://a.example/rss": ("A", _rss([
            ("Op-mundial", 0.5, ["Opinion"]), ("Noticia-mundial", 8, ["Politics"])]))})
        titles = [r["title"] for r in db.get_top_headlines(limit=15)]
        self.assertEqual(titles, ["Noticia-mundial", "Op-mundial"])


if __name__ == "__main__":
    unittest.main()
