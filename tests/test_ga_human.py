"""SMA-1056: likely-human segment aggregation in analytics/ga_report.py.

Offline: fixture reports shaped like GA Data API runReport responses with two
named dateRanges (GA appends a dateRange dimension). Numbers mirror the
Dec 19-25 2026 property data.

Run: python -m unittest discover -s tests -t .
"""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "analytics"))
try:  # gauth needs google-auth, which is not in requirements.txt
    import gauth  # noqa: F401
except ImportError:
    sys.modules["gauth"] = types.SimpleNamespace(get_token=None)
import ga_report  # noqa: E402


def report(**ranges):
    return {"rows": [
        {"dimensionValues": [{"value": name}],
         "metricValues": [{"value": str(v)} for v in vals]}
        for name, vals in ranges.items()]}


class LikelyHumanTest(unittest.TestCase):
    def test_drops_only_non_engaged_desktop_direct(self):
        rest = ga_report.by_range(report(yesterday=[10, 10, 3], last7=[23, 24, 12]))
        dd = ga_report.by_range(report(yesterday=[37, 37, 0], last7=[153, 155, 3]))
        h = ga_report.likely_human(rest, dd)
        self.assertEqual(h["yesterday"], {"users": 10, "sessions": 10,
                                          "engaged": 3, "dropped": 37})
        self.assertEqual(h["last7"], {"users": 26, "sessions": 27,
                                      "engaged": 15, "dropped": 152})

    def test_missing_range_is_zero(self):
        rest = ga_report.by_range(report(last7=[5, 6, 4]))
        dd = ga_report.by_range({})
        h = ga_report.likely_human(rest, dd)
        self.assertEqual(h["yesterday"], {"users": 0, "sessions": 0,
                                          "engaged": 0, "dropped": 0})
        lines = ga_report.human_lines(h)
        self.assertIn("n/a engagement rate", lines[0])
        self.assertIn("67% engagement rate", lines[1])
        self.assertTrue(lines[-1].startswith("Segment rule: "))

    def test_filters_are_complementary(self):
        dd = ga_report.human_body(True)["dimensionFilter"]
        rest = ga_report.human_body(False)["dimensionFilter"]
        self.assertEqual(rest, {"notExpression": dd})
        names = [r["name"] for r in ga_report.human_body(True)["dateRanges"]]
        self.assertEqual(names, ["yesterday", "last7"])

    def test_unavailable(self):
        self.assertIn("unavailable", ga_report.human_lines(None, "GA API 500")[0])


def event_report(rows_):
    """rows_ = [(event, range name, events, users)]."""
    return {"rows": [
        {"dimensionValues": [{"value": ev}, {"value": rng}],
         "metricValues": [{"value": str(n)}, {"value": str(u)}]}
        for ev, rng, n, u in rows_]}


class SegmentEventsTest(unittest.TestCase):
    """SMA-1088: world5_view / follow_prompt_shown split by the segment."""

    def test_bodies_reuse_segment_filter(self):
        dd = ga_report.segment_events_body(True)["dimensionFilter"]["andGroup"]["expressions"]
        rest = ga_report.segment_events_body(False)["dimensionFilter"]["andGroup"]["expressions"]
        self.assertEqual(dd[0], rest[0])
        self.assertEqual(dd[0]["filter"]["inListFilter"]["values"],
                         ["world5_view", "follow_prompt_shown"])
        self.assertEqual(dd[1], ga_report._DESKTOP_DIRECT)
        self.assertEqual(rest[1], {"notExpression": ga_report._DESKTOP_DIRECT})
        self.assertEqual([r["name"] for r in ga_report.segment_events_body(True)["dateRanges"]],
                         ["yesterday", "last7"])

    def test_lines(self):
        rest = ga_report.segment_event_counts(event_report([
            ("world5_view", "yesterday", 5, 4), ("world5_view", "last7", 20, 12),
            ("follow_prompt_shown", "last7", 3, 3), ("other", "last7", 9, 9)]))
        dd = ga_report.segment_event_counts(event_report([
            ("world5_view", "yesterday", 17, 17), ("world5_view", "last7", 60, 55)]))
        lines = ga_report.segment_event_lines(rest, dd)
        self.assertTrue(lines[0].startswith("Segment split"))
        self.assertEqual(lines[1], "- world5_view: likely-human 5 / 20 events (4 / 12 users); "
                                   "excluded desktop·Direct 17 / 60 events (17 / 55 users)")
        self.assertEqual(lines[2], "- follow_prompt_shown: likely-human 0 / 3 events (0 / 3 users); "
                                   "excluded desktop·Direct 0 / 0 events (0 / 0 users)")
        self.assertTrue(lines[-1].startswith("Split rule: "))

    def test_unavailable(self):
        lines = ga_report.segment_event_lines(None, None, "GA API 400")
        self.assertIn("unavailable (GA API 400)", lines[1])

    def test_existing_event_lines_unchanged(self):
        counts = ga_report.event_counts({})
        self.assertIn("- world5_view: 0 yesterday, 0 last 7d", ga_report.event_lines(counts))


if __name__ == "__main__":
    unittest.main()
