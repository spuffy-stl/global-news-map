"""SMA-1118: AI Assistant / Organic Search landing pages in analytics/ga_report.py.

Offline: fixture reports shaped like GA Data API runReport responses.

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


def report(*rows):
    return {"rows": [
        {"dimensionValues": [{"value": chan}, {"value": page}],
         "metricValues": [{"value": str(s)}, {"value": str(e)}]}
        for chan, page, s, e in rows]}


class ChannelLandingTest(unittest.TestCase):
    def test_body_filters_to_the_two_channels(self):
        body = ga_report.channel_landing_body()
        self.assertEqual([d["name"] for d in body["dimensions"]],
                         ["sessionDefaultChannelGroup", "landingPage"])
        self.assertEqual([m["name"] for m in body["metrics"]],
                         ["sessions", "engagedSessions"])
        f = body["dimensionFilter"]["filter"]
        self.assertEqual(f["fieldName"], "sessionDefaultChannelGroup")
        self.assertEqual(f["inListFilter"]["values"], ["AI Assistant", "Organic Search"])

    def test_lines_top_n_per_channel(self):
        rows = [("AI Assistant", f"/country/c{i}", 10 - i, i % 2) for i in range(7)]
        rows += [("Organic Search", "/", 3, 2), ("Organic Search", "", 1, 0)]
        lines = ga_report.channel_landing_lines(report(*rows))
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("Top landing pages, AI Assistant / Organic Search"))
        self.assertEqual(lines[1], "- AI Assistant (49 sessions, 3 engaged): "
                         "/country/c0 10/0, /country/c1 9/1, /country/c2 8/0, "
                         "/country/c3 7/1, /country/c4 6/0")
        self.assertEqual(lines[2], "- Organic Search (4 sessions, 2 engaged): / 3/2, (not set) 1/0")

    def test_missing_channel_and_unavailable(self):
        lines = ga_report.channel_landing_lines(report(("Organic Search", "/", 2, 1)))
        self.assertEqual(lines[1], "- AI Assistant (0 sessions, 0 engaged): none")
        lines = ga_report.channel_landing_lines(None, "GA API 400: bad")
        self.assertEqual(lines[1], "- unavailable (GA API 400: bad)")


if __name__ == "__main__":
    unittest.main()
