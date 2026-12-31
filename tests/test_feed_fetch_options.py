"""SMA-937: per-feed fetch overrides in sources.yaml (user_agent,
stdlib_tls, timeout; SMA-984: attempts, retry_delay) reach the crawler's
request, and feeds without them keep the default session, User-Agent,
timeout and single 3s retry.

Offline: the sessions' get() is patched; no network.

Run: python -m unittest discover -s tests -t .
"""
import ssl
import unittest
from unittest import mock

from app import config, crawler


class _Resp:
    content = b"<rss/>"

    def raise_for_status(self):
        pass


class FeedFetchOptionsTest(unittest.TestCase):
    def _fetch(self, feed):
        with mock.patch.object(crawler._session, "get", return_value=_Resp()) as default, \
                mock.patch.object(crawler._stdlib_tls_session, "get", return_value=_Resp()) as stdlib:
            crawler._fetch(feed)
        return default, stdlib

    def test_defaults(self):
        default, stdlib = self._fetch({"name": "X", "url": "https://example.com/rss"})
        stdlib.assert_not_called()
        default.assert_called_once_with(
            "https://example.com/rss", headers=None, timeout=config.REQUEST_TIMEOUT)

    def test_user_agent_and_timeout_override(self):
        default, _ = self._fetch({"name": "X", "url": "https://example.com/rss",
                                  "user_agent": "GlobalNewsMap/1.0", "timeout": 75})
        default.assert_called_once_with(
            "https://example.com/rss", headers={"User-Agent": "GlobalNewsMap/1.0"}, timeout=75)

    def test_stdlib_tls_uses_stdlib_session(self):
        default, stdlib = self._fetch({"name": "X", "url": "https://example.com/rss",
                                       "stdlib_tls": True})
        default.assert_not_called()
        stdlib.assert_called_once()

    def test_stdlib_session_keeps_crawler_headers_and_stdlib_context(self):
        s = crawler._stdlib_tls_session
        self.assertEqual(s.headers["User-Agent"], config.USER_AGENT)
        self.assertEqual(s.headers["Referer"], crawler._session.headers["Referer"])
        adapter = s.get_adapter("https://example.com/")
        self.assertIsInstance(adapter, crawler._StdlibTLSAdapter)
        ctx = adapter.poolmanager.connection_pool_kw["ssl_context"]
        self.assertIsInstance(ctx, ssl.SSLContext)

    def test_default_retry_is_one_retry_after_3s(self):
        with mock.patch.object(crawler._session, "get", side_effect=OSError("down")) as get, \
                mock.patch.object(crawler.time, "sleep") as sleep:
            with self.assertRaises(OSError):
                crawler._fetch({"name": "X", "url": "https://example.com/rss"})
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(3)

    def test_attempts_and_retry_delay_override(self):
        # SMA-984: retry past the DNS TTL, succeed on the last attempt.
        with mock.patch.object(crawler._session, "get",
                               side_effect=[OSError("t/o"), OSError("t/o"), _Resp()]) as get, \
                mock.patch.object(crawler.time, "sleep") as sleep:
            body = crawler._fetch({"name": "X", "url": "https://example.com/rss",
                                   "attempts": 3, "retry_delay": 65})
        self.assertEqual(body, b"<rss/>")
        self.assertEqual(get.call_count, 3)
        self.assertEqual(sleep.call_args_list, [mock.call(65), mock.call(65)])

    def test_sources_yaml_options_reach_feed_index(self):
        feeds = {f["name"]: f for f in config.iter_feeds()}
        self.assertEqual(feeds["CBC"]["user_agent"], "GlobalNewsMap/1.0")
        self.assertTrue(feeds["Khaleej Times"]["stdlib_tls"])
        self.assertEqual(feeds["FBC News"]["timeout"], 45)  # SMA-996
        self.assertEqual(feeds["Kathmandu Post"]["timeout"], 45)  # SMA-1002
        self.assertEqual(feeds["Tasnim News"]["attempts"], 3)
        self.assertEqual(feeds["Tasnim News"]["retry_delay"], 65)
        # Options never leak onto feeds that don't set them.
        self.assertNotIn("user_agent", feeds["Global News"])
        self.assertNotIn("stdlib_tls", feeds["Gulf News"])

    def test_angola_o_pais_uses_naked_domain(self):
        # SMA-1002: www.opais.ao loops (508) in prod. Mozambique also has an
        # "O País", so look the feeds up by country, not by name.
        by_country = {s["country"]: f["url"] for f in config.iter_feeds()
                      if f["name"] == "O País" for s in f["subscribers"]}
        self.assertEqual(by_country["Angola"], "https://opais.ao/feed/")
        self.assertEqual(by_country["Mozambique"], "https://opais.co.mz/feed/")

    def test_angola_second_source_is_expansao(self):
        # SMA-1018: Correio Kianda went behind a JS bot-challenge.
        angola = [f for f in config.iter_feeds()
                  if any(s["country"] == "Angola" for s in f["subscribers"])]
        urls = {f["url"] for f in angola}
        self.assertIn("https://www.expansao.co.ao/rss", urls)
        self.assertNotIn("https://correiokianda.info/feed/", urls)
        self.assertGreaterEqual(len(angola), 2)

    def _country_urls(self, country):
        return {f["url"] for f in config.iter_feeds()
                if any(s["country"] == country for s in f["subscribers"])}

    def test_el_salvador_sources(self):
        # SMA-1054: El Diario de Hoy replaces Diario Co Latino.
        urls = self._country_urls("El Salvador")
        self.assertIn("https://www.eldiariodehoy.com/feed/", urls)
        self.assertIn("https://www.lapagina.com.sv/feed/", urls)
        self.assertNotIn("https://www.diariocolatino.com/feed/", urls)

    def test_nicaragua_uses_confidencial_news_section(self):
        # SMA-1054: the main feed is mostly opinion / world news.
        urls = self._country_urls("Nicaragua")
        self.assertEqual(urls, {"https://confidencial.digital/noticias/feed/"})

    def test_syria_north_press_replaces_enab_baladi(self):
        # SMA-1104: Enab Baladi 403s the prod IP; North Press Agency replaces it.
        urls = self._country_urls("Syria")
        self.assertIn("https://npasyria.com/en/feed/", urls)
        self.assertNotIn("https://english.enabbaladi.net/feed/", urls)

    def test_cambodia_drops_phnom_penh_post(self):
        # SMA-1104: Phnom Penh Post removed (dead since Dec 21); DAP News stays.
        urls = self._country_urls("Cambodia")
        self.assertEqual(urls, {"https://dap-news.com/feed/"})
        self.assertNotIn("Phnom Penh Post",
                         config.configured_sources()["Cambodia"])


if __name__ == "__main__":
    unittest.main()
