"""SMA-1109: ?lang= country pages localize the <h1> and the answer intro;
SMA-1110: sitemap.xml lists each country URL's hreflang set as xhtml:link.

Live /country/gabon?lang=fr had French head tags (SMA-1092) but an English
body: the only <h1> was the "Global News Map" logo and the answer block read
"What's happening in Gabon today? As of …". Country pages now carry a
page-specific <h1> ("Actualités Gabon : les gros titres du jour") and the
answer heading + lead in the URL's language; the logo is demoted to a <p>
on country pages only. The sitemap's alternates mirror the page's <link
hreflang> tags exactly.

Offline only (test_translation_cache harness: "dev" provider, network stubbed).

Run: python -m unittest discover -s tests -t .
"""
import html
import json
import re
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from app import config, i18n, main
from tests.test_hreflang import BASE, NS, _get, _hreflangs
from tests.test_translation_cache import CacheTestBase

XHTML = "{http://www.w3.org/1999/xhtml}"


def _h1s(page):
    return re.findall(r"<h1[^>]*>(.*?)</h1>", page)


def _answer(page):
    heading = re.search(r'<h2 class="answer-heading" id="answer-heading">(.*?)</h2>', page)
    lead = re.search(r'<p class="answer-lead">(.*?)</p>', page)
    return html.unescape(heading.group(1)), html.unescape(lead.group(1))


class LocalizedCountryAnswerTest(CacheTestBase):
    def setUp(self):
        super().setUp()
        self.add("Grève générale à Paris", "https://lemonde.fr/g/1")
        self.n_sources = len(main._SLUG_TO_COUNTRY["france"].get("sources") or [])

    def test_french_h1_and_intro(self):
        _, _, page = _get("/country/france", "lang=fr")
        self.assertEqual(_h1s(page), ["Actualités France : les gros titres du jour"])
        self.assertIn('<p class="brand-name">Global News Map</p>', page)
        heading, lead = _answer(page)
        self.assertEqual(heading, "France : que se passe-t-il aujourd’hui ?")
        today = i18n.format_date("fr", datetime.now(timezone.utc))
        self.assertTrue(lead.startswith(
            f"France (Europe) : au {today}, Global News Map recense 1 article récent "
            f"provenant de 1 des {self.n_sources} médias locaux suivis."), lead)
        self.assertIn("Le titre le plus récent : « Grève générale à Paris » (Le Monde).",
                      lead)
        block = " ".join(_h1s(page) + [heading, lead])
        for english in ("What’s happening", "As of", "the Global News Map has",
                        "latest headline", "News —"):
            self.assertNotIn(english, block, english)

    def test_japanese_and_arabic_are_localized(self):
        today = datetime.now(timezone.utc)
        _, _, page = _get("/country/france", "lang=ja")
        self.assertEqual(_h1s(page), ["フランスのニュース：今日のヘッドライン"])
        heading, lead = _answer(page)
        self.assertEqual(heading, "フランスでは今日何が起きているのか？")
        self.assertTrue(lead.startswith(
            f"{today.year}年{today.month}月{today.day}日現在、Global News Map には"
            "フランス（ヨーロッパ）の最新ニュース1件が"), lead)
        self.assertIn("最新の見出しはLe Mondeの「", lead)
        self.assertNotIn("What’s happening", page)

        _, _, page = _get("/country/france", "lang=ar")
        self.assertEqual(_h1s(page), ["أخبار فرنسا: عناوين اليوم"])
        heading, lead = _answer(page)
        self.assertEqual(heading, "ماذا يحدث في فرنسا اليوم؟")
        self.assertIn("يعرض Global News Map أخبار حديثة (1)", lead)
        self.assertNotIn("As of", lead)

    def test_every_language_renders_a_complete_localized_block(self):
        for code in i18n.LANGUAGES:
            _, _, page = _get("/country/france", "" if code == "en" else "lang=" + code)
            h1s = _h1s(page)
            self.assertEqual(len(h1s), 1, code)
            heading, lead = _answer(page)
            for text in (h1s[0], heading, lead):
                self.assertNotRegex(text, r"\{\w+\}", code)
            if code != "en":
                self.assertNotIn("What’s happening", heading, code)
                self.assertNotIn("As of", lead, code)
                self.assertIn(i18n.country_name(code, "France", "France"), h1s[0], code)
            # JSON-LD WebPage shares the visible text.
            ld = json.loads(re.search(
                r'<script type="application/ld\+json">\n(.*?)\n</script>', page, re.S).group(1))
            webpage = ld["@graph"][0]
            self.assertEqual((webpage["name"], webpage["description"]), (heading, lead), code)
            self.assertEqual(webpage["inLanguage"], code)

    def test_english_page_keeps_sma1048_text_and_gains_a_country_h1(self):
        _, _, page = _get("/country/france")
        self.assertEqual(_h1s(page), [html.escape("France News — Today's Headlines")])
        self.assertNotIn("<h1>Global News Map</h1>", page)
        heading, lead = _answer(page)
        self.assertEqual(heading, "What’s happening in France today?")
        today = datetime.now(timezone.utc).strftime("%B %-d, %Y")
        self.assertTrue(lead.startswith(
            f"As of {today}, the Global News Map has 1 fresh story for France (Western Europe) "
            f"from 1 of its {self.n_sources} tracked local news outlets."), lead)
        self.assertIn("The latest headline is “", lead)

    def test_bare_url_stays_english_for_french_visitors(self):
        _, _, page = _get("/country/france", cookie="gnm_lang=fr", accept_language="fr")
        self.assertEqual(_h1s(page), [html.escape("France News — Today's Headlines")])
        self.assertEqual(_answer(page)[0], "What’s happening in France today?")

    def test_homepage_keeps_logo_h1(self):
        _, _, page = _get("/")
        self.assertEqual(_h1s(page), ["Global News Map"])
        self.assertNotIn("page-heading", page)

    def test_answer_templates_are_not_shipped_to_the_client(self):
        self.assertFalse(any(k.startswith("answer.") for k in i18n.strings("fr")))


