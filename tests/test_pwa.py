"""SMA-1070: PWA installability — manifest, service worker, head tags.

Offline: handlers are called directly against a throwaway SQLite file.

Run: python -m unittest discover -s tests -t .
"""
import json
import os
import shutil
import tempfile
import unittest

from starlette.requests import Request

from app import config, db, main


def _request(path):
    return Request({"type": "http", "method": "GET", "path": path,
                    "headers": [], "query_string": b""})


class PwaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()
        main._home_cache.clear()

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        main._home_cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_manifest(self):
        resp = main.web_manifest()
        self.assertEqual(resp.media_type, "application/manifest+json")
        m = json.loads(resp.body)
        self.assertEqual(m["name"], "Global News Map")
        self.assertTrue(m["short_name"])
        self.assertEqual(m["start_url"], "/")
        self.assertEqual(m["display"], "standalone")
        self.assertEqual(m["theme_color"], "#0b1220")
        self.assertEqual(m["background_color"], "#0b1220")
        sizes = {(i["sizes"], i["purpose"]) for i in m["icons"]}
        self.assertIn(("192x192", "any"), sizes)
        self.assertIn(("512x512", "any"), sizes)
        self.assertIn(("512x512", "maskable"), sizes)
        for icon in m["icons"]:
            path = os.path.join(main.STATIC_DIR, icon["src"][len("/static/"):])
            self.assertTrue(os.path.isfile(path), icon["src"])
        self.assertTrue(os.path.isfile(
            os.path.join(main.STATIC_DIR, "icons", "apple-touch-icon.png")))

    def test_service_worker(self):
        resp = main.service_worker()
        self.assertEqual(resp.media_type, "application/javascript")
        self.assertIn("no-cache", resp.headers["cache-control"])
        js = resp.body.decode()
        self.assertRegex(js, r'var CACHE = "gnm-static-\d+-\d+";')
        self.assertIn('url.pathname.indexOf("/static/") !== 0) return;', js)
        self.assertIn('req.method !== "GET"', js)
        self.assertIn("caches.delete", js)

    def test_head_tags_on_app_pages(self):
        pages = {
            "/": main.index(_request("/")).body.decode(),
            "/country/france": main.country_page("france", _request("/country/france")).body.decode(),
            "/region/caribbean": main.region_page("caribbean", _request("/region/caribbean")).body.decode(),
            "/top": main.top_stories().body.decode(),
            "/world-in-5": main.world_in_5().body.decode(),
        }
        for path, page in pages.items():
            head = page.split("</head>", 1)[0]
            self.assertIn('<meta name="theme-color" content="#0b1220">', head, path)
            self.assertIn('<link rel="manifest" href="/manifest.webmanifest">', head, path)
            self.assertIn('<link rel="apple-touch-icon" href="/static/icons/apple-touch-icon.png">',
                          head, path)

    def test_app_js_registers_guarded_worker(self):
        with open(os.path.join(main.STATIC_DIR, "app.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn('"serviceWorker" in navigator', js)
        self.assertIn('location.protocol === "https:"', js)
        self.assertIn('navigator.serviceWorker.register("/sw.js")', js)


if __name__ == "__main__":
    unittest.main()
