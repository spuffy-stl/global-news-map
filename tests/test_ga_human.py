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


if __name__ == "__main__":
    unittest.main()