class CountryAnswerUnitTest(unittest.TestCase):
    ITEMS = [{"title": "Headline {source} one", "source": "Outlet A"},
             {"title": "Headline two", "source": "Outlet B"}]

    def test_every_language_fills_every_branch(self):
        cases = [
            ([], 3),                                          # empty
            (self.ITEMS[:1], 1),                              # one story, one outlet
            (self.ITEMS, 3),                                  # 2 of 3 outlets
            (self.ITEMS, 2),                                  # all outlets
            ([{"title": "No outlet"}], 2),                    # unknown outlet
        ]
        for code in i18n.LANGUAGES:
            for items, n_sources in cases:
                heading, lead = main._country_answer("Xland", "Yregion", n_sources, items,
                                                     lang=code)
                for text in (heading, lead):
                    self.assertNotRegex(text.replace("{source}", ""), r"\{\w+\}",
                                        (code, items, n_sources))
                self.assertIn("Xland", heading, code)
                self.assertIn("Xland", lead, code)

    def test_english_matches_sma1048_exactly(self):
        today = datetime.now(timezone.utc).strftime("%B %-d, %Y")
        self.assertEqual(main._country_answer("Xland", "Yregion", 2, [])[1],
                         f"As of {today}, there are no fresh headlines for Xland (Yregion) on "
                         "the Global News Map — its 2 tracked local news outlets have not "
                         "published recently. The page updates every 6 hours.")
        self.assertEqual(main._country_answer("Xland", "Yregion", 2, self.ITEMS)[1],
                         f"As of {today}, the Global News Map has 2 fresh stories for Xland "
                         "(Yregion) from its 2 tracked local news outlets. The latest headline "
                         "is “Headline {source} one” from Outlet A.")

    def test_headline_placeholders_are_not_substituted(self):
        _, lead = main._country_answer("Xland", "Yregion", 2, self.ITEMS, lang="fr")
        self.assertIn("« Headline {source} one » (Outlet A).", lead)

    def test_plural_forms(self):
        self.assertIn("1 article récent provenant de 1 média local suivi",
                      main._country_answer("X", "Y", 1, self.ITEMS[:1], lang="fr")[1])
        self.assertIn("2 articles récents provenant de 2 médias locaux suivis",
                      main._country_answer("X", "Y", 2, self.ITEMS, lang="fr")[1])
        self.assertTrue(main._country_answer("X", "Y", 1, self.ITEMS[:1], lang="hi")[1]
                        .split("।")[0].endswith("है"))

    def test_format_date(self):
        d = datetime(2027, 1, 1)
        self.assertEqual(i18n.format_date("en", d), "January 1, 2027")
        self.assertEqual(i18n.format_date("fr", d), "1er janvier 2027")
        self.assertEqual(i18n.format_date("es", datetime(2027, 3, 5)), "5 de marzo de 2027")
        self.assertEqual(i18n.format_date("de", d), "1. Januar 2027")
        self.assertEqual(i18n.format_date("ru", d), "1 января 2027 г.")
        self.assertEqual(i18n.format_date("ja", d), "2027年1月1日")
        self.assertEqual(i18n.format_date("ko", d), "2027년 1월 1일")
        self.assertEqual(i18n.format_date("tr", d), "1 Ocak 2027")


