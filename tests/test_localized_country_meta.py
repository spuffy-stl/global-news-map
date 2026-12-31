"""SMA-1092: ?lang= country variants carry localized <title>/meta/OG tags.

SMA-1071 shipped the variants with translated chrome + headlines but every
head tag stayed English ("France News — Today's Headlines on the News Map"
on /country/france?lang=fr). Titles, descriptions, OG/Twitter tags and the
JSON-LD country name now follow ?lang= via static templates (i18n
meta.country_*) and CLDR country names (app/country_names.json). The bare
URL, invalid ?lang= values and translation-off stay exactly English; the
canonical/hreflang scheme is unchanged; no provider call is made for meta.

Offline only (test_translation_cache harness: "dev" provider, network stubbed).

Run: python -m unittest discover -s tests -t .
"""
import html
import json
import re

from app import config, i18n, main
from tests.test_hreflang import BASE, _canonical, _get, _hreflangs
from tests.test_translation_cache import CacheTestBase

N_FRANCE = len(main._SLUG_TO_COUNTRY["france"].get("sources") or [])
EN_TITLE = "France News — Today's Headlines on the News Map"
EN_DESC = (f"Today's top headlines from {N_FRANCE} local news outlets in France, "
           "updated every 6 hours by the Global News Map.")


def _head(page):
    return page.split("</head>", 1)[0]


def _tags(page):
    head = _head(page)

    def one(pattern):
        found = re.findall(pattern, head)
        assert len(found) == 1, (pattern, found)
        return html.unescape(found[0])
    return {
        "title": one(r"<title>([^<]*)</title>"),
        "description": one(r'<meta name="description" content="([^"]*)">'),
        "og:title": one(r'<meta property="og:title" content="([^"]*)">'),
        "og:description": one(r'<meta property="og:description" content="([^"]*)">'),
        "twitter:title": one(r'<meta name="twitter:title" content="([^"]*)">'),
        "twitter:description": one(r'<meta name="twitter:description" content="([^"]*)">'),
    }


def _jsonld_country(page):
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S):
        data = json.loads(block)
        for node in data.get("@graph", []):
            if node.get("@type") == "WebPage":
                return node["about"]["name"], node["inLanguage"]
    raise AssertionError("no WebPage JSON-LD")


