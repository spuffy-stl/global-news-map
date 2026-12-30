"""SMA-926: crawler gating + daily pacing of translation spend.

Offline only (same harness as test_translation_cache: "dev" provider,
real providers and the HTTP session stubbed to fail).

Run: python -m unittest discover -s tests
"""
import calendar
import unittest
from datetime import datetime, timezone

from starlette.requests import Request

from app import config, db, i18n, main
from tests.test_translation_cache import COUNTRY, CacheTestBase

CHROME = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
GOOGLEBOT = ("Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) "
             "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile "
             "Safari/537.36 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)")
BINGBOT = "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)"
AHREFS = "Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)"
GPTBOT = ("Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; "
          "GPTBot/1.2; +https://openai.com/gptbot)")


def _days_left():
    now = datetime.now(timezone.utc)
    return calendar.monthrange(now.year, now.month)[1] - now.day + 1


class ClientClassTest(unittest.TestCase):
    def test_classification(self):
        self.assertEqual(i18n.client_class(CHROME), ("human", ""))
        self.assertEqual(i18n.client_class(GOOGLEBOT), ("indexer", "googlebot"))
        self.assertEqual(i18n.client_class(BINGBOT), ("indexer", "bingbot"))
        self.assertEqual(i18n.client_class(AHREFS)[0], "bot")
        self.assertEqual(i18n.client_class(GPTBOT)[0], "bot")
        self.assertEqual(i18n.client_class("python-requests/2.32")[0], "bot")
        self.assertEqual(i18n.client_class("curl/8.5.0")[0], "bot")
        self.assertEqual(i18n.client_class(""), ("bot", "no-ua"))
        self.assertEqual(i18n.client_class(None), ("bot", "no-ua"))


class BotGatingTest(CacheTestBase):
    def setUp(self):
        super().setUp()
        for i in range(3):
            self.add("Grève générale numéro %d à Paris" % i, "https://lemonde.fr/g/%d" % i)

    def translated(self, out):
        return sum("title_translated" in it for it in out.values())

    def test_bot_gets_originals_and_no_provider_call(self):
        for ua in (AHREFS, GPTBOT, "", "curl/8.5.0"):
            out = self.view(user_agent=ua)
            self.assertEqual(self.translated(out), 0, ua)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.usage()["chars"], 0)

    def test_googlebot_is_translated(self):
        out = self.view(user_agent=GOOGLEBOT)
        self.assertEqual(self.translated(out), 3)
        self.assertEqual(len(self.calls), 1)

    def test_browser_is_translated(self):
        out = self.view(user_agent=CHROME)
        self.assertEqual(self.translated(out), 3)
        self.assertEqual(len(self.calls), 1)

    def test_bot_still_served_cached_translations(self):
        self.view(user_agent=CHROME)
        self.calls.clear()
        out = self.view(user_agent=AHREFS)
        self.assertEqual(self.translated(out), 3)
        self.assertEqual(self.calls, [])

    def test_repeat_view_spends_nothing(self):
        self.view(user_agent=CHROME)
        spent = self.usage()["chars"]
        self.calls.clear()
        self.view(user_agent=CHROME)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.usage()["chars"], spent)


