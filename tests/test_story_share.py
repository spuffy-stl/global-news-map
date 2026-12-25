"""SMA-1051: per-story share — /story/<id> landing page with story-specific
OG/Twitter tags, the inline Share button on panel cards, feed image capture
and backfill, and the share_story analytics event.

Offline: ASGI scopes against a throwaway SQLite file (see
tests/test_head_requests.py). Run: python -m unittest discover -s tests -t .
"""
import os
import re
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import feedparser

from app import config, crawler, db, main, sessions
from tests.test_head_requests import _call

NOW = lambda: datetime.now(timezone.utc).isoformat()


def _meta(body, attr, name):
    m = re.search(r'<meta {}="{}" content="([^"]*)">'.format(attr, re.escape(name)), body)
    return m.group(1) if m else None


def _story_id(url, country):
    conn = sqlite3.connect(db.DB_PATH)
    try:
        return conn.execute(
            "SELECT id FROM headlines WHERE url = ? AND country = ?", (url, country)
        ).fetchone()[0]
    finally:
        conn.close()


class _DBTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH, sessions.DB_PATH,
                       config.TRANSLATION_ENABLED, config.GA_MEASUREMENT_ID)
        config.DATA_DIR = self.tmp
        config.TRANSLATION_ENABLED = False
        config.GA_MEASUREMENT_ID = ""
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        sessions.DB_PATH = os.path.join(self.tmp, "sessions.db")
        db.init_db()
        sessions.init_db()
        main._home_cache.clear()

    def tearDown(self):
        (config.DATA_DIR, db.DB_PATH, sessions.DB_PATH,
         config.TRANSLATION_ENABLED, config.GA_MEASUREMENT_ID) = self._saved
        main._home_cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, title="Flood waters recede in Phnom Penh", summary="Residents return home.",
            url="https://example.kh/a/1", source="Khmer Times", country="Cambodia",
            image_url=None):
        db.upsert_headline("asia-pacific", "southeast-asia", country, title, summary,
                           url, source, NOW(), image_url=image_url)
        return _story_id(url, country)


