"""SMA-1033: the homepage render is cached for a few minutes, per variant.

Offline: the handler is called directly against a throwaway SQLite file.

Run: python -m unittest discover -s tests -t .
"""
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from starlette.requests import Request

from app import config, db, i18n, main

HUMAN_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"


def _request(path, headers=()):
    return Request({"type": "http", "method": "GET", "path": path,
                    "headers": [(k.encode(), v.encode()) for k, v in headers],
                    "query_string": b""})


class HomeCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH, config.TRANSLATION_ENABLED)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()
        main._home_cache.clear()
        self._add("First headline", "https://example.kh/a/1")

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH, config.TRANSLATION_ENABLED = self._saved
        main._home_cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _add(self, title, url):
        db.upsert_headline("asia-pacific", "southeast-asia", "Cambodia", title, "",
                           url, "Khmer Times", datetime.now(timezone.utc).isoformat())

    def _get(self, headers=()):
        resp = main.index(_request("/", headers))
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_second_request_is_served_from_cache(self):
        first = self._get().body.decode()
        self.assertIn("First headline", first)
        self._add("Second headline", "https://example.kh/a/2")
        with mock.patch.object(main.db, "get_top_headlines") as q:
            second = self._get().body.decode()
        q.assert_not_called()
        self.assertEqual(first, second)

    def test_entry_expires_after_ttl(self):
        self._get()
        self._add("Second headline", "https://example.kh/a/2")
        later = main.time.monotonic() + main._HOME_TTL_S + 1
        with mock.patch.object(main.time, "monotonic", return_value=later):
            page = self._get().body.decode()
        self.assertIn("Second headline", page)

    def test_variants_never_share_an_entry(self):
        config.TRANSLATION_ENABLED = True
        en = self._get([("accept-language", "en"), ("user-agent", HUMAN_UA)])
        es = self._get([("accept-language", "es"), ("user-agent", HUMAN_UA)])
        self.assertIn('<html lang="es">', es.body.decode())
        self.assertNotIn('<html lang="es">', en.body.decode())
        self.assertEqual(es.headers["content-language"], "es")
        # Same language, different switcher preference: the selected option differs.
        pref = self._get([("accept-language", "es"), ("user-agent", HUMAN_UA),
                          ("cookie", f"{i18n.COOKIE_NAME}=es")]).body.decode()
        self.assertIn('<option value="es" lang="es" selected>', pref)
        self.assertNotIn('<option value="es" lang="es" selected>', es.body.decode())
        # Bots get their own entry (localize() serves them cached translations only).
        self._get([("accept-language", "es"), ("user-agent", "curl/8.0")])
        self.assertEqual(
            set(main._home_cache),
            {("en", None, "human"), ("es", None, "human"),
             ("es", "es", "human"), ("es", None, "bot")})


if __name__ == "__main__":
    unittest.main()
