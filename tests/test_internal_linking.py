"""SMA-1068: homepage country/region directory + /top country links.

Offline: the handlers are called directly against a throwaway SQLite file.

Run: python -m unittest discover -s tests -t .
"""
import os
import re
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

from starlette.requests import Request

from app import config, db, main


def _request(path):
    return Request({"type": "http", "method": "GET", "path": path,
                    "headers": [], "query_string": b""})


def _unique(page, prefix):
    return set(re.findall(r'href="(/%s/[a-z0-9-]+)"' % prefix, page))


class InternalLinkingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()
        main._home_cache.clear()
        db.upsert_headline("europe", "western-europe", "France", "Paris headline", "",
                           "https://lemonde.fr/a/1", "Le Monde",
                           datetime.now(timezone.utc).isoformat())

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        main._home_cache.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _home(self):
        resp = main.index(_request("/"))
        self.assertEqual(resp.status_code, 200)
        return resp.body.decode()

    def test_homepage_links_every_country_and_region(self):
        page = self._home()
        countries = _unique(page, "country")
        regions = _unique(page, "region")
        self.assertGreaterEqual(len(countries), 140)
        self.assertGreaterEqual(len(regions), 10)
        # Every taxonomy country and region page is linked.
        self.assertEqual(countries, {"/country/" + s for s in main._SLUG_TO_COUNTRY})
        self.assertEqual(regions, {"/region/" + s for s in main._SLUG_TO_REGION})

    def test_directory_grouped_by_continent_and_outside_the_app_shell(self):
        page = self._home()
        self.assertIn('<nav class="country-directory" aria-labelledby="cdTitle">', page)
        for cont in config.CONTINENTS:
            self.assertIn(f"<h3>{cont['name']}</h3>", page)
        self.assertIn('<h4><a href="/region/caribbean">Caribbean</a></h4>', page)
        # Footer area: after the app layout, before the scripts' </body>.
        self.assertLess(page.index("</main>"), page.index('class="country-directory"'))

    def test_directory_is_identical_for_every_language(self):
        self.assertNotIn("data-", main.COUNTRY_DIRECTORY_HTML)
        self.assertIn(main.COUNTRY_DIRECTORY_HTML, self._home())

    def test_top_links_each_story_to_its_country(self):
        resp = main.top_stories()
        page = resp.body.decode()
        self.assertIn('<a href="https://lemonde.fr/a/1"', page)
        self.assertIn('<a class="country" href="/country/france">France</a>', page)
        self.assertTrue(_unique(page, "country"))


if __name__ == "__main__":
    unittest.main()
