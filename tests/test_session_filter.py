"""SMA-918: bot-like session flag on the anonymous session log.

Offline: the classifier is called on hand-built event lists, and
get_sessions / the endpoint run against a throwaway sessions.db. Shapes
mirror real production sessions (Dec 2026 sample from
/api/analytics/sessions).

Run: python -m unittest discover -s tests -t .
"""
import json
import os
import shutil
import tempfile
import unittest

from app import config, main, sessions


def ev(ts, event, **props):
    return {"ts": ts, "event": event, "props": props}


# Thin deep-link landing: start, boot-fired select_country, stories, end in
# 4.2s — the rigid 4-event bot shape from SMA-889.
THIN_DEEP_LINK = [
    ev(0, "session_start", path="/country/germany"),
    ev(91, "select_country", country="Germany"),
    ev(1491, "stories_shown", level="country", count=15),
    ev(4235, "session_end", path="/country/germany"),
]


class ClassifierTest(unittest.TestCase):
    def test_thin_deep_link_session_is_bot_like(self):
        c = sessions.classify_session(THIN_DEEP_LINK)
        self.assertTrue(c["bot_like"])
        self.assertEqual(c["interactions"], 0)
        self.assertEqual(c["duration_ms"], 4235)
        self.assertTrue(c["has_start"] and c["has_end"])

    def test_thin_homepage_session_is_bot_like(self):
        c = sessions.classify_session([
            ev(0, "session_start", path="/"),
            ev(600, "stories_shown", level="world", count=15),
            ev(3400, "session_end", path="/"),
        ])
        self.assertTrue(c["bot_like"])

    def test_engaged_session_is_human_like(self):
        c = sessions.classify_session([
            ev(0, "session_start", path="/", ref="www.bing.com"),
            ev(200, "stories_shown", level="world", count=15),
            ev(3800, "select_continent", continent="europe"),
            ev(8500, "select_region", region="southeast-europe"),
            ev(15000, "select_country", country="Germany"),
            ev(31000, "session_end", path="/country/germany"),
        ])
        self.assertFalse(c["bot_like"])
        self.assertEqual(c["interactions"], 3)

    def test_short_but_clicked_session_is_human_like(self):
        c = sessions.classify_session([
            ev(0, "session_start", path="/country/japan"),
            ev(100, "select_country", country="Japan"),
            ev(900, "stories_shown", level="country", count=15),
            ev(3000, "click_story", source="NHK", story="https://example.jp/1"),
            ev(3100, "session_end", path="/country/japan"),
        ])
        self.assertFalse(c["bot_like"])
        self.assertEqual(c["interactions"], 1)

    def test_short_session_with_tapped_country_is_human_like(self):
        # Homepage landing, then a real tap on a country: the select does
        # not match the landing path, so it counts as an interaction.
        c = sessions.classify_session([
            ev(0, "session_start", path="/"),
            ev(500, "stories_shown", level="world", count=15),
            ev(4000, "select_country", country="Fiji"),
            ev(6000, "session_end", path="/country/fiji"),
        ])
        self.assertFalse(c["bot_like"])

    def test_second_select_after_deep_link_is_interaction(self):
        c = sessions.classify_session([
            ev(0, "session_start", path="/country/germany"),
            ev(90, "select_country", country="Germany"),
            ev(3000, "select_country", country="France"),
            ev(5000, "session_end", path="/country/france"),
        ])
        self.assertFalse(c["bot_like"])
        self.assertEqual(c["interactions"], 1)

    def test_missing_start_lone_end_is_bot_like(self):
        c = sessions.classify_session([ev(0, "session_end", path="/country/chile")])
        self.assertTrue(c["bot_like"])
        self.assertFalse(c["has_start"])
        self.assertTrue(c["has_end"])
        self.assertEqual(c["duration_ms"], 0)

    def test_missing_start_uses_end_path_for_boot_select(self):
        # Start beacon lost; the boot select arrives around the end event.
        c = sessions.classify_session([
            ev(0, "select_country", country="Japan"),
            ev(690, "session_end", path="/country/japan"),
        ])
        self.assertTrue(c["bot_like"])
        self.assertFalse(c["has_start"])

    def test_missing_start_long_session_is_human_like(self):
        # Over the duration threshold: kept, even without interaction.
        c = sessions.classify_session([
            ev(0, "session_end", path="/country/kazakhstan"),
            ev(20590, "stories_shown", level="country", count=15),
        ])
        self.assertFalse(c["bot_like"])
        self.assertFalse(c["has_start"])

    def test_missing_end(self):
        c = sessions.classify_session([
            ev(0, "session_start", path="/"),
            ev(700, "stories_shown", level="world", count=15),
        ])
        self.assertTrue(c["bot_like"])
        self.assertFalse(c["has_end"])

    def test_country_slug_matches_app_js(self):
        c = sessions.classify_session([
            ev(0, "session_start", path="/country/united-states-of-america"),
            ev(80, "select_country", country="United States of America"),
            ev(2000, "session_end", path="/country/united-states-of-america"),
        ])
        self.assertTrue(c["bot_like"])

    def test_search_focus_alone_is_not_interaction(self):
        c = sessions.classify_session([
            ev(0, "session_start", path="/"),
            ev(500, "search_focus"),
            ev(2000, "session_end", path="/"),
        ])
        self.assertTrue(c["bot_like"])

    def test_empty(self):
        c = sessions.classify_session([])
        self.assertTrue(c["bot_like"])
        self.assertFalse(c["has_start"] or c["has_end"])


class GetSessionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, sessions.DB_PATH)
        config.DATA_DIR = self.tmp
        sessions.DB_PATH = os.path.join(self.tmp, "sessions.db")
        sessions.init_db()
        # Newest first in the log: bot B1, human H1, bot B2, human H2.
        base = 1_800_000_000_000
        self._add("bot-0000000000000001", base + 4_000_000, THIN_DEEP_LINK)
        self._add("hum-0000000000000001", base + 3_000_000, [
            ev(0, "session_start", path="/"),
            ev(2000, "click_story", source="X", story="https://x/1"),
            ev(5000, "session_end", path="/"),
        ])
        self._add("bot-0000000000000002", base + 2_000_000,
                  [ev(0, "session_end", path="/country/chile")])
        self._add("hum-0000000000000002", base + 1_000_000, [
            ev(0, "session_start", path="/"),
            ev(60000, "session_end", path="/"),
        ])

    def tearDown(self):
        config.DATA_DIR, sessions.DB_PATH = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _add(self, sid, t0, events):
        for e in events:
            sessions.record_event(sid, e["event"], e["props"], ts_ms=t0 + e["ts"])

    def test_default_returns_all_with_flags(self):
        data = sessions.get_sessions(10)
        ids = [s["session_id"][:4] for s in data["sessions"]]
        self.assertEqual(ids, ["bot-", "hum-", "bot-", "hum-"])
        self.assertEqual([s["bot_like"] for s in data["sessions"]],
                         [True, False, True, False])
        for s in data["sessions"]:
            for key in ("session_id", "events", "bot_like", "duration_ms",
                        "interactions", "has_start", "has_end"):
                self.assertIn(key, s)
        summary = data["summary"]
        # Pre-SMA-918 fields keep their meaning.
        self.assertEqual(summary["sessions"], 4)
        self.assertEqual(summary["session_start"], 3)
        self.assertEqual(summary["click_story"], 1)
        self.assertIn("start_to_click", summary)
        self.assertEqual(summary["filter"], "all")
        self.assertEqual(summary["scanned"], 4)
        self.assertEqual(summary["human_like"], 2)
        self.assertEqual(summary["bot_like"], 2)
        self.assertEqual(summary["missing_start"], 1)
        self.assertEqual(summary["missing_end"], 0)

    def test_human_only_skips_bots_and_keeps_scanning(self):
        data = sessions.get_sessions(2, human_only=True)
        self.assertEqual([s["session_id"] for s in data["sessions"]],
                         ["hum-0000000000000001", "hum-0000000000000002"])
        summary = data["summary"]
        self.assertEqual(summary["sessions"], 2)
        self.assertEqual(summary["filter"], "human")
        self.assertEqual(summary["scanned"], 4)
        self.assertEqual(summary["bot_like"], 2)
        self.assertEqual(summary["session_start"], 2)

    def test_human_only_scanned_stops_at_last_returned(self):
        data = sessions.get_sessions(1, human_only=True)
        self.assertEqual([s["session_id"] for s in data["sessions"]],
                         ["hum-0000000000000001"])
        self.assertEqual(data["summary"]["scanned"], 2)
        self.assertEqual(data["summary"]["bot_like"], 1)

    def test_endpoint(self):
        resp = main.get_analytics_sessions(limit=25, human=False)
        data = json.loads(resp.body)
        self.assertEqual(len(data["sessions"]), 4)
        self.assertEqual(resp.headers["cache-control"], "no-store")
        resp = main.get_analytics_sessions(limit=25, human=True)
        data = json.loads(resp.body)
        self.assertEqual(len(data["sessions"]), 2)
        self.assertTrue(all(not s["bot_like"] for s in data["sessions"]))


if __name__ == "__main__":
    unittest.main()
