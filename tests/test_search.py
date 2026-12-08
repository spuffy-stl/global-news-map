"""SMA-893: headline search falls back to nearest matches instead of a
dead end, for the recorded failed queries ('industry accident(s)',
'solarvest'), while exact matches stay as-is. SMA-956: only zero-result
searches are recorded as failed, and the readout drops terms unseen for 48h.

SMA-917: typo tolerance in that fallback — fused words ('factoryfire',
'factoryvfire'), a missing letter ('fctory', 'fctoryfire') and misspellings
are repaired against the fresh-headline vocabulary, with a "did you mean"
suggestion; prefix retries and plural folding keep working.

Offline: the handler is called directly against a throwaway SQLite file.

Run: python -m unittest discover -s tests -t .
"""
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from app import config, db, main


def _add(country, title, summary=""):
    db.upsert_headline("africa", "west-africa", country, title, summary,
                       "https://example.com/" + str(abs(hash(title))), "Example",
                       datetime.now(timezone.utc).isoformat())


class _SearchBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.DATA_DIR, db.DB_PATH)
        config.DATA_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "news.db")
        db.init_db()
        _add("Chad", "Three injured in a road accident near N'Djamena")
        _add("Ghana", "Cocoa industry braces for lower prices")
        _add("Ghana", "Mining industry welcomes new tax rules")
        _add("Nigeria", "Solar park expansion doubles clean energy capacity")
        _add("Senegal", "Parliament passes the budget")

    def tearDown(self):
        config.DATA_DIR, db.DB_PATH = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _search(self, q):
        return main.search(q, limit=8, lang=None)

    def _titles(self, rows):
        return [r["title"] for r in rows]

    def _failed(self):
        return {f["query"] for f in db.get_failed_searches()}


class SearchTest(_SearchBase):

    def test_exact_match_unchanged(self):
        rows = self._search("road accident")
        self.assertEqual(self._titles(rows), ["Three injured in a road accident near N'Djamena"])
        self.assertNotIn("match", rows[0])
        self.assertEqual(self._failed(), set())

    def test_plural_folds_to_singular(self):
        rows = self._search("road accidents")
        self.assertEqual(len(rows), 1)
        self.assertNotIn("match", rows[0])

    def test_industry_accident_returns_near_matches(self):
        for q in ("industry accident", "industry accidents"):
            rows = self._search(q)
            self.assertTrue(rows, q)
            self.assertTrue(all(r["match"] == "near" for r in rows))
            # The rarer word ('accident': 1 story vs 2 for 'industry') ranks first.
            self.assertIn("accident", rows[0]["title"])
            self.assertEqual(len(rows), 3)
        # SMA-956: near matches return stories, so they are not dead ends.
        self.assertEqual(self._failed(), set())

    def test_unknown_word_retried_as_prefix(self):
        for q in ("solarvest", "solarve"):
            rows = self._search(q)
            self.assertEqual(self._titles(rows),
                             ["Solar park expansion doubles clean energy capacity"], q)
            self.assertEqual(rows[0]["match"], "near")
        self.assertEqual(self._failed(), set())

    def test_nothing_close_stays_empty(self):
        self.assertEqual(self._search("ra;;l"), [])
        self.assertEqual(self._search("zzqx"), [])
        self.assertEqual(self._failed(), {"ra;;l", "zzqx"})