class DailyPacingTest(CacheTestBase):
    SIZE = len("Titre français numéro 00")

    def setUp(self):
        super().setUp()
        config.TRANSLATION_DAILY_PACING = True
        for i in range(10):
            self.add("Titre français numéro %02d" % i, "https://lemonde.fr/p/%d" % i)

    def test_day_spend_capped_at_daily_allowance(self):
        # Today's allowance = room for 4 titles.
        config.TRANSLATION_MONTHLY_CHAR_BUDGET = _days_left() * (4 * self.SIZE + 1)
        self.view(user_agent=CHROME)
        self.assertEqual(self.usage()["chars"], 4 * self.SIZE)
        self.assertEqual(db.get_translation_usage(i18n._day())["chars"], 4 * self.SIZE)
        self.calls.clear()
        self.view(user_agent=CHROME)
        self.assertEqual(self.calls, [])  # spent for today

    def test_earlier_spend_shrinks_allowance(self):
        # Earlier this month (not today) already used half the budget.
        budget = _days_left() * (8 * self.SIZE + 1)
        config.TRANSLATION_MONTHLY_CHAR_BUDGET = budget
        db.add_translation_usage(i18n._month(), budget // 2)
        self.view(user_agent=CHROME)
        self.assertEqual(db.get_translation_usage(i18n._day())["chars"], 4 * self.SIZE)

    def test_indexer_gets_share_and_humans_keep_the_rest(self):
        config.TRANSLATION_MONTHLY_CHAR_BUDGET = _days_left() * (4 * self.SIZE + 1)
        self.addCleanup(setattr, config, "TRANSLATION_INDEXER_DAILY_SHARE",
                        config.TRANSLATION_INDEXER_DAILY_SHARE)
        config.TRANSLATION_INDEXER_DAILY_SHARE = 0.5
        self.view(user_agent=GOOGLEBOT)
        self.assertEqual(self.usage()["chars"], 2 * self.SIZE)
        self.calls.clear()
        self.view(user_agent=GOOGLEBOT)
        self.assertEqual(self.calls, [])
        self.view(user_agent=CHROME)
        self.assertEqual(self.usage()["chars"], 4 * self.SIZE)

    def test_pacing_off_spends_up_to_monthly_ceiling(self):
        config.TRANSLATION_DAILY_PACING = False
        # Room for all 10 titles even in the month's last days (Dec 30:
        # 2 days left made the ceiling 8 titles), still > a day's pace.
        config.TRANSLATION_MONTHLY_CHAR_BUDGET = max(_days_left() * (4 * self.SIZE + 1),
                                                     10 * self.SIZE + 1)
        self.view(user_agent=CHROME)
        self.assertEqual(self.usage()["chars"], 10 * self.SIZE)


class UsageDayAllowanceTest(CacheTestBase):
    """SMA-973: /api/status exposes today's paced allowance."""
    SIZE = DailyPacingTest.SIZE

    def setUp(self):
        super().setUp()
        config.TRANSLATION_DAILY_PACING = True
        self.addCleanup(setattr, config, "TRANSLATION_INDEXER_DAILY_SHARE",
                        config.TRANSLATION_INDEXER_DAILY_SHARE)
        config.TRANSLATION_INDEXER_DAILY_SHARE = 0.5
        for i in range(10):
            self.add("Titre français numéro %02d" % i, "https://lemonde.fr/u/%d" % i)

    def test_existing_keys_kept(self):
        u = i18n.usage()
        for key in ("month", "chars", "calls", "budget", "provider"):
            self.assertIn(key, u)

    def test_fresh_day_allowance(self):
        allowance = 4 * self.SIZE + 1
        config.TRANSLATION_MONTHLY_CHAR_BUDGET = _days_left() * allowance
        u = i18n.usage()
        self.assertEqual(u["day"], i18n._day())
        self.assertEqual(u["day_used"], 0)
        self.assertEqual(u["day_allowance"], allowance)
        self.assertEqual(u["day_left"], allowance)
        self.assertEqual(u["spend_left"], allowance)
        self.assertEqual(u["indexer_spend_left"], allowance // 2)
        self.assertEqual(u["day_by_client"], {"indexer": 0, "human": 0})

    def test_allowance_math_matches_pacing(self):
        allowance = 4 * self.SIZE + 1
        days = _days_left()
        config.TRANSLATION_MONTHLY_CHAR_BUDGET = days * allowance
        self.view(user_agent=GOOGLEBOT)  # indexer share: 2 titles
        self.view(user_agent=CHROME)     # humans take the rest: 2 more
        u = i18n.usage()
        self.assertEqual(u["day_used"], 4 * self.SIZE)
        self.assertEqual(u["chars"], 4 * self.SIZE)
        # Today's spend does not shrink today's allowance.
        self.assertEqual(u["day_allowance"], allowance)
        self.assertEqual(u["day_left"], 1)
        self.assertEqual(u["spend_left"], 1)
        self.assertEqual(u["indexer_spend_left"], 0)
        self.assertEqual(u["day_by_client"],
                         {"indexer": 2 * self.SIZE, "human": 2 * self.SIZE})

    def test_earlier_days_shrink_allowance(self):
        days = _days_left()
        budget = days * 1000
        config.TRANSLATION_MONTHLY_CHAR_BUDGET = budget
        db.add_translation_usage(i18n._month(), budget // 2)
        u = i18n.usage()
        self.assertEqual(u["day_allowance"], (budget - budget // 2) // days)

    def test_floors_at_zero_when_month_overspent(self):
        config.TRANSLATION_MONTHLY_CHAR_BUDGET = 1000
        db.add_translation_usage(i18n._month(), 1500)
        db.add_translation_usage(i18n._day(), 200)
        u = i18n.usage()
        self.assertEqual(u["day_allowance"], 0)
        self.assertEqual(u["day_left"], 0)
        self.assertEqual(u["spend_left"], 0)
        self.assertEqual(u["indexer_spend_left"], 0)

    def test_day_left_floors_at_zero(self):
        config.TRANSLATION_MONTHLY_CHAR_BUDGET = _days_left() * 100
        db.add_translation_usage(i18n._month(), 150)
        db.add_translation_usage(i18n._day(), 150)
        u = i18n.usage()
        self.assertEqual(u["day_allowance"], 100)
        self.assertEqual(u["day_left"], 0)
        self.assertEqual(u["spend_left"], 0)

    def test_pacing_off(self):
        config.TRANSLATION_DAILY_PACING = False
        config.TRANSLATION_MONTHLY_CHAR_BUDGET = 5000
        db.add_translation_usage(i18n._month(), 1200)
        u = i18n.usage()
        self.assertIsNone(u["day_allowance"])
        self.assertIsNone(u["day_left"])
        self.assertEqual(u["spend_left"], 3800)
        self.assertEqual(u["indexer_spend_left"], 3800)

    def test_status_endpoint_carries_day_keys(self):
        config.TRANSLATION_MONTHLY_CHAR_BUDGET = _days_left() * 100
        t = main.get_status()["translation"]
        for key in ("budget", "chars", "day_used", "day_allowance", "day_left",
                    "spend_left", "indexer_spend_left", "day_by_client"):
            self.assertIn(key, t)


class EndpointUserAgentTest(CacheTestBase):
    """The JSON APIs pass the request's User-Agent through (route called
    directly: starlette's TestClient needs a package the venv lacks)."""

    def setUp(self):
        super().setUp()
        self.add("Grève générale à Paris", "https://lemonde.fr/e/1")

    def get(self, ua):
        req = Request({"type": "http", "method": "GET", "path": "/api/headlines",
                       "headers": [(b"user-agent", ua.encode())]})
        return main.get_headlines(None, None, COUNTRY, 12, "en", request=req)

    def test_api_bot_vs_browser(self):
        self.assertNotIn("title_translated", self.get(AHREFS)[0])
        self.assertEqual(self.calls, [])
        self.assertIn("title_translated", self.get(CHROME)[0])
        self.assertEqual(len(self.calls), 1)

if __name__ == "__main__":
    unittest.main()
