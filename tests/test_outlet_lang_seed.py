"""SMA-950: outlet languages seeded from sources.yaml.

Offline only (same harness as test_translation_cache: "dev" provider,
real providers and the HTTP session stubbed to fail).

Run: python -m unittest discover -s tests
"""
import os
import sqlite3
import unittest

from app import config, db, i18n
from tests.test_translation_cache import CacheTestBase


def _row(source):
    conn = sqlite3.connect(db.DB_PATH)
    try:
        return conn.execute(
            "SELECT lang, agree, seeded FROM source_languages WHERE source = ?",
            (source,)).fetchone()
    finally:
        conn.close()


class SeedTestBase(CacheTestBase):
    def setUp(self):
        super().setUp()
        self._saved_langs = config.SOURCE_LANGS
        for i in range(3):
            self.add("Grève générale numéro %d à Paris" % i, "https://lemonde.fr/g/%d" % i)

    def tearDown(self):
        config.SOURCE_LANGS = self._saved_langs
        super().tearDown()

    def seed(self, langs):
        config.SOURCE_LANGS = langs
        return i18n.seed_source_languages()

    def translated(self, out):
        return sum("title_translated" in it for it in out.values())

    def detect_as(self, src_lang):
        """Provider stub: 'translates' and reports src_lang as detected."""
        def stub(texts, lang):
            self.calls.append(list(texts))
            return [("[%s] %s" % (lang, s), src_lang) for s in texts]
        i18n.PROVIDERS["dev"] = stub


class SeededOutletTest(SeedTestBase):
    def test_same_language_reader_makes_zero_provider_calls(self):
        self.seed({"Le Monde": "fr"})
        # No 'translating ...' spend line (nor any other i18n log).
        with self.assertNoLogs("global-news-map.i18n", level="INFO"):
            out = self.view(lang="fr")
        self.assertEqual(self.translated(out), 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.usage()["chars"], 0)

    def test_other_language_reader_still_translates(self):
        self.seed({"Le Monde": "fr"})
        out = self.view(lang="en")
        self.assertEqual(self.translated(out), 3)
        self.assertEqual(len(self.calls), 1)
        self.assertGreater(self.usage()["chars"], 0)

    def test_unseeded_outlet_pays_until_learned(self):
        # Control: without a seed the first fr reader goes to the provider.
        self.detect_as("fr")
        self.view(lang="fr")
        self.assertEqual(len(self.calls), 1)

    def test_unsupported_lang_is_ignored(self):
        n = self.seed({"Le Monde": "fr", "NOS": "nl"})
        self.assertEqual(n, 1)
        self.assertIsNone(_row("NOS"))


class SeedIdempotenceTest(SeedTestBase):
    def test_reseeding_does_not_inflate_agree(self):
        self.seed({"Le Monde": "fr"})
        self.seed({"Le Monde": "fr"})
        self.assertEqual(_row("Le Monde"), ("fr", i18n.SOURCE_CONFIDENCE, 1))
        # Agreeing runtime detections still count, and survive a reseed.
        db.record_source_languages([("Le Monde", "fr")])
        self.seed({"Le Monde": "fr"})
        self.assertEqual(_row("Le Monde"), ("fr", i18n.SOURCE_CONFIDENCE + 1, 1))

    def test_learned_row_in_another_language_is_not_clobbered(self):
        db.record_source_languages([("Le Monde", "en")] * 5)
        self.seed({"Le Monde": "fr"})
        self.assertEqual(_row("Le Monde"), ("en", 5, 0))

    def test_learned_row_in_same_language_is_raised(self):
        db.record_source_languages([("Le Monde", "fr")])
        self.seed({"Le Monde": "fr"})
        self.assertEqual(_row("Le Monde"), ("fr", i18n.SOURCE_CONFIDENCE, 1))
        db.record_source_languages([("Le Monde", "fr")] * 5)
        self.seed({"Le Monde": "fr"})
        self.assertEqual(_row("Le Monde"), ("fr", i18n.SOURCE_CONFIDENCE + 5, 1))

    def test_removed_seed_is_dropped(self):
        self.seed({"Le Monde": "fr"})
        db.record_source_languages([("Ynet", "en")])  # learned, never seeded
        self.seed({})
        self.assertIsNone(_row("Le Monde"))
        self.assertEqual(_row("Ynet"), ("en", 1, 0))

    def test_changed_seed_replaces_old_seed(self):
        self.seed({"Le Monde": "en"})
        self.seed({"Le Monde": "fr"})
        self.assertEqual(_row("Le Monde"), ("fr", i18n.SOURCE_CONFIDENCE, 1))


class WrongSeedTest(SeedTestBase):
    def test_disagreeing_detection_corrects_a_wrong_seed(self):
        self.seed({"Le Monde": "en"})  # wrong: Le Monde writes in French
        # While the seed stands, an en reader skips the provider ...
        self.view(lang="en")
        self.assertEqual(self.calls, [])
        # ... but a de reader's translation detects fr and resets it.
        self.detect_as("fr")
        self.view(lang="de")
        self.assertEqual(len(self.calls), 1)
        # Reset on the first fr detection (seeded flag cleared); the batch's
        # other two headlines then agree.
        self.assertEqual(_row("Le Monde"), ("fr", 3, 0))
        # en readers are translated again.
        self.calls.clear()
        out = self.view(lang="en")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.translated(out), 3)
        # A restart (reseed with the same wrong value) leaves the fix alone.
        learned = _row("Le Monde")
        self.assertEqual((learned[0], learned[2]), ("fr", 0))
        self.seed({"Le Monde": "en"})
        self.assertEqual(_row("Le Monde"), learned)

    def test_corrected_outlet_relearns_at_runtime(self):
        self.seed({"Le Monde": "en"})
        db.record_source_languages([("Le Monde", "fr")] * i18n.SOURCE_CONFIDENCE)
        self.calls.clear()
        self.view(lang="fr")
        self.assertEqual(self.calls, [])


class MigrationTest(SeedTestBase):
    def test_pre_sma950_table_gains_seeded_column(self):
        path = db.DB_PATH
        os.remove(path)
        conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE source_languages (source TEXT PRIMARY KEY,"
            " lang TEXT NOT NULL, agree INTEGER NOT NULL DEFAULT 1);"
            "INSERT INTO source_languages VALUES ('Ynet', 'en', 7);")
        conn.close()
        db.init_db()
        self.assertEqual(_row("Ynet"), ("en", 7, 0))
        self.seed({"Le Monde": "fr"})
        self.assertEqual(_row("Le Monde"), ("fr", i18n.SOURCE_CONFIDENCE, 1))


class SourcesYamlTest(unittest.TestCase):
    def test_declared_langs_are_reader_languages(self):
        bad = []
        for _, _, country in config.iter_countries():
            for src in country.get("sources") or []:
                if "lang" in src and src["lang"] not in i18n.LANGUAGES:
                    bad.append((src["name"], src["lang"]))
        self.assertEqual(bad, [])

    def test_seed_map(self):
        self.assertEqual(config.SOURCE_LANGS.get("Le Monde"), "fr")
        # Shared names are seeded only when every source agrees.
        self.assertEqual(config.SOURCE_LANGS.get("ABC News"), "en")
        self.assertNotIn("NOS", config.SOURCE_LANGS)


if __name__ == "__main__":
    unittest.main()
