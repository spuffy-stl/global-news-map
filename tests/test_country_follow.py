"""SMA-927: lightweight country follow (localStorage only).

Offline: page handlers are called directly against a throwaway SQLite file.
The follow state itself lives in the browser; these tests pin the server
side of the contract — the hidden-by-default UI hooks ship on the homepage
and country pages (so a visitor with no follows sees an unchanged page),
and the session log accepts the new funnel events.

Run: python -m unittest discover -s tests -t .
"""
import os
import re
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

from starlette.requests import Request

from app import config, db, main, sessions


def _request(path):
    return Request({"type": "http", "method": "GET", "path": path,
                    "headers": [], "query_string": b""})


class CountryFollowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()
        db.upsert_headline("asia-pacific", "southeast-asia", "Cambodia", "Phnom Penh headline", "",
                           "https://example.kh/a/1", "Khmer Times",
                           datetime.now(timezone.utc).isoformat())

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _html(self, resp):
        self.assertEqual(resp.status_code, 200)
        return resp.body.decode("utf-8")

    def _assert_hidden_hooks(self, page):
        self.assertRegex(page, r'<button id="followBtn" class="[^"]*\bhidden\b')
        self.assertRegex(page, r'<nav id="followStrip" class="[^"]*\bhidden\b')

    def test_homepage_ships_hidden_follow_strip(self):
        page = self._html(main.index(_request("/")))
        self._assert_hidden_hooks(page)
        # The personal strip sits below the server-rendered trending strip.
        trending = page.find('id="trendingStrip"')
        follow = page.find('id="followStrip"')
        if trending != -1:
            self.assertLess(trending, follow)

    def test_country_page_ships_hidden_follow_button(self):
        page = self._html(main.country_page("cambodia", _request("/country/cambodia")))
        self._assert_hidden_hooks(page)

    def test_session_log_accepts_follow_events(self):
        sid = "a" * 32
        for ev in ("follow_country", "unfollow_country",
                   "follow_strip_shown", "follow_strip_click"):
            parsed = sessions.parse_event({"session_id": sid, "event": ev,
                                           "props": {"country": "Cambodia", "new_count": 3}})
            self.assertIsNotNone(parsed, ev)
            self.assertEqual(parsed[2].get("country"), "Cambodia")
        self.assertEqual(
            sessions.parse_event({"session_id": sid, "event": "follow_strip_click",
                                  "props": {"new_count": 4}})[2]["new_count"], 4)

    def test_follow_counts_do_not_request_translation(self):
        # SMA-926: the per-country new-story count fetch must not carry
        # &lang=, or every homepage view with follows would spend on
        # translation for headlines that are only counted.
        js = open(os.path.join(main.STATIC_DIR, "app.js"), encoding="utf-8").read()
        m = re.search(r'fetch\("/api/headlines\?country=" \+ encodeURIComponent\(admin\)[^\n]*', js)
        self.assertIsNotNone(m)
        self.assertNotIn("LANG_QS", m.group(0))


if __name__ == "__main__":
    unittest.main()
