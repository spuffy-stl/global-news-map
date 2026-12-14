"""SMA-946: the first-visit landing hook banner is gone for good.

Four iterations (SMA-561/600/618/649/867) never moved hook_explore off 0-1
per 7d, and the removal test showed no loss, so the banner's markup, JS and
CSS were deleted. These tests pin that it stays gone — while the returning
visitor badge (SMA-381/851) still ships.

Offline: page handlers are called directly against a throwaway SQLite file.

Run: python -m unittest discover -s tests -t .
"""
import os
import shutil
import tempfile
import unittest

from starlette.requests import Request

from app import config, db, i18n, main

HOOK_IDS = ("welcomeHook", "hookTeaser", "hookExplore", "hookSearch", "hookDismiss")


def _request(path):
    return Request({"type": "http", "method": "GET", "path": path,
                    "headers": [], "query_string": b""})


class HookRemovedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _assert_no_hook(self, page):
        for hid in HOOK_IDS:
            self.assertNotIn(f'id="{hid}"', page)
        self.assertNotIn("hook-banner", page)
        self.assertNotIn("Take me to a trending country", page)

    def test_homepage_has_no_hook_banner(self):
        resp = main.index(_request("/"))
        self.assertEqual(resp.status_code, 200)
        page = resp.body.decode("utf-8")
        self._assert_no_hook(page)
        # The returning-visitor badge is a different feature and stays.
        self.assertIn('id="freshBadge"', page)

    def test_localized_shell_has_no_hook_banner(self):
        with open(os.path.join(main.STATIC_DIR, "index.html"), encoding="utf-8") as f:
            page = main._localize_shell(f.read(), "es", "es")
        self._assert_no_hook(page)
        for lang in i18n.LANGUAGES:
            self.assertFalse([k for k in i18n.strings(lang) if k.startswith("hook_")], lang)

    def test_app_js_has_no_hook_code(self):
        with open(os.path.join(main.STATIC_DIR, "app.js"), encoding="utf-8") as f:
            js = f.read()
        for hid in HOOK_IDS:
            self.assertNotIn(f'getElementById("{hid}")', js)
        for name in ("exploreFromHook", "populateHookTeaser", "hideHook",
                     "worldTopItems", "HOOK_BANNER_ENABLED"):
            self.assertNotIn(name, js)
        for ev in ("hook_shown", "hook_explore", "hook_dismiss"):
            self.assertNotIn(f'trackEvent("{ev}"', js)
        # Return badge events are untouched.
        self.assertIn('trackEvent("return_visit"', js)
        self.assertIn('trackEvent("return_badge_click"', js)

    def test_css_has_no_hook_banner_rules(self):
        with open(os.path.join(main.STATIC_DIR, "style.css"), encoding="utf-8") as f:
            css = f.read()
        for sel in (".hook-banner", ".hook-actions", ".hook-cta", "hookpulse"):
            self.assertNotIn(sel, css)


if __name__ == "__main__":
    unittest.main()
