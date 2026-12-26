"""SMA-1057: Cache-Control on HTML pages, never on /api/* or with Set-Cookie.

Cloudflare ignores Vary, so only HTML identical for every visitor of a URL
is public. With translation on, the language-negotiated pages (/, /country,
/region, /story) must stay out of shared caches.

Offline: the ASGI app is driven directly (see test_head_requests).

Run: python -m unittest discover -s tests -t .
"""
import asyncio
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

from fastapi.responses import HTMLResponse

from app import config, db, main, sessions
from tests.test_head_requests import _call

PUBLIC = "public, s-maxage=300, stale-while-revalidate=600"
LANG_PAGES = ("/", "/country/cambodia", "/region/southeast-asia")
FIXED_PAGES = ("/top", "/world-in-5")
API_PATHS = ("/api/hierarchy", "/api/top-headlines", "/api/status")


class HtmlCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH, sessions.DB_PATH,
                       config.TRANSLATION_ENABLED)
        config.DATA_DIR = self.tmp
        config.TRANSLATION_ENABLED = False
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        sessions.DB_PATH = os.path.join(self.tmp, "sessions.db")
        db.init_db()
        main._home_cache.clear()
        db.upsert_headline("asia-pacific", "southeast-asia", "Cambodia", "First headline", "",
                           "https://example.kh/a/1", "Khmer Times",
                           datetime.now(timezone.utc).isoformat())

    def tearDown(self):
        (config.DATA_DIR, db.DB_PATH, sessions.DB_PATH,
         config.TRANSLATION_ENABLED) = self._saved
        main._home_cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def get(self, path):
        status, headers, _ = _call("GET", path)
        self.assertEqual(status, 200, path)
        self.assertNotIn("set-cookie", headers, path)
        return headers

    def test_pages_public_with_translation_off(self):
        for path in LANG_PAGES + FIXED_PAGES:
            self.assertEqual(self.get(path).get("cache-control"), PUBLIC, path)

    def test_language_negotiated_pages_private_with_translation_on(self):
        config.TRANSLATION_ENABLED = True
        for path in LANG_PAGES:
            headers = self.get(path)
            self.assertEqual(headers.get("cache-control"), "private, no-cache", path)
            self.assertNotIn("public", headers["cache-control"])
            self.assertIn("Accept-Language", headers.get("vary", ""))

    def test_fixed_english_pages_public_with_translation_on(self):
        config.TRANSLATION_ENABLED = True
        for path in FIXED_PAGES:
            headers = self.get(path)
            self.assertEqual(headers.get("cache-control"), PUBLIC, path)
            self.assertEqual(headers.get("content-language"), None, path)

    def test_head_carries_same_cache_control(self):
        for path in ("/", "/world-in-5"):
            _, headers, body = _call("HEAD", path)
            self.assertEqual(body, b"")
            self.assertEqual(headers.get("cache-control"), PUBLIC, path)

    def test_api_never_publicly_cacheable(self):
        for translation in (False, True):
            config.TRANSLATION_ENABLED = translation
            for path in API_PATHS:
                status, headers, _ = _call("GET", path)
                self.assertEqual(status, 200, path)
                self.assertNotIn("public", headers.get("cache-control", ""), path)

    def test_not_found_pages_not_cached(self):
        status, headers, _ = _call("GET", "/country/atlantis")
        self.assertEqual(status, 404)
        self.assertNotIn("cache-control", headers)


class CachePolicyGuardTest(unittest.TestCase):
    """The guard downgrades a public Cache-Control on /api/* or with Set-Cookie."""

    def run_guarded(self, path, headers):
        inner = HTMLResponse("x", headers=headers)
        guard = main.CachePolicyGuardMiddleware(inner)
        scope = {"type": "http", "method": "GET", "path": path, "headers": []}
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        asyncio.run(guard(scope, receive, send))
        start = next(m for m in sent if m["type"] == "http.response.start")
        return [(k.decode(), v.decode()) for k, v in start["headers"]
                if k.lower() == b"cache-control"]

    def test_set_cookie_downgrades_public(self):
        inner_headers = {"Cache-Control": PUBLIC, "Set-Cookie": "a=b"}
        self.assertEqual(self.run_guarded("/", inner_headers),
                         [("cache-control", "private, no-store")])

    def test_api_downgrades_public(self):
        self.assertEqual(self.run_guarded("/api/x", {"Cache-Control": PUBLIC}),
                         [("cache-control", "private, no-store")])

    def test_plain_html_keeps_public(self):
        self.assertEqual(self.run_guarded("/", {"Cache-Control": PUBLIC}),
                         [("cache-control", PUBLIC)])


if __name__ == "__main__":
    unittest.main()
