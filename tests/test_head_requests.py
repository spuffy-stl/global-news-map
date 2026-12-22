"""SMA-1036: HEAD is served on every public GET route, body-less.

Offline: the ASGI app is driven directly with hand-built scopes against a
throwaway SQLite file (starlette's TestClient needs httpx, which the venv
lacks). Lifespan is not run, so no scheduler or crawl starts.

Run: python -m unittest discover -s tests -t .
"""
import asyncio
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

from app import config, db, main, sessions

HUMAN_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"


def _call(method, path, query=""):
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": query.encode(),
        "headers": [(b"host", b"testserver"), (b"user-agent", HUMAN_UA.encode())],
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


class HeadRequestTest(unittest.TestCase):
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

    def assertHeadMirrorsGet(self, path, query=""):
        g_status, g_headers, g_body = _call("GET", path, query)
        h_status, h_headers, h_body = _call("HEAD", path, query)
        self.assertEqual(g_status, 200)
        self.assertTrue(g_body)
        self.assertEqual(h_status, g_status)
        self.assertEqual(h_body, b"")
        self.assertEqual(h_headers.get("content-type"), g_headers.get("content-type"))
        self.assertEqual(h_headers.get("content-length"), str(len(g_body)))

    def test_head_on_page_routes(self):
        self.assertHeadMirrorsGet("/")
        self.assertHeadMirrorsGet("/sitemap.xml")
        self.assertHeadMirrorsGet("/llms.txt")

    def test_head_on_api_routes(self):
        self.assertHeadMirrorsGet("/api/hierarchy")
        self.assertHeadMirrorsGet("/api/top-headlines")

    def test_head_keeps_error_status(self):
        status, _, body = _call("HEAD", "/api/headlines")
        self.assertEqual(status, 400)
        self.assertEqual(body, b"")

    def test_post_routes_still_reject_head(self):
        for path in ("/api/events", "/api/refresh"):
            status, headers, body = _call("HEAD", path)
            self.assertEqual(status, 405, path)
            self.assertEqual(headers.get("allow"), "POST")
            self.assertEqual(body, b"")

    def test_head_search_does_not_record_failed_search(self):
        status, _, body = _call("HEAD", "/api/search", "q=zzqxnomatch")
        self.assertEqual((status, body), (200, b""))
        self.assertEqual(db.get_failed_searches(), [])
        _call("GET", "/api/search", "q=zzqxnomatch")
        self.assertEqual([r["query"] for r in db.get_failed_searches()], ["zzqxnomatch"])


if __name__ == "__main__":
    unittest.main()