class StoryPageTest(_DBTest):
    def get(self, sid):
        status, headers, body = _call("GET", f"/story/{sid}")
        return status, headers, body.decode()

    def test_og_tags_with_image(self):
        sid = self.add(image_url="https://example.kh/img/flood.jpg")
        status, headers, body = self.get(sid)
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        self.assertEqual(_meta(body, "property", "og:type"), "article")
        self.assertEqual(_meta(body, "property", "og:site_name"), "Global News Map")
        self.assertEqual(_meta(body, "property", "og:title"), "Flood waters recede in Phnom Penh")
        self.assertEqual(_meta(body, "name", "twitter:title"), "Flood waters recede in Phnom Penh")
        desc = _meta(body, "property", "og:description")
        self.assertEqual(desc, "Residents return home. — Khmer Times, Cambodia")
        self.assertEqual(_meta(body, "name", "twitter:description"), desc)
        self.assertEqual(_meta(body, "name", "description"), desc)
        canonical = f"https://globalnewsmap.net/story/{sid}"
        self.assertEqual(_meta(body, "property", "og:url"), canonical)
        self.assertIn(f'<link rel="canonical" href="{canonical}">', body)
        self.assertEqual(_meta(body, "property", "og:image"), "https://example.kh/img/flood.jpg")
        self.assertEqual(_meta(body, "name", "twitter:image"), "https://example.kh/img/flood.jpg")
        self.assertIsNone(_meta(body, "property", "og:image:width"))  # not 1200x630
        self.assertEqual(_meta(body, "name", "twitter:card"), "summary_large_image")
        self.assertEqual(_meta(body, "name", "robots"), "noindex")
        # Visible content: headline, outlet, country link, image, CTA, share.
        self.assertIn('class="story-image" src="https://example.kh/img/flood.jpg"', body)
        self.assertIn('href="/country/cambodia"', body)
        self.assertIn("Read the full story at Khmer Times →", body)
        self.assertIn('href="https://example.kh/a/1"', body)
        self.assertIn(f'data-share-id="{sid}"', body)

    def test_default_image_without_story_image(self):
        sid = self.add()
        _, _, body = self.get(sid)
        self.assertEqual(_meta(body, "property", "og:image"), main.DEFAULT_OG_IMAGE)
        self.assertEqual(_meta(body, "name", "twitter:image"), main.DEFAULT_OG_IMAGE)
        self.assertEqual(_meta(body, "property", "og:image:width"), "1200")
        self.assertEqual(_meta(body, "property", "og:image:height"), "630")
        self.assertNotIn("story-image", body)

    def test_invalid_stored_image_falls_back(self):
        sid = self.add(image_url="javascript:alert(1)")
        _, _, body = self.get(sid)
        self.assertEqual(_meta(body, "property", "og:image"), main.DEFAULT_OG_IMAGE)
        self.assertNotIn("javascript:", body)

    def test_fallback_description_without_summary(self):
        sid = self.add(summary="")
        _, _, body = self.get(sid)
        desc = "From Khmer Times · Cambodia — via Global News Map"
        self.assertEqual(_meta(body, "property", "og:description"), desc)
        self.assertEqual(_meta(body, "name", "twitter:description"), desc)
        self.assertNotIn('class="story-summary"', body)

    def test_long_summary_truncated_at_word_boundary(self):
        sid = self.add(summary="word " * 100)
        _, _, body = self.get(sid)
        desc = _meta(body, "property", "og:description")
        self.assertTrue(desc.endswith("… — Khmer Times, Cambodia"), desc)
        self.assertLessEqual(len(desc), 230)
        self.assertNotIn("wor…", desc)

    def test_escaping(self):
        sid = self.add(title='He said "no" <script>alert(1)</script> & left',
                       summary='A "quoted" <b>summary</b>', source='Times "Daily"')
        _, _, body = self.get(sid)
        self.assertNotIn("<script>alert(1)", body)
        self.assertNotIn('"no"', body)
        self.assertIn("He said &quot;no&quot; &lt;script&gt;alert(1)&lt;/script&gt; &amp; left",
                      _meta(body, "property", "og:title"))
        self.assertIn("&quot;quoted&quot;", _meta(body, "property", "og:description"))
        self.assertIn("Times &quot;Daily&quot;", _meta(body, "property", "og:description"))

    def test_unknown_and_malformed_ids_404(self):
        for sid in ("999999", "abc", "-1", "1e3", "9" * 40):
            status, _, body = self.get(sid)
            self.assertEqual(status, 404, sid)
            self.assertIn('<meta name="robots" content="noindex">', body)
            self.assertIn('href="/"', body)

    def test_head_works(self):
        sid = self.add()
        g_status, _, g_body = _call("GET", f"/story/{sid}")
        h_status, h_headers, h_body = _call("HEAD", f"/story/{sid}")
        self.assertEqual((g_status, h_status), (200, 200))
        self.assertEqual(h_body, b"")
        self.assertEqual(h_headers["content-length"], str(len(g_body)))


