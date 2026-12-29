"""SMA-1072: Google News sitemap + IndexNow ping after each crawl.

Offline: handlers run against a throwaway SQLite file; the IndexNow HTTP
call is always a fake (no network in tests).

Run: python -m unittest discover -s tests -t .
"""
import os
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from unittest import mock

from app import config, crawler, db, indexnow, main
from tests.test_head_requests import _call

SM = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
NEWS = "{http://www.google.com/schemas/sitemap-news/0.9}"


def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


class NewsSitemapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _add(self, country, title, hours_ago, n=0, region="western-europe", cont="europe"):
        db.upsert_headline(cont, region, country, title, "",
                           f"https://example.org/{country}/{n}", "Outlet", _ago(hours_ago))

    def _urls(self):
        resp = main.sitemap_news()
        self.assertEqual(resp.media_type, "application/xml")
        root = ET.fromstring(resp.body)  # well-formed XML or this raises
        self.assertEqual(root.tag, SM + "urlset")
        return root.findall(SM + "url")

    def test_structure_window_and_order(self):
        self._add("France", "Paris old", 60, 1)            # outside 48h
        self._add("France", "Paris new", 5, 2)
        self._add("France", "Paris older", 10, 3)
        self._add("Japan", "Tokyo", 1, 1, "east-asia", "asia-pacific")
        self._add("Germany", "Berlin stale", 50, 1)        # only story is >48h
        urls = self._urls()
        locs = [u.findtext(SM + "loc") for u in urls]
        # One entry per country (a loc may appear once), newest first; the
        # country with nothing in the window is absent.
        self.assertEqual(locs, ["https://globalnewsmap.net/country/japan",
                                "https://globalnewsmap.net/country/france"])
        news = urls[1].find(NEWS + "news")
        pub = news.find(NEWS + "publication")
        self.assertEqual(pub.findtext(NEWS + "name"), "Global News Map")
        self.assertEqual(pub.findtext(NEWS + "language"), "en")
        self.assertEqual(news.findtext(NEWS + "title"), "Paris new")
        when = datetime.fromisoformat(news.findtext(NEWS + "publication_date"))
        self.assertIsNotNone(when.tzinfo)
        self.assertLess(abs((datetime.now(timezone.utc) - when) - timedelta(hours=5)),
                        timedelta(minutes=5))

    def test_escaping(self):
        self._add("France", 'Q&A: "Brexit" <live> it\'s on', 1)
        urls = self._urls()
        self.assertEqual(urls[0].find(NEWS + "news").findtext(NEWS + "title"),
                         'Q&A: "Brexit" <live> it\'s on')
        self.assertIn(b"Q&amp;A: &quot;Brexit&quot; &lt;live&gt;", main.sitemap_news().body)

    def test_no_future_dates(self):
        # published_at may run up to 1h ahead (SMA-693).
        db.upsert_headline("europe", "western-europe", "France", "Ahead", "",
                           "https://example.org/fr/ahead", "Outlet",
                           (datetime.now(timezone.utc) + timedelta(minutes=50)).isoformat())
        date = self._urls()[0].find(NEWS + "news").findtext(NEWS + "publication_date")
        self.assertLessEqual(datetime.fromisoformat(date),
                             datetime.now(timezone.utc) + timedelta(seconds=1))

    def test_cap(self):
        for i, (_c, region, country) in enumerate(config.iter_countries()):
            if i >= 6:
                break
            self._add(country["name"], f"Story {i}", i + 1, i, region["slug"], _c["slug"])
        with mock.patch.object(main, "NEWS_SITEMAP_MAX", 4):
            urls = self._urls()
        self.assertEqual(len(urls), 4)
        titles = [u.find(NEWS + "news").findtext(NEWS + "title") for u in urls]
        self.assertEqual(titles, ["Story 0", "Story 1", "Story 2", "Story 3"])

    def test_empty_db_is_valid(self):
        self.assertEqual(self._urls(), [])

    def test_head_and_key_file(self):
        self._add("France", "Paris", 1)
        for path in ("/sitemap-news.xml", f"/{indexnow.KEY}.txt"):
            g_status, g_headers, g_body = _call("GET", path)
            h_status, h_headers, h_body = _call("HEAD", path)
            self.assertEqual((g_status, h_status), (200, 200), path)
            self.assertEqual(h_body, b"")
            self.assertEqual(h_headers.get("content-type"), g_headers.get("content-type"))
        status, headers, body = _call("GET", f"/{indexnow.KEY}.txt")
        self.assertEqual(body.decode(), indexnow.KEY)
        self.assertTrue(headers["content-type"].startswith("text/plain"))

    def test_llms_txt_mentions_news_sitemap(self):
        self.assertIn("https://globalnewsmap.net/sitemap-news.xml",
                      main.llms_txt().body.decode())


