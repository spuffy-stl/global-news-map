"""SMA-1007: /api/status feed_health.content_age reports content freshness
separately from fetch success — a fresh feed is in neither list, a feed
whose newest dated item is >48h old is in `old`, and a feed whose items
are mostly undated (empty pubDate) is in `undated`, not `old`. The
existing total/ok/stale/feeds fields keep their meaning.

Offline: the crawler's fetch is patched to serve inline RSS into a
throwaway SQLite file.

Run: python -m unittest discover -s tests -t .
"""
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

from app import config, crawler, db, main


def _rss(items):
    body = "".join(
        "<item><title>Story {0}</title><link>https://example.com/{1}/{0}</link>"
        "<pubDate>{2}</pubDate></item>".format(i, tag, pub)
        for i, (tag, pub) in enumerate(items)
    )
    return ("<?xml version='1.0'?><rss version='2.0'><channel><title>T</title>"
            + body + "</channel></rss>").encode()


def _ago(hours):
    return format_datetime(datetime.now(timezone.utc) - timedelta(hours=hours))


FEEDS = {
    "https://fresh.example/rss": ("Fresh", _rss([("fresh", _ago(2))] * 3)),
    "https://old.example/rss": ("Old", _rss([("old", _ago(60)), ("old", _ago(80))])),
    # PNN-like: most items have an empty pubDate, one old dated item.
    "https://undated.example/rss": (
        "Undated", _rss([("und", "")] * 4 + [("und", _ago(122))])),
    "https://nodates.example/rss": ("NoDates", _rss([("nod", "")] * 2)),
}


class ContentAgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()
        feeds = [{"url": u, "name": n, "subscribers": []} for u, (n, _) in FEEDS.items()]
        with mock.patch.object(config, "iter_feeds", return_value=feeds), \
                mock.patch.object(crawler, "_fetch", side_effect=lambda f: FEEDS[f["url"]][1]), \
                mock.patch.object(crawler.time, "sleep"):
            crawler.crawl_all()
        self.fh = main.get_status()["feed_health"]
        self.ca = self.fh["content_age"]

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _names(self, key):
        return [f["name"] for f in self.ca[key]]

    def test_existing_fields_unchanged(self):
        self.assertEqual(self.fh["total"], 4)
        self.assertEqual(self.fh["ok"], 4)
        self.assertEqual(self.fh["stale"], 0)
        self.assertEqual(len(self.fh["feeds"]), 4)

    def test_fresh_feed_in_neither_list(self):
        self.assertNotIn("Fresh", self._names("old"))
        self.assertNotIn("Fresh", self._names("undated"))

    def test_old_dated_feed(self):
        self.assertEqual(self.ca["threshold_hours"], 48)
        self.assertEqual(self.ca["old_count"], 1)
        self.assertEqual(self.ca["old"], [{"name": "Old", "age_h": 60}])

    def test_undated_feeds_not_reported_old(self):
        self.assertEqual(self.ca["undated_count"], 2)
        by = {f["name"]: f for f in self.ca["undated"]}
        self.assertEqual(by["Undated"], {"name": "Undated", "undated": 4,
                                         "items": 5, "newest_age_h": 122})
        self.assertEqual(by["NoDates"], {"name": "NoDates", "undated": 2,
                                         "items": 2, "newest_age_h": None})

    def test_failing_feed_excluded(self):
        db.record_feed_health("https://old.example/rss", "Old", ok=False,
                              item_count=0, newest_entry_at=None, error="fetch: 403")
        ca = main.get_status()["feed_health"]["content_age"]
        self.assertEqual(ca["old_count"], 0)
        self.assertNotIn("Old", [f["name"] for f in ca["undated"]])

    def test_pre_migration_row_without_undated_count(self):
        # Rows written before SMA-1007 have NULL undated_item_count until
        # their next crawl; they are classified by newest_entry_at alone.
        old = (datetime.now(timezone.utc) - timedelta(hours=50)).isoformat()
        ca = main._content_age([
            {"name": "Legacy", "last_success": "x", "last_error": None,
             "last_item_count": 5, "newest_entry_at": old,
             "undated_item_count": None},
            {"name": "LegacyNull", "last_success": "x", "last_error": None,
             "last_item_count": 5, "newest_entry_at": None,
             "undated_item_count": None},
        ])
        self.assertEqual(ca["old"], [{"name": "Legacy", "age_h": 50}])
        self.assertEqual([f["name"] for f in ca["undated"]], ["LegacyNull"])


class FeedHealthMigrationTest(unittest.TestCase):
    def test_adds_column_to_old_table(self):
        tmp = tempfile.mkdtemp()
        saved = (config.DATA_DIR, db.DB_PATH)
        try:
            config.DATA_DIR = tmp
            db.DB_PATH = os.path.join(tmp, "news.db")
            conn = db._connect()
            conn.execute("CREATE TABLE feed_health (url TEXT PRIMARY KEY, name TEXT,"
                         " last_attempt TEXT, last_success TEXT, last_item_count INTEGER,"
                         " newest_entry_at TEXT, last_error TEXT)")
            conn.execute("INSERT INTO feed_health (url, name) VALUES ('u', 'n')")
            conn.commit()
            conn.close()
            db.init_db()
            [row] = db.get_feed_health()
            self.assertIsNone(row["undated_item_count"])
        finally:
            config.DATA_DIR, db.DB_PATH = saved
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
