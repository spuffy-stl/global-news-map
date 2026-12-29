"""SMA-1069: RSS 2.0 feeds (worldwide + per country) and autodiscovery.

Offline: the ASGI app is driven directly with hand-built scopes (as in
test_head_requests) against a throwaway SQLite file.

Run: python -m unittest discover -s tests -t .
"""
import asyncio
import os
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from unittest import mock

from app import config, db, i18n, main

DC = "{http://purl.org/dc/elements/1.1/}"
ATOM = "{http://www.w3.org/2005/Atom}"


def _call(path):
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": b"",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 1234), "server": ("testserver", 80),
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(main.app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], headers, body


class RssFeedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()
        main._home_cache.clear()
        now = datetime.now(timezone.utc).isoformat()
        db.upsert_headline("europe", "western-europe", "France",
                           "Grève & <manif> à Paris", "Les syndicats \"appellent\" à la grève.",
                           "https://lemonde.fr/a/1?x=1&y=2", "Le Monde", now)
        db.upsert_headline("asia-pacific", "east-asia", "Japan", "Tokyo headline", "",
                           "https://japantimes.co.jp/a/2", "The Japan Times", now)

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        main._home_cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _feed(self, path):
        status, headers, body = _call(path)
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("application/rss+xml"))
        self.assertEqual(headers["cache-control"], main.HTML_CACHE_PUBLIC)
        root = ET.fromstring(body)  # well-formed XML (escaping holds)
        self.assertEqual(root.tag, "rss")
        self.assertEqual(root.get("version"), "2.0")
        return root.find("channel")

    def _check_item(self, item):
        for tag in ("title", "link", "guid", "pubDate"):
            self.assertTrue((item.findtext(tag) or "").strip(), tag)
        self.assertEqual(item.find("guid").get("isPermaLink"), "false")
        self.assertIsNotNone(parsedate_to_datetime(item.findtext("pubDate")).tzinfo)
        self.assertTrue(item.findtext(DC + "creator"))

    def test_global_feed(self):
        ch = self._feed("/feed.xml")
        self.assertEqual(ch.findtext("title"), "Global News Map — top world headlines")
        self.assertEqual(ch.findtext("link"), "https://globalnewsmap.net/")
        self.assertTrue(ch.findtext("description"))
        parsedate_to_datetime(ch.findtext("lastBuildDate"))
        self_link = ch.find(ATOM + "link")
        self.assertEqual(self_link.get("href"), "https://globalnewsmap.net/feed.xml")
        self.assertEqual(self_link.get("rel"), "self")
        items = ch.findall("item")
        self.assertEqual(len(items), 2)
        for item in items:
            self._check_item(item)
        fr = next(i for i in items if i.findtext("category") == "France")
        self.assertEqual(fr.findtext("title"), "Grève & <manif> à Paris")
        self.assertEqual(fr.findtext("link"), "https://lemonde.fr/a/1?x=1&y=2")
        self.assertEqual(fr.findtext("description"), 'Les syndicats "appellent" à la grève.')
        self.assertEqual(fr.findtext(DC + "creator"), "Le Monde")
        self.assertRegex(fr.findtext("guid"), r"^globalnewsmap-story-\d+$")

    def test_country_feed(self):
        ch = self._feed("/country/france/feed.xml")
        self.assertEqual(ch.findtext("title"), "France News — Global News Map")
        self.assertEqual(ch.findtext("link"), "https://globalnewsmap.net/country/france")
        self.assertEqual(ch.find(ATOM + "link").get("href"),
                         "https://globalnewsmap.net/country/france/feed.xml")
        items = ch.findall("item")
        self.assertEqual([i.findtext("category") for i in items], ["France"])
        self._check_item(items[0])

    def test_empty_country_feed_is_valid(self):
        ch = self._feed("/country/chile/feed.xml")
        self.assertEqual(ch.findall("item"), [])

    def test_unknown_country_404(self):
        status, _headers, _body = _call("/country/atlantis/feed.xml")
        self.assertEqual(status, 404)

    def test_no_translation_calls(self):
        with mock.patch.object(i18n, "localize", side_effect=AssertionError("translated")):
            self._feed("/feed.xml")
            self._feed("/country/france/feed.xml")

    def test_autodiscovery_links(self):
        _s, _h, home = _call("/")
        self.assertIn('<link rel="alternate" type="application/rss+xml" '
                      'title="Global News Map — top world headlines" href="/feed.xml">',
                      home.decode())
        _s, _h, page = _call("/country/france")
        self.assertIn('type="application/rss+xml" title="France news — Global News Map" '
                      'href="/country/france/feed.xml">', page.decode())

    def test_llms_txt_mentions_feeds(self):
        text = main.llms_txt().body.decode()
        self.assertIn("https://globalnewsmap.net/feed.xml", text)
        self.assertIn("https://globalnewsmap.net/country/<slug>/feed.xml", text)


if __name__ == "__main__":
    unittest.main()