class ShareButtonTest(_DBTest):
    def test_headline_queries_expose_id(self):
        sid = self.add()
        rows = db.get_headlines("country", "Cambodia", 10)
        self.assertEqual(rows[0]["id"], sid)
        self.assertEqual(db.get_top_headlines(10)[0]["id"], sid)
        self.assertEqual(db.get_headline_by_id(sid)["title"], "Flood waters recede in Phnom Penh")
        self.assertIsNone(db.get_headline_by_id(sid + 1000))

    def test_ssr_card_has_share_button(self):
        sid = self.add(title='Quote "here"')
        card = main._panel_card(db.get_headlines("country", "Cambodia", 10)[0], "country")
        self.assertIn('<div class="story-cta">', card)
        cta = card[card.index('<div class="story-cta">'):]
        self.assertIn(f'<button type="button" class="story-share" data-share-id="{sid}"', cta)
        self.assertIn('data-share-title="Quote &quot;here&quot;"', cta)
        self.assertIn('data-share-source="Khmer Times"', cta)
        self.assertIn('data-share-country="Cambodia"', cta)
        self.assertIn(">↗ Share</button></div>", cta)

    def test_card_without_id_has_no_button(self):
        self.assertNotIn("story-share", main._panel_card({"title": "x", "url": "https://a/"}, "world"))

    def test_country_and_home_pages_render_share(self):
        sid = self.add()
        _, _, body = _call("GET", "/country/cambodia")
        self.assertIn(f'data-share-id="{sid}"', body.decode())
        _, _, body = _call("GET", "/")
        self.assertIn(f'data-share-id="{sid}"', body.decode())

    def test_js_card_renders_share(self):
        with open(os.path.join(main.STATIC_DIR, "app.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn("function shareButtonHTML(s)", js)
        self.assertIn("shareButtonHTML(s) + \"</div>\"", js)
        self.assertIn('trackEvent("share_story"', js)
        self.assertIn('"/story/"', js)
        self.assertIn("AbortError", js)


class ImageBackfillTest(_DBTest):
    def test_migration_adds_image_url(self):
        os.remove(db.DB_PATH)
        conn = sqlite3.connect(db.DB_PATH)
        conn.execute(
            "CREATE TABLE headlines (id INTEGER PRIMARY KEY AUTOINCREMENT, continent TEXT NOT NULL,"
            " region TEXT NOT NULL, country TEXT NOT NULL, title TEXT NOT NULL, summary TEXT,"
            " url TEXT NOT NULL, source TEXT, published_at TEXT, fetched_at TEXT NOT NULL,"
            " title_norm TEXT, UNIQUE(url, country))"
        )
        conn.execute(
            "INSERT INTO headlines (continent, region, country, title, url, fetched_at)"
            " VALUES ('asia-pacific', 'southeast-asia', 'Cambodia', 'Old', 'https://e/1', ?)", (NOW(),)
        )
        conn.commit()
        conn.close()
        db.init_db()
        row = db.get_headline_by_id(1)
        self.assertIn("image_url", row)
        self.assertIsNone(row["image_url"])

    def test_migration_through_uniqueness_rebuild(self):
        os.remove(db.DB_PATH)
        conn = sqlite3.connect(db.DB_PATH)
        conn.execute(
            "CREATE TABLE headlines (id INTEGER PRIMARY KEY AUTOINCREMENT, continent TEXT NOT NULL,"
            " region TEXT NOT NULL, country TEXT NOT NULL, title TEXT NOT NULL, summary TEXT,"
            " url TEXT NOT NULL UNIQUE, source TEXT, published_at TEXT, fetched_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO headlines (continent, region, country, title, url, fetched_at)"
            " VALUES ('asia-pacific', 'southeast-asia', 'Cambodia', 'Old', 'https://e/1', ?)", (NOW(),)
        )
        conn.commit()
        conn.close()
        db.init_db()
        self.add(title="Old", url="https://e/1", image_url="https://e/i.png")
        self.assertEqual(db.get_headline_by_id(1)["image_url"], "https://e/i.png")

    def test_recrawl_backfills_missing_image(self):
        sid = self.add()
        self.assertIsNone(db.get_headline_by_id(sid)["image_url"])
        # Same story re-crawled (hits the SMA-695 48h title dupe early return).
        self.add(image_url="https://example.kh/img/1.jpg")
        self.assertEqual(db.get_headline_by_id(sid)["image_url"], "https://example.kh/img/1.jpg")
        # An existing image is never overwritten.
        self.add(image_url="https://example.kh/img/2.jpg")
        self.assertEqual(db.get_headline_by_id(sid)["image_url"], "https://example.kh/img/1.jpg")

    def test_upsert_without_image_param_still_works(self):
        db.upsert_headline("asia-pacific", "southeast-asia", "Cambodia", "T", "", "https://e/2",
                           "S", NOW())
        self.assertEqual(len(db.get_headlines("country", "Cambodia", 10)), 1)


RSS = """<?xml version="1.0"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
<channel><title>t</title><link>https://news.example/</link>
<item><title>Media content</title><link>https://news.example/a/1</link>
  <media:content url="https://cdn.example/1.jpg" medium="image" type="image/jpeg"/></item>
<item><title>Thumbnail</title><link>https://news.example/a/2</link>
  <media:thumbnail url="https://cdn.example/2.jpg"/></item>
<item><title>Enclosure</title><link>https://news.example/a/3</link>
  <enclosure url="https://cdn.example/3.png" type="image/png" length="1"/></item>
<item><title>Img tag</title><link>https://news.example/a/4</link>
  <description>&lt;p&gt;&lt;img src="/img/4.jpg" alt=""&gt;Body text&lt;/p&gt;</description></item>
<item><title>Data uri</title><link>https://news.example/a/5</link>
  <description>&lt;img src="data:image/png;base64,AAAA"&gt;Text</description></item>
<item><title>Audio enclosure</title><link>https://news.example/a/6</link>
  <enclosure url="https://cdn.example/6.mp3" type="audio/mpeg" length="1"/></item>
<item><title>No image</title><link>https://news.example/a/7</link><description>Plain</description></item>
<item><title>Bad scheme</title><link>https://news.example/a/8</link>
  <media:thumbnail url="ftp://cdn.example/8.jpg"/></item>
</channel></rss>"""


class CrawlerImageTest(unittest.TestCase):
    def crawl(self):
        feed = {"name": "t", "url": "https://news.example/rss"}
        with mock.patch.object(crawler, "_fetch", return_value=RSS.encode()), \
                mock.patch.object(crawler.time, "sleep"):
            items, err = crawler.crawl_feed(feed)
        self.assertIsNone(err)
        return {i["title"]: i for i in items}

    def test_extraction_priority_and_validation(self):
        items = self.crawl()
        self.assertEqual(items["Media content"]["image_url"], "https://cdn.example/1.jpg")
        self.assertEqual(items["Thumbnail"]["image_url"], "https://cdn.example/2.jpg")
        self.assertEqual(items["Enclosure"]["image_url"], "https://cdn.example/3.png")
        self.assertEqual(items["Img tag"]["image_url"], "https://news.example/img/4.jpg")
        self.assertEqual(items["Img tag"]["summary"], "Body text")
        self.assertIsNone(items["Data uri"]["image_url"])
        self.assertIsNone(items["Audio enclosure"]["image_url"])
        self.assertIsNone(items["No image"]["image_url"])
        self.assertIsNone(items["Bad scheme"]["image_url"])

    def test_validation_helper(self):
        v = crawler._valid_image_url
        self.assertIsNone(v("", "https://a/"))
        self.assertIsNone(v(None, "https://a/"))
        self.assertIsNone(v("https://a/" + "x" * 2000, "https://a/"))
        self.assertIsNone(v("javascript:alert(1)", "https://a/"))
        self.assertEqual(v("//cdn.a/i.jpg", "https://a/x"), "https://cdn.a/i.jpg")

    def test_broken_entry_never_raises(self):
        entry = feedparser.FeedParserDict(media_content="not-a-list-of-dicts")
        self.assertIsNone(crawler._entry_image(entry, "https://a/"))


class ShareStoryEventTest(unittest.TestCase):
    def test_allowlisted(self):
        self.assertIn("share_story", sessions.EVENTS)
        self.assertIn("share_story", sessions.INTERACTION_EVENTS)
        self.assertIn("share_story", dict(sessions.STAGES))
        for k in ("level", "source", "country", "method", "story"):
            self.assertIn(k, sessions.PROP_LIMITS)


if __name__ == "__main__":
    unittest.main()
