"""SMA-987: Korean (ko) reader language + the 1M monthly translation budget.

Offline only (seed tests reuse the test_translation_cache harness).

Run: python -m unittest discover -s tests
"""
import importlib
import os
import re
import unittest
from unittest import mock

from app import config, i18n
from tests.test_outlet_lang_seed import SeedTestBase, _row


class KoreanLanguageTest(unittest.TestCase):
    def test_ko_is_supported(self):
        self.assertEqual(i18n.LANGUAGES.get("ko"), "한국어")
        self.assertNotIn("ko", i18n.RTL)

    def test_ko_strings_have_full_key_parity_with_en(self):
        self.assertEqual(set(i18n.STRINGS["ko"]), set(i18n.STRINGS["en"]))
        for key, en in i18n.STRINGS["en"].items():
            ko = i18n.STRINGS["ko"][key]
            self.assertTrue(ko.strip(), key)
            self.assertEqual(sorted(re.findall(r"\{\w+\}", ko)),
                             sorted(re.findall(r"\{\w+\}", en)), key)

    def test_ko_t_substitutes_placeholders(self):
        self.assertEqual(i18n.t("ko", "m_ago", n=5), "5분 전")
        self.assertEqual(i18n.t("ko", "read_full_at", source="연합뉴스"),
                         "연합뉴스에서 기사 전문 보기")

    def test_normalize(self):
        for code in ("ko", "ko-KR", "KO_kr", "ko-Kore-KR"):
            self.assertEqual(i18n.normalize(code), "ko", code)


@mock.patch.object(config, "TRANSLATION_ENABLED", True)
class KoreanDetectionTest(unittest.TestCase):
    def test_accept_language(self):
        self.assertEqual(i18n.detect_lang(
            {"accept-language": "ko-KR,ko;q=0.9,en-US;q=0.8"}, {}), "ko")

    def test_accept_language_q_values(self):
        self.assertEqual(i18n.detect_lang(
            {"accept-language": "en;q=0.5,ko-KR;q=0.9"}, {}), "ko")

    def test_cf_ipcountry(self):
        self.assertEqual(i18n.detect_lang({"cf-ipcountry": "KR"}, {}), "ko")
        self.assertEqual(i18n.detect_lang({"cf-ipcountry": "kp"}, {}), "ko")

    def test_accept_language_beats_country(self):
        self.assertEqual(i18n.detect_lang(
            {"accept-language": "en-US", "cf-ipcountry": "KR"}, {}), "en")

    def test_cookie(self):
        self.assertEqual(i18n.detect_lang(
            {"accept-language": "en"}, {i18n.COOKIE_NAME: "ko"}), "ko")

    def test_off_means_english(self):
        with mock.patch.object(config, "TRANSLATION_ENABLED", False):
            self.assertEqual(i18n.detect_lang({"cf-ipcountry": "KR"}, {}), "en")


class YonhapSeedYamlTest(unittest.TestCase):
    def test_yonhap_declared_korean(self):
        self.assertEqual(config.SOURCE_LANGS.get("Yonhap"), "ko")
        # The English-language Korean dailies stay en.
        self.assertEqual(config.SOURCE_LANGS.get("Korea Herald"), "en")
        self.assertEqual(config.SOURCE_LANGS.get("Korea Times"), "en")


class YonhapSeedTest(SeedTestBase):
    def test_seed_source_languages_seeds_yonhap_as_ko(self):
        self.seed(dict(config.SOURCE_LANGS))
        self.assertEqual(_row("Yonhap"), ("ko", i18n.SOURCE_CONFIDENCE, 1))


class BudgetDefaultTest(unittest.TestCase):
    def test_default_is_one_million_when_env_unset(self):
        env = {k: v for k, v in os.environ.items()
               if k != "TRANSLATION_MONTHLY_CHAR_BUDGET"}
        saved = config.TRANSLATION_MONTHLY_CHAR_BUDGET
        try:
            with mock.patch.dict(os.environ, env, clear=True):
                importlib.reload(config)
                self.assertEqual(config.TRANSLATION_MONTHLY_CHAR_BUDGET, 1_000_000)
            with mock.patch.dict(os.environ, {"TRANSLATION_MONTHLY_CHAR_BUDGET": "123"}):
                importlib.reload(config)
                self.assertEqual(config.TRANSLATION_MONTHLY_CHAR_BUDGET, 123)
        finally:
            importlib.reload(config)
            config.TRANSLATION_MONTHLY_CHAR_BUDGET = saved


if __name__ == "__main__":
    unittest.main()