class SitemapHreflangTest(CacheTestBase):
    def setUp(self):
        super().setUp()
        self.add("Grève générale à Paris", "https://lemonde.fr/g/1")

    def _urls(self):
        body = main.sitemap().body.decode("utf-8")
        return body, ET.fromstring(body).findall(NS + "url")

    def test_every_country_url_lists_the_page_hreflang_set(self):
        body, urls = self._urls()
        self.assertIn('xmlns:xhtml="http://www.w3.org/1999/xhtml"', body)
        _, _, page = _get("/country/france", "lang=fr")
        expected = _hreflangs(page)
        self.assertEqual(len(expected), len(i18n.LANGUAGES) + 1)
        self.assertEqual(expected["x-default"], BASE)
        france = [u for u in urls if u.find(NS + "loc").text.startswith(BASE)]
        self.assertEqual(len(france), len(i18n.LANGUAGES))
        for u in france:
            alts = {a.get("hreflang"): a.get("href") for a in u.findall(XHTML + "link")}
            self.assertEqual(alts, expected, u.find(NS + "loc").text)
            self.assertTrue(all(a.get("rel") == "alternate" for a in u.findall(XHTML + "link")))
        # Pages without ?lang= variants carry no alternates.
        for u in urls:
            loc = u.find(NS + "loc").text
            if "/country/" not in loc:
                self.assertEqual(u.findall(XHTML + "link"), [], loc)

    def test_loc_count_unchanged(self):
        _, urls = self._urls()
        counts = main.db.get_country_counts()
        n_countries = sum(1 for _, _, c in config.iter_countries() if counts.get(c["name"], 0) > 0)
        n_regions = len({r["slug"] for _, r, c in config.iter_countries()
                         if counts.get(c["name"], 0) > 0})
        self.assertEqual(len(urls), 3 + n_countries + n_regions
                         + n_countries * (len(i18n.LANGUAGES) - 1))
        locs = [u.find(NS + "loc").text for u in urls]
        self.assertEqual(len(locs), len(set(locs)))

    def test_hrefs_are_xml_escaped(self):
        body, _ = self._urls()
        for href in re.findall(r'<xhtml:link [^>]*href="([^"]*)"', body):
            self.assertNotRegex(href, r"&(?!amp;|quot;|lt;|gt;)")

    def test_translation_off_has_no_alternates(self):
        config.TRANSLATION_ENABLED = False
        body, _ = self._urls()
        self.assertNotIn("xhtml", body)
        self.assertNotIn("?lang=", body)


if __name__ == "__main__":
    unittest.main()
