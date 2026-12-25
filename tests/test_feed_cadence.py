"""SMA-1042: a sources.yaml `cadence: weekly` feed's normal between-issue
quiet is reported under content_age.expected_quiet, not `old`, and is not
counted `stale`, until it exceeds the 10-day weekly grace window. Feeds
without a cadence keep the SMA-1007 / SMA-713 behavior.

Offline: health rows are written straight into a throwaway SQLite file.

Run: python -m unittest discover -s tests -t .
"""
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from app import config, db, main


def _iso(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


# url -> (name, newest item age in hours, cadence)
FEEDS = {
    "https://weekly-quiet.example/rss": ("WeeklyQuiet", 186, "weekly"),
    "https://weekly-frozen.example/rss": ("WeeklyFrozen", 300, "weekly"),
    "https://weekly-fresh.example/rss": ("WeeklyFresh", 10, "weekly"),
    "https://daily-old.example/rss": ("DailyOld", 60, None),
    "https://daily-stale.example/rss": ("DailyStale", 200, None),
}


class FeedCadenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()
        for url, (name, age, _) in FEEDS.items():
            db.record_feed_health(url, name, ok=True, item_count=5,
                                  newest_entry_at=_iso(age), error=None,
                                  undated_count=0)
        feeds = [dict({"url": u, "name": n, "subscribers": []},
                      **({"cadence": c} if c else {}))
                 for u, (n, _, c) in FEEDS.items()]
        with mock.patch.object(config, "iter_feeds", return_value=feeds):
            self.fh = main.get_status()["feed_health"]
        self.ca = self.fh["content_age"]

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_weekly_within_grace_is_expected_quiet(self):
        self.assertEqual(self.ca["expected_quiet_count"], 1)
        self.assertEqual(self.ca["expected_quiet"],
                         [{"name": "WeeklyQuiet", "age_h": 186, "cadence": "weekly"}])
        self.assertNotIn("WeeklyQuiet", [f["name"] for f in self.ca["old"]])

    def test_weekly_beyond_grace_is_old_with_cadence(self):
        self.assertIn({"name": "WeeklyFrozen", "age_h": 300, "cadence": "weekly"},
                      self.ca["old"])

    def test_daily_feeds_unchanged(self):
        self.assertEqual(self.ca["old"], [
            {"name": "WeeklyFrozen", "age_h": 300, "cadence": "weekly"},
            {"name": "DailyStale", "age_h": 200},
            {"name": "DailyOld", "age_h": 60},
        ])
        self.assertEqual(self.ca["old_count"], 3)
        self.assertEqual(self.ca["threshold_hours"], 48)

    def test_stale_skips_weekly_within_grace(self):
        # DailyStale (200h) and WeeklyFrozen (300h) count; WeeklyQuiet
        # (186h, >7d but inside the 240h weekly grace) does not.
        self.assertEqual(self.fh["stale"], 2)

    def test_default_without_cadences(self):
        # Direct calls without cadences behave exactly as before SMA-1042.
        ca = main._content_age(db.get_feed_health())
        self.assertEqual(ca["old_count"], 4)
        self.assertEqual(ca["expected_quiet"], [])
        self.assertTrue(all("cadence" not in f for f in ca["old"]))


class CadenceConfigTest(unittest.TestCase):
    def test_gazette_declared_weekly(self):
        by_name = {f["name"]: f for f in config.iter_feeds()}
        self.assertEqual(by_name["The Gazette"].get("cadence"), "weekly")
        self.assertNotIn("cadence", by_name["Botswana Youth Magazine"])


if __name__ == "__main__":
    unittest.main()
