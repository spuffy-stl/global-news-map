"""SMA-1054 PR D: headlines from sources no longer configured for a country
leave its panels on the next startup/crawl instead of lingering until they
age out of the 72h pool (El Salvador kept showing removed Diario Co Latino;
Nicaragua kept Confidencial's old main-feed items after its feed URL moved
to /noticias/).

Offline: inline RSS through a patched fetch into a throwaway SQLite file.

Run: python -m unittest discover -s tests -t .
"""
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

from app import config, crawler, db

ES, NI = "El Salvador", "Nicaragua"
LOC = {"continent": "north-america", "region": "central-america"}


def _rss(host, titles):
    now = datetime.now(timezone.utc)
    body = "".join(
        "<item><title>{0}</title><link>https://{1}/{0}</link>"
        "<pubDate>{2}</pubDate></item>".format(
            t, host, format_datetime(now - timedelta(hours=i + 1)))
        for i, t in enumerate(titles))
    return ("<?xml version='1.0'?><rss version='2.0'><channel><title>T</title>"
            + body + "</channel></rss>").encode()


def _feed(url, name, countries, **sub_extra):
    return {"url": url, "name": name, "subscribers": [
        dict(LOC, country=c, source_name=name, **sub_extra) for c in countries]}


class _PurgeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def crawl(self, feeds, bodies, continents=None, failing=()):
        """feeds: iter_feeds()-shaped config; bodies: url -> rss bytes."""
        def fetch(f):
            if f["url"] in failing:
                raise OSError("down")
            return bodies[f["url"]]
        with mock.patch.object(config, "iter_feeds", return_value=feeds), \
                mock.patch.object(crawler, "_fetch", side_effect=fetch), \
                mock.patch.object(crawler.time, "sleep"):
            crawler.crawl_all(continents)

    def rows(self, country):
        conn = sqlite3.connect(db.DB_PATH)
        got = sorted(conn.execute(
            "SELECT source, title FROM headlines WHERE country = ?", (country,)))
        conn.close()
        return got

    def panel(self, country):
        return sorted((h["source"], h["title"])
                      for h in db.get_headlines("country", country, limit=20))


class RemovedSourceTest(_PurgeCase):
    A = "https://a.example/rss"
    B = "https://b.example/rss"
    BODIES = {A: _rss("a.example", ["A-one", "A-two"]),
              B: _rss("b.example", ["B-one", "B-two"])}

    def test_removed_source_leaves_panel_on_next_crawl(self):
        self.crawl([_feed(self.A, "Keep", [ES]), _feed(self.B, "Gone", [ES])],
                   self.BODIES)
        self.assertEqual(len(self.panel(ES)), 4)
        self.crawl([_feed(self.A, "Keep", [ES])], self.BODIES)
        self.assertEqual(self.panel(ES), [("Keep", "A-one"), ("Keep", "A-two")])
        self.assertEqual(self.rows(ES), [("Keep", "A-one"), ("Keep", "A-two")])

    def test_shared_source_removed_from_one_country_only(self):
        both = [_feed(self.A, "Keep", [ES]), _feed(self.B, "Shared", [ES, NI])]
        self.crawl(both, self.BODIES)
        self.assertEqual(len(self.rows(NI)), 2)
        self.crawl([_feed(self.A, "Keep", [ES]), _feed(self.B, "Shared", [NI])],
                   self.BODIES)
        self.assertEqual([s for s, _ in self.rows(ES)], ["Keep", "Keep"])
        self.assertEqual(self.rows(NI), [("Shared", "B-one"), ("Shared", "B-two")])

    def test_staggered_crawl_keeps_unvisited_continents(self):
        feeds = [_feed(self.A, "Keep", [ES]), _feed(self.B, "Gone", [ES])]
        self.crawl(feeds, self.BODIES)
        # A europe-only crawl visits no Central American feed; the purge
        # still checks the full config, so nothing configured is lost.
        self.crawl(feeds, self.BODIES, continents=["europe"])
        self.assertEqual(len(self.rows(ES)), 4)

    def test_startup_purge_uses_real_config(self):
        # Diario Co Latino was removed from El Salvador in SMA-1054.
        for src, title in (("Diario Co Latino", "Old"), ("Diario La Página", "Kept")):
            db.upsert_headline(country=ES, title=title, summary="",
                               url="https://x.example/" + title, source=src,
                               published_at=None, **LOC)
        configured = config.configured_sources()
        self.assertNotIn("Diario Co Latino", configured[ES])
        self.assertEqual(db.purge_unconfigured_sources(configured), 1)
        self.assertEqual(self.rows(ES), [("Diario La Página", "Kept")])

    def test_replaced_sources_purged_with_real_config(self):
        # SMA-1111: Premium Times -> Vanguard (Nigeria), Netgazeti -> Civil.ge
        # (Georgia). A replacement is a removal under a new name, so the old
        # outlet's rows go on the next startup/crawl.
        for country, old, new in (("Nigeria", "Premium Times", "Vanguard"),
                                  ("Georgia", "Netgazeti", "Civil.ge")):
            for src in (old, new):
                db.upsert_headline(country=country, title=src, summary="",
                                   url="https://x.example/" + src, source=src,
                                   published_at=None, **LOC)
        configured = config.configured_sources()
        self.assertNotIn("Premium Times", configured["Nigeria"])
        self.assertNotIn("Netgazeti", configured["Georgia"])
        self.assertEqual(db.purge_unconfigured_sources(configured), 2)
        self.assertEqual(self.rows("Nigeria"), [("Vanguard", "Vanguard")])
        self.assertEqual(self.rows("Georgia"), [("Civil.ge", "Civil.ge")])

    def test_empty_config_is_a_no_op(self):
        self.crawl([_feed(self.A, "Keep", [ES])], self.BODIES)
        self.assertEqual(db.purge_unconfigured_sources({}), 0)
        self.assertEqual(len(self.rows(ES)), 2)


