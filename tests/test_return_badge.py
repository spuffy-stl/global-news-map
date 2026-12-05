"""SMA-851: the return badge ships on deep-link pages without dismiss chrome.

Offline: page handlers are called directly against a throwaway SQLite file.
The badge itself is driven by app.js in the browser; these tests pin the
server side of the contract — the hidden badge element ships on the homepage
and on country pages (so deep-link returns can show it), it no longer
carries title="Dismiss", and the session log still accepts both events.

Run: python -m unittest discover -s tests -t .
"""
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

from starlette.requests import Request

from app import config, db, main, sessions


def _request(path):
    return Request({"type": "http", "method": "GET", "path": path,
                    "headers": [], "query_string": b""})


class ReturnBadgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()
        db.upsert_headline("europe", "eastern-europe", "Poland", "Warsaw headline", "",
                           "https://example.pl/a/1", "Notes from Poland",
                           datetime.now(timezone.utc).isoformat())

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _badge(self, resp):
        self.assertEqual(resp.status_code, 200)
        page = resp.body.decode("utf-8")
        start = page.find('<button id="freshBadge"')
        self.assertNotEqual(start, -1)
        return page[start:page.find(">", start) + 1]

    def test_badge_ships_hidden_without_dismiss_title(self):
        for resp in (main.index(_request("/")),
                     main.country_page("poland", _request("/country/poland"))):
            tag = self._badge(resp)
            self.assertRegex(tag, r'class="[^"]*\bhidden\b')
            self.assertNotIn("Dismiss", tag)

    def test_session_log_accepts_return_events(self):
        sid = "b" * 32
        for ev, props in (("return_visit", {"hours_away": 125, "new_count": 15}),
                          ("return_badge_click", {})):
            self.assertIsNotNone(sessions.parse_event(
                {"session_id": sid, "event": ev, "props": props}), ev)


if __name__ == "__main__":
    unittest.main()