class TypoSearchTest(_SearchBase):
    """SMA-917: the recorded typo dead ends, with distractors that hold
    only one of the two words so ranking has to pick the right story."""

    FIRE = "Factory fire kills twelve workers in Lagos"

    def setUp(self):
        super().setUp()
        _add("Nigeria", self.FIRE)
        _add("Ghana", "Factory output rises for a third month")
        _add("Ghana", "Bush fire threatens farms near Tamale")
        _add("Togo", "Industrial accident at a chemical plant injures five")

    def test_fused_words_are_split(self):
        for q in ("factoryfire", "factoryvfire", "factoryv fire"):
            rows = self._search(q)
            self.assertEqual(rows[0]["title"], self.FIRE, q)
            self.assertEqual(rows[0]["match"], "near")
        self.assertEqual(self._search("factoryfire")[0]["suggest"], "factory fire")
        self.assertEqual(self._search("factoryvfire")[0]["suggest"], "factory fire")

    def test_missing_letter_is_corrected(self):
        rows = self._search("fctoryfire")
        self.assertEqual(rows[0]["title"], self.FIRE)
        self.assertEqual(rows[0]["suggest"], "factory fire")
        rows = self._search("fctory")
        self.assertEqual(set(self._titles(rows)),
                         {self.FIRE, "Factory output rises for a third month"})
        self.assertEqual(rows[0]["suggest"], "factory")

    def test_misspelling_in_multiword_query(self):
        rows = self._search("factroy fire")
        self.assertEqual(rows[0]["title"], self.FIRE)
        self.assertEqual(rows[0]["suggest"], "factory fire")

    def test_fragment_of_longer_word(self):
        rows = self._search("fcto")
        self.assertIn(self.FIRE, self._titles(rows))

    def test_solar_prefix_unchanged(self):
        for q in ("solarvest", "solarve"):
            rows = self._search(q)
            self.assertEqual(self._titles(rows),
                             ["Solar park expansion doubles clean energy capacity"], q)
            # A prefix retry is not a typo fix: no "did you mean".
            self.assertNotIn("suggest", rows[0])

    def test_industry_accident_finds_industrial_accident(self):
        rows = self._search("industrial accident")
        self.assertEqual(self._titles(rows),
                         ["Industrial accident at a chemical plant injures five"])
        self.assertNotIn("match", rows[0])
        for q in ("industry accident", "industry accidents"):
            rows = self._search(q)
            self.assertEqual(rows[0]["title"],
                             "Industrial accident at a chemical plant injures five", q)
            self.assertEqual(rows[0]["match"], "near")

    def test_typo_fixes_are_not_dead_ends(self):
        for q in ("fctoryfire", "fctory", "factoryvfire"):
            self.assertTrue(self._search(q), q)
        self.assertEqual(self._failed(), set())

    def test_vocabulary_follows_new_headlines(self):
        self.assertEqual(self._search("earthqake"), [])
        _add("Chad", "Earthquake shakes the north")
        rows = self._search("earthqake")
        self.assertEqual(self._titles(rows), ["Earthquake shakes the north"])
        self.assertEqual(rows[0]["suggest"], "earthquake")


class FailedSearchExpiryTest(_SearchBase):
    """SMA-956: /api/status failed_searches lists only current dead ends —
    stale rows (fixed typos from before SMA-917) drop out after 48h, and a
    genuinely failing query still shows."""

    def _seed(self, query, count, last_seen):
        conn = db._connect()
        try:
            conn.execute(
                "INSERT INTO failed_searches (query, count, first_seen, last_seen)"
                " VALUES (?, ?, ?, ?)", (query, count, last_seen, last_seen))
            conn.commit()
        finally:
            conn.close()

    def _status_failed(self):
        return {f["query"] for f in main.get_status()["failed_searches"]}

    def test_stale_entries_drop_out_and_real_failures_show(self):
        old = (datetime.now(timezone.utc) - timedelta(days=2, hours=1)).isoformat()
        for q, n in (("fctory", 7), ("solarve", 7), ("factoryvfire", 5)):
            self._seed(q, n, old)
        self.assertEqual(self._search("qwxzvvk"), [])
        self.assertEqual(self._status_failed(), {"qwxzvvk"})

    def test_recurrence_revives_entry_with_lifetime_count(self):
        old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
        self._seed("zzqx", 4, old)
        self.assertEqual(self._failed(), set())
        self._search("zzqx")
        [row] = db.get_failed_searches()
        self.assertEqual((row["query"], row["count"]), ("zzqx", 5))

    def test_window_edge(self):
        now = datetime.now(timezone.utc)
        self._seed("recent", 1, (now - timedelta(hours=47)).isoformat())
        self._seed("stale", 1, (now - timedelta(hours=49)).isoformat())
        self.assertEqual({f["query"] for f in db.get_failed_searches(now=now)},
                         {"recent"})


if __name__ == "__main__":
    unittest.main()