class FeedUrlChangeTest(_PurgeCase):
    OLD = "https://conf.example/feed/"
    NEW = "https://conf.example/noticias/feed/"

    def test_tracked_rows_from_old_url_are_purged(self):
        bodies = {self.OLD: _rss("conf.example", ["Opinion-col", "Shared-story"]),
                  self.NEW: _rss("conf.example", ["Shared-story", "Nacional"])}
        self.crawl([_feed(self.OLD, "Conf", [NI])], bodies)
        self.crawl([_feed(self.NEW, "Conf", [NI])], bodies)
        # Shared-story is in the new feed too: re-stamped, kept.
        self.assertEqual(self.rows(NI), [("Conf", "Nacional"), ("Conf", "Shared-story")])

    def _legacy(self, country, source, titles):
        """Rows stored before the feed_url column existed."""
        for t in titles:
            db.upsert_headline(country=country, title=t, summary="",
                               url="https://conf.example/" + t, source=source,
                               published_at=None, **LOC)

    def test_legacy_rows_purged_after_new_feed_crawl_with_previous_url(self):
        self._legacy(NI, "Conf", ["Opinion-col", "Shared-story"])
        bodies = {self.NEW: _rss("conf.example", ["Shared-story", "Nacional"])}
        self.crawl([_feed(self.NEW, "Conf", [NI], previous_url=self.OLD)], bodies)
        self.assertEqual(self.rows(NI), [("Conf", "Nacional"), ("Conf", "Shared-story")])

    def test_legacy_rows_kept_without_previous_url(self):
        self._legacy(NI, "Conf", ["Older-story"])
        bodies = {self.NEW: _rss("conf.example", ["Nacional"])}
        self.crawl([_feed(self.NEW, "Conf", [NI])], bodies)
        self.assertIn(("Conf", "Older-story"), self.rows(NI))

    def test_legacy_rows_kept_when_new_feed_fails(self):
        self._legacy(NI, "Conf", ["Opinion-col"])
        self.crawl([_feed(self.NEW, "Conf", [NI], previous_url=self.OLD)], {},
                   failing={self.NEW})
        self.assertEqual(self.rows(NI), [("Conf", "Opinion-col")])

    def test_real_config_carries_previous_url(self):
        subs = [s for f in config.iter_feeds() for s in f["subscribers"]
                if s["country"] == NI and s["source_name"] == "Confidencial"]
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0][config.FEED_PREVIOUS_URL_KEY],
                         "https://confidencial.digital/feed/")


class MigrationTest(unittest.TestCase):
    def test_feed_url_column_added_to_old_db(self):
        tmp = tempfile.mkdtemp()
        saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR, db.DB_PATH = tmp, os.path.join(tmp, "news.db")
        try:
            conn = sqlite3.connect(db.DB_PATH)
            conn.execute(
                "CREATE TABLE headlines (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " continent TEXT NOT NULL, region TEXT NOT NULL, country TEXT NOT NULL,"
                " title TEXT NOT NULL, summary TEXT, url TEXT NOT NULL, source TEXT,"
                " published_at TEXT, fetched_at TEXT NOT NULL, title_norm TEXT,"
                " image_url TEXT, categories TEXT, UNIQUE(url, country))")
            conn.commit()
            conn.close()
            db.init_db()
            db.init_db()  # idempotent
            conn = sqlite3.connect(db.DB_PATH)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(headlines)")]
            conn.close()
            self.assertIn("feed_url", cols)
        finally:
            config.DATA_DIR, db.DB_PATH = saved
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