class LocalizedCountryMetaTest(CacheTestBase):
    def setUp(self):
        super().setUp()
        self.add("Grève générale à Paris", "https://lemonde.fr/g/1")

    def assert_tags(self, tags, title, description):
        self.assertEqual(tags["title"], title)
        self.assertEqual(tags["og:title"], title)
        self.assertEqual(tags["twitter:title"], title)
        self.assertEqual(tags["description"], description)
        self.assertEqual(tags["og:description"], description)
        self.assertEqual(tags["twitter:description"], description)

    def test_french_variant_is_french(self):
        _, _, page = _get("/country/france", "lang=fr")
        self.assert_tags(
            _tags(page),
            "Actualités France — les gros titres du jour sur la carte de l’info",
            f"France : les principaux titres du jour de {N_FRANCE} médias locaux, "
            "mis à jour toutes les 6 heures par Global News Map.")
        self.assertNotIn("Today's Headlines", _head(page))
        self.assertEqual(_canonical(page), [BASE + "?lang=fr"])

    def test_spot_check_languages_including_rtl_and_cjk(self):
        cases = {
            "de": ("Frankreich: Nachrichten und Schlagzeilen von heute auf der News-Karte",
                   "Frankreich: die wichtigsten Schlagzeilen"),
            "ar": ("أخبار فرنسا — عناوين اليوم على خريطة الأخبار", "فرنسا: أبرز عناوين اليوم"),
            "ja": ("フランスのニュース — ニュースマップで見る今日のヘッドライン", "フランスの今日の主要ニュース"),
            "zh": ("法国新闻 — 新闻地图上的今日头条", "法国今日要闻"),
            "ko": ("프랑스 뉴스 — 뉴스 지도로 보는 오늘의 헤드라인", "프랑스의 오늘 주요 헤드라인"),
        }
        for code, (title, desc_start) in cases.items():
            _, _, page = _get("/country/france", "lang=" + code)
            tags = _tags(page)
            self.assertEqual(tags["title"], title, code)
            self.assertEqual(tags["og:title"], title, code)
            self.assertTrue(tags["description"].startswith(desc_start), (code, tags["description"]))
            self.assertIn(str(N_FRANCE), tags["description"], code)
            self.assertEqual(tags["og:description"], tags["description"], code)
            self.assertEqual(_jsonld_country(page), (i18n.COUNTRY_NAMES[code]["France"], code))
            self.assertEqual(_canonical(page), [BASE + "?lang=" + code], code)
        _, _, page = _get("/country/france", "lang=ar")
        self.assertIn('<html lang="ar" dir="rtl">', page)

    def test_every_language_has_templates_and_names(self):
        countries = [c["name"] for _, _, c in config.iter_countries()]
        for code in i18n.LANGUAGES:
            table = i18n.STRINGS[code]
            self.assertIn("{country}", table["meta.country_title"], code)
            self.assertIn("{country}", table["meta.country_desc"], code)
            self.assertIn("{n}", table["meta.country_desc"], code)
            if code == "en":
                continue
            self.assertEqual(sorted(i18n.COUNTRY_NAMES[code]), sorted(countries), code)
        # Major languages: names clearly differ from English where they should.
        self.assertEqual(i18n.COUNTRY_NAMES["fr"]["Germany"], "Allemagne")
        self.assertEqual(i18n.COUNTRY_NAMES["es"]["United States of America"], "Estados Unidos")
        self.assertEqual(i18n.COUNTRY_NAMES["de"]["Japan"], "Japan")
        self.assertEqual(i18n.COUNTRY_NAMES["pt"]["Germany"], "Alemanha")
        self.assertEqual(i18n.COUNTRY_NAMES["it"]["United Kingdom"], "Regno Unito")

    def test_singular_outlet_form(self):
        self.assertEqual(i18n.country_meta("en", "X", "Xland", 1)[1],
                         "Today's top headlines from 1 local news outlet in Xland, "
                         "updated every 6 hours by the Global News Map.")
        self.assertIn("1 média local,", i18n.country_meta("fr", "X", "Xland", 1)[1])
        # A language without a singular form keeps its own template — never
        # the English singular.
        self.assertTrue(i18n.country_meta("ja", "X", "Xland", 1)[1].startswith("Xlandの"))

    def test_bare_url_stays_english_for_every_visitor(self):
        for cookie in (None, "gnm_lang=fr"):
            _, _, page = _get("/country/france", cookie=cookie, accept_language="fr")
            self.assert_tags(_tags(page), EN_TITLE, EN_DESC)
            self.assertEqual(_canonical(page), [BASE])
            self.assertEqual(_jsonld_country(page), ("France", "en"))

    def test_invalid_lang_falls_back_to_english(self):
        for value in ("xx", "", "fr<script>", "en"):
            _, _, page = _get("/country/france", "lang=" + value, cookie="gnm_lang=ja")
            self.assert_tags(_tags(page), EN_TITLE, EN_DESC)
            self.assertEqual(_canonical(page), [BASE], value)

    def test_translation_off_is_english(self):
        config.TRANSLATION_ENABLED = False
        _, _, page = _get("/country/france", "lang=fr")
        self.assert_tags(_tags(page), EN_TITLE, EN_DESC)
        self.assertEqual(_canonical(page), [BASE])

    def test_canonical_and_hreflang_unchanged(self):
        for query in ("", "lang=fr", "lang=ja", "lang=ar"):
            _, _, page = _get("/country/france", query)
            alts = _hreflangs(page)
            self.assertEqual(len(alts), len(i18n.LANGUAGES) + 1, query)
            self.assertEqual(alts["x-default"], BASE)
            self.assertEqual(alts["fr"], BASE + "?lang=fr")
            self.assertEqual(alts["en"], BASE)
            og_url = re.findall(r'<meta property="og:url" content="([^"]+)">', page)
            self.assertEqual(og_url, _canonical(page), query)

    def test_meta_adds_no_provider_call(self):
        # Head tags are static: the only provider traffic is the headline
        # itself (one call), whatever the language.
        _get("/country/france", "lang=fr")
        self.assertEqual(self.calls, [["Grève générale à Paris"]])

    def test_meta_templates_are_not_shipped_to_the_client(self):
        self.assertFalse(any(k.startswith("meta.") for k in i18n.strings("fr")))


if __name__ == "__main__":
    import unittest
    unittest.main()
