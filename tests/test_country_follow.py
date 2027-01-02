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

    def test_follow_prompt_ships_hidden(self):
        # SMA-955: the inline follow prompt is in the shell but hidden; JS
        # only reveals it after a story click on a country view.
        for page in (self._html(main.index(_request("/"))),
                     self._html(main.country_page("cambodia", _request("/country/cambodia")))):
            self.assertRegex(page, r'<div id="followPrompt" class="[^"]*\bhidden\b')

    def test_follow_prompt_gating(self):
        # SMA-955: country-level panels only, never for a country already
        # followed; Follow reuses follow_country. SMA-1049: capped per
        # session by distinct countries, 7-day cooldown after "Not now".
        js = open(os.path.join(main.STATIC_DIR, "app.js"), encoding="utf-8").read()
        body = re.search(r"function maybeShowFollowPrompt\(via\) \{(.*?)\n  \}", js, re.S).group(1)
        self.assertIn('panelLevel !== "country"', body)
        self.assertIn("followPromptUsed(admin)", body)
        self.assertIn("followPromptDismissed(admin)", body)
        self.assertIn("getFollows().indexOf(admin) !== -1", body)
        self.assertIn("sessionStorage.setItem(FOLLOW_PROMPT_KEY", body)
        self.assertIn('trackEvent("follow_prompt_shown", { country: admin', body)
        # SMA-1075 (Jan 2): one prompt per browser session, any country --
        # the per-tab list plus a session cookie (no max-age) shared by tabs.
        self.assertIn("var FOLLOW_PROMPT_SESSION_CAP = 1;", js)
        self.assertIn('document.cookie = FOLLOW_PROMPT_COOKIE + "=1; path=/; SameSite=Lax"', body)
        self.assertIn("var FOLLOW_PROMPT_COOLDOWN_MS = 7 * 86400 * 1000;", js)
        used = re.search(r"function followPromptUsed\(admin\) \{(.*?)\n  \}", js, re.S).group(1)
        self.assertIn("seen.length >= FOLLOW_PROMPT_SESSION_CAP", used)
        self.assertIn("followPromptCookieSet()", used)
        # "Not now" persists the dismissal (localStorage) and is tracked.
        dismiss = re.search(r"function dismissFollowPrompt\(\) \{(.*?)\n  \}", js, re.S).group(1)
        self.assertIn("rememberFollowDismiss(admin)", dismiss)
        self.assertIn('trackEvent("follow_prompt_dismissed", { country: admin', dismiss)
        self.assertIn('followPromptNo.addEventListener("click", dismissFollowPrompt)', js)
        self.assertIn("window.localStorage.setItem(FOLLOW_DISMISS_KEY", js)
        # Triggers: the two click_story handlers arm the prompt for the
        # reader's return to this tab (SMA-1075), plus read depth — never on
        # boot (the scroll path is armed by renderStories only when a
        # country list with stories is on screen). The idle dwell trigger is
        # gone (SMA-1075).
        callers = [m.start() for m in re.finditer(r"armFollowReturn\(\);", js)]
        self.assertEqual(len(callers), 2)
        for pos in callers:
            self.assertIn('trackEvent("click_story"', js[max(0, pos - 600):pos])
        self.assertEqual(sorted(re.findall(r'maybeShowFollowPrompt\("(\w+)"\)', js)),
                         ["click", "return", "scroll"])
        self.assertNotIn("FOLLOW_PROMPT_DWELL_MS", js.split("var FOLLOW_PROMPT_KEY", 1)[1])
        ret = re.search(r"function armFollowReturn\(\) \{(.*?)\n  \}", js, re.S).group(1)
        self.assertIn('panelLevel !== "country"', ret)
        self.assertIn("document.hidden", ret)
        self.assertIn('document.addEventListener("visibilitychange"', js)
        render = re.search(r"function renderStories\(.*?\n  \}", js, re.S).group(0)
        self.assertIn("armFollowRead(items.length > 0)", render)
        arm = re.search(r"function armFollowRead\(hasStories\) \{(.*?)\n  \}", js, re.S).group(1)
        self.assertIn('panelLevel === "country"', arm)
        self.assertIn('toggleFollow("prompt")', js)

    def test_follow_prompt_copy_and_buttons(self):
        # SMA-1049: benefit copy, a named Follow and an explicit "Not now",
        # both >=44px tap targets. SMA-1075: the copy names the real payoff
        # (the homepage "You follow" strip with new-story counts) and a
        # follow from the prompt confirms where to find it.
        js = open(os.path.join(main.STATIC_DIR, "app.js"), encoding="utf-8").read()
        self.assertIn('tr("follow_prompt_title", "Follow {country}?"', js)
        # SMA-1075 (Jan 2): since SMA-1103 the strip is on every page.
        self.assertIn("appears at the top of every page with a count of its new stories", js)
        self.assertIn("One tap, no account.", js)
        self.assertIn("Find it at the top of every page next time.", js)
        self.assertNotIn("top of the homepage", js)
        self.assertIn('tr("follow_prompt_done_title", "★ Following {country}"', js)
        yes = re.search(r'followPromptYes\.addEventListener\("click", function \(\) \{(.*?)\n  \}\);', js, re.S).group(1)
        self.assertIn("confirmFollowPrompt(admin)", yes)
        # The strip that copy promises: rendered first in the homepage map column.
        page = self._html(main.index(_request("/")))
        col = page[page.find('<section class="map-col">'):]
        self.assertLess(col.find('id="followStrip"'), col.find('class="map-wrap"'))
        self.assertIn('tr("follow_prompt_yes", "☆ Follow {country}"', js)
        self.assertIn('tr("follow_prompt_no", "Not now")', js)
        page = self._html(main.country_page("cambodia", _request("/country/cambodia")))
        self.assertRegex(page, r'<button id="followPromptNo"[^>]*>Not now</button>')
        css = open(os.path.join(main.STATIC_DIR, "style.css"), encoding="utf-8").read()
        self.assertRegex(css, r"\.follow-prompt \.btn \{[^}]*min-height: 44px")
        # SMA-1075: docked (fixed) on every viewport, not only on mobile, so
        # it is on screen wherever the reader scrolled the panel.
        desktop = css.split("@media (max-width: 900px)", 1)[0]
        self.assertRegex(desktop, r"\.follow-prompt \{[^}]*position: fixed")
        self.assertRegex(desktop, r"\.follow-prompt\.done \.follow-prompt-actions \{ display: none; \}")

    def test_session_log_accepts_follow_events(self):
        sid = "a" * 32
        for ev in ("follow_country", "unfollow_country",
                   "follow_strip_shown", "follow_strip_click",
                   "follow_prompt_shown", "follow_prompt_dismissed"):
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
