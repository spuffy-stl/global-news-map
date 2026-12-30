"""SMA-1071: ?lang= country-page variants, self-canonical + hreflang, sitemap.

The bare /country/<slug> URL is the English canonical and x-default; every
other supported language is /country/<slug>?lang=<code>. An unsupported
?lang= is ignored (negotiated language, canonical = the bare URL).

Offline only (test_translation_cache harness: "dev" provider, network stubbed).

Run: python -m unittest discover -s tests -t .
"""
import asyncio
import re
import xml.etree.ElementTree as ET

from app import config, i18n, main
from tests.test_head_requests import HUMAN_UA
from tests.test_translation_cache import CacheTestBase

BASE = "https://globalnewsmap.net/country/france"
AHREFS = "Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)"
NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


def _get(path, query="", ua=HUMAN_UA, cookie=None, accept_language=None):
    headers = [(b"host", b"testserver"), (b"user-agent", ua.encode())]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    if accept_language:
        headers.append((b"accept-language", accept_language.encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": query.encode(), "headers": headers,
        "client": ("127.0.0.1", 1234), "server": ("testserver", 80),
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(main.app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    hdrs = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], hdrs, body.decode("utf-8")


def _canonical(page):
    return re.findall(r'<link rel="canonical" href="([^"]+)">', page)


def _hreflangs(page):
    return dict(re.findall(r'<link rel="alternate" hreflang="([^"]+)" href="([^"]+)">', page))


class HreflangTest(CacheTestBase):
    def setUp(self):
        super().setUp()
        self.add("Grève générale à Paris", "https://lemonde.fr/g/1")

    def expected_alternates(self):
        alts = {code: BASE if code == "en" else BASE + "?lang=" + code
                for code in i18n.LANGUAGES}
        alts["x-default"] = BASE
        return alts

    def test_valid_lang_renders_that_language_and_is_self_canonical(self):
        status, headers, page = _get("/country/france", "lang=de")
        self.assertEqual(status, 200)
        self.assertIn('<html lang="de">', page)
        self.assertIn("[de] Grève générale à Paris", page)  # headline localized
        self.assertEqual(_canonical(page), [BASE + "?lang=de"])
        self.assertIn('<meta property="og:url" content="%s?lang=de">' % BASE, page)
        self.assertIn('"inLanguage": "de"', page)
        self.assertEqual(headers["content-language"], "de")
        self.assertEqual(headers["cache-control"], "private, no-cache")
        # Switcher reflects the URL's language.
        self.assertIn('<option value="de" lang="de" selected>', page)

    def test_hreflang_set_complete_on_bare_and_lang_forms(self):
        for query in ("", "lang=fr", "lang=ja"):
            _, _, page = _get("/country/france", query)
            self.assertEqual(_hreflangs(page), self.expected_alternates(), query)
            self.assertEqual(len(_hreflangs(page)), len(i18n.LANGUAGES) + 1)

    def test_lang_overrides_cookie_and_accept_language(self):
        _, _, page = _get("/country/france", "lang=es", cookie="gnm_lang=ja",
                          accept_language="ko")
        self.assertIn('<html lang="es">', page)
        self.assertEqual(_canonical(page), [BASE + "?lang=es"])

    def test_lang_is_normalised(self):
        _, headers, page = _get("/country/france", "lang=PT-br")
        self.assertIn('<html lang="pt">', page)
        self.assertEqual(_canonical(page), [BASE + "?lang=pt"])

    def test_lang_en_canonicalises_to_bare_url(self):
        _, _, page = _get("/country/france", "lang=en", cookie="gnm_lang=fr")
        self.assertIn('<html lang="en">', page)
        self.assertEqual(_canonical(page), [BASE])

    def test_invalid_lang_is_not_an_indexable_duplicate(self):
        for value in ("xx", "", "fr<script>", "../../etc"):
            _, _, page = _get("/country/france", "lang=" + value, cookie="gnm_lang=ja")
            # Falls back to the negotiated language, canonical = bare URL.
            self.assertIn('<html lang="ja">', page, value)
            self.assertEqual(_canonical(page), [BASE], value)
            self.assertNotIn("fr<script>", page, value)  # never reflected

    def test_bare_page_unchanged_for_cookie_users(self):
        _, headers, page = _get("/country/france", cookie="gnm_lang=fr")
        self.assertIn('<html lang="fr">', page)
        self.assertEqual(_canonical(page), [BASE])
        self.assertIn('<option value="fr" lang="fr" selected>', page)
        self.assertEqual(headers["cache-control"], "private, no-cache")
        self.assertIn("Cookie", headers["vary"])

    def test_bot_on_lang_url_gets_no_provider_call(self):
        """?lang= reuses localize()'s gating: a non-indexer bot never spends."""
        _, _, page = _get("/country/france", "lang=it", ua=AHREFS)
        self.assertEqual(self.calls, [])
        self.assertNotIn("[it] Grève", page)
        self.assertEqual(_canonical(page), [BASE + "?lang=it"])

    def test_noindex_page_has_no_hreflang(self):
        _, _, page = _get("/country/japan", "lang=fr")
        self.assertIn('<meta name="robots" content="noindex">', page)
        self.assertEqual(_hreflangs(page), {})

    def test_translation_off_lang_is_inert(self):
        config.TRANSLATION_ENABLED = False
        _, headers, page = _get("/country/france", "lang=fr")
        self.assertIn('<html lang="en">', page)
        self.assertEqual(_canonical(page), [BASE])
        self.assertEqual(_hreflangs(page), {})
        self.assertNotIn("?lang=", main.sitemap().body.decode())

    def test_sitemap_lists_lang_variants_of_live_countries(self):
        root = ET.fromstring(main.sitemap().body.decode("utf-8"))
        locs = {u.find(NS + "loc").text: u.find(NS + "lastmod").text
                for u in root.findall(NS + "url")}
        self.assertIn(BASE, locs)
        for code in i18n.LANGUAGES:
            if code == "en":
                self.assertNotIn(BASE + "?lang=en", locs)
            else:
                self.assertEqual(locs[BASE + "?lang=" + code], locs[BASE], code)
        # Only live countries: Japan has no headlines.
        self.assertFalse(any("/country/japan" in loc for loc in locs))
        # Unique locs.
        self.assertEqual(len(locs), len(root.findall(NS + "url")))


if __name__ == "__main__":
    import unittest
    unittest.main()