class IndexNowTest(unittest.TestCase):
    def test_key_is_public_hex(self):
        self.assertRegex(indexnow.KEY, r"^[0-9a-f]{32}$")

    def test_payload(self):
        p = indexnow.build_payload(["South Korea", "France", "France", ""])
        self.assertEqual(p["host"], "globalnewsmap.net")
        self.assertEqual(p["key"], indexnow.KEY)
        self.assertEqual(p["keyLocation"], f"https://globalnewsmap.net/{indexnow.KEY}.txt")
        self.assertEqual(p["urlList"], [
            "https://globalnewsmap.net/",
            "https://globalnewsmap.net/top",
            "https://globalnewsmap.net/world-in-5",
            "https://globalnewsmap.net/country/france",
            "https://globalnewsmap.net/country/south-korea",
        ])
        # Slugs match the site's country URLs.
        for _c, _r, country in config.iter_countries():
            self.assertEqual(indexnow._slug(country["name"]), main.country_slug(country["name"]))

    def test_payload_cap(self):
        many = [f"Country {i:04d}" for i in range(500)]
        p = indexnow.build_payload(many)
        self.assertEqual(len(p["urlList"]), 3 + indexnow.MAX_COUNTRY_URLS)

    def test_disabled_by_default(self):
        post = mock.Mock()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("INDEXNOW_ENABLED", None)
            self.assertIsNone(indexnow.ping(["France"], post=post))
            with mock.patch.object(indexnow.requests, "post") as real:
                self.assertIsNone(indexnow.ping(["France"]))
                real.assert_not_called()
        post.assert_not_called()

    def test_enabled_posts_once(self):
        post = mock.Mock(return_value=mock.Mock(status_code=202))
        with mock.patch.dict(os.environ, {"INDEXNOW_ENABLED": "1"}):
            self.assertEqual(indexnow.ping({"France"}, post=post), 202)
            # Nothing new stored -> no ping at all.
            self.assertIsNone(indexnow.ping(set(), post=post))
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.indexnow.org/indexnow")
        self.assertEqual(kwargs["timeout"], indexnow.TIMEOUT_S)
        self.assertIn("https://globalnewsmap.net/country/france", kwargs["json"]["urlList"])

    def test_failures_never_raise(self):
        with mock.patch.dict(os.environ, {"INDEXNOW_ENABLED": "1"}):
            boom = mock.Mock(side_effect=OSError("network down"))
            self.assertIsNone(indexnow.ping(["France"], post=boom))
            bad = mock.Mock(return_value=mock.Mock(status_code=403))
            self.assertEqual(indexnow.ping(["France"], post=bad), 403)


class CrawlPingTest(unittest.TestCase):
    """run_crawl pings once with exactly the countries that stored new stories."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _feed(self):
        return {"url": "https://example.org/rss", "name": "Example",
                "subscribers": [{"continent": "europe", "region": "western-europe",
                                 "country": "France", "source_name": "Example"}]}

    def _items(self):
        return [{"title": "Paris headline", "summary": "", "url": "https://example.org/a/1",
                 "published_at": _ago(1)}]

    def test_changed_countries_reported_once_per_crawl(self):
        with mock.patch.object(config, "iter_feeds", return_value=[self._feed()]), \
             mock.patch.object(crawler, "crawl_feed", return_value=(self._items(), None)), \
             mock.patch.object(indexnow, "ping") as ping:
            main.run_crawl()
            ping.assert_called_once_with({"France"})
            main.run_crawl()  # same story again: nothing new
            self.assertEqual(ping.call_args_list[1], mock.call(set()))

    def test_crawl_failure_still_safe(self):
        with mock.patch.object(crawler, "crawl_all", side_effect=RuntimeError("x")), \
             mock.patch.object(indexnow, "ping") as ping:
            main.run_crawl()  # must not raise
        ping.assert_called_once_with(set())


if __name__ == "__main__":
    unittest.main()
