"""SMA-1065: every event the site fires must be read by analytics/ga_report.py.

The Dec 25 retention funnel (follow prompt, summary expander, story share,
trending/world-list CTAs) shipped with trackEvent calls in app/static/app.js
but no entry in ga_report.EVENTS, so the daily loop could not see it. These
tests pin that every fired name is either in EVENTS or in EXCLUDED below with
a reason, so a new event can't ship unread again.

Offline: parses the JS source; fixture reports for the yesterday/7d counts.

Run: python -m unittest discover -s tests -t .
"""
import os
import re
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "analytics"))
try:  # gauth needs google-auth, which is not in requirements.txt
    import gauth  # noqa: F401
except ImportError:
    sys.modules["gauth"] = types.SimpleNamespace(get_token=None)
import ga_report  # noqa: E402

# Fired event names deliberately NOT in ga_report.EVENTS: {name: reason}.
EXCLUDED = {}

_STRING = re.compile(r'"([A-Za-z0-9_]+)"')
# "name"  or  cond ? "a" : "b"
_LITERAL_ARG = re.compile(r'\s*(?:[\w.!]+\s*\?\s*"\w+"\s*:\s*)?"\w+"\s*')


def fired_events(src, fn):
    """Event names passed to `fn(` in JS source. The first argument may be a
    string literal or a ternary of literals; anything else (a variable) is an
    error, because the test could not tell which names it fires."""
    names = set()
    for m in re.finditer(r"(?<![\w.])" + fn + r"\(", src):
        if re.search(r"function\s+$", src[:m.start()]):
            continue  # the definition itself
        arg = re.match(r"[^,)]*", src[m.end():]).group(0)
        if not _LITERAL_ARG.fullmatch(arg):
            raise AssertionError(f"{fn}() with non-literal event name: {arg!r}")
        names.update(_STRING.findall(arg))
    return names


def unread(names):
    return sorted(n for n in names
                  if n not in ga_report.EVENTS and n not in EXCLUDED)


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


class EventCoverageTest(unittest.TestCase):
    def test_every_app_js_event_is_reported(self):
        names = fired_events(_read("app", "static", "app.js"), "trackEvent")
        self.assertIn("share_story", names)  # sanity: the parser found calls
        self.assertEqual(unread(names), [],
                         "add to ga_report.EVENTS or EXCLUDED (with a reason)")

    def test_every_world_in_5_event_is_reported(self):
        # The /world-in-5 page fires GA through an inline ga() helper.
        names = fired_events(_read("app", "main.py"), "ga")
        self.assertIn("world5_view", names)
        self.assertEqual(unread(names), [],
                         "add to ga_report.EVENTS or EXCLUDED (with a reason)")

    def test_new_unlisted_event_fails(self):
        src = ('trackEvent("click_story", {});\n'
               'trackEvent(on ? "follow_country" : "brand_new_event", p);')
        self.assertEqual(unread(fired_events(src, "trackEvent")),
                         ["brand_new_event"])

    def test_non_literal_name_is_an_error(self):
        with self.assertRaises(AssertionError):
            fired_events("trackEvent(someName, {});", "trackEvent")

    def test_exclusions_have_reasons_and_are_not_double_listed(self):
        for name, reason in EXCLUDED.items():
            self.assertTrue(reason.strip(), name)
            self.assertNotIn(name, ga_report.EVENTS)

    def test_no_duplicate_events(self):
        self.assertEqual(len(ga_report.EVENTS), len(set(ga_report.EVENTS)))


def report(*rows):
    return {"rows": [
        {"dimensionValues": [{"value": ev}, {"value": rng}],
         "metricValues": [{"value": str(n)}]}
        for ev, rng, n in rows]}


class EventCountsTest(unittest.TestCase):
    def test_body_asks_for_yesterday_and_7d(self):
        body = ga_report.events_body()
        self.assertEqual([r["name"] for r in body["dateRanges"]],
                         ["yesterday", "last7"])
        self.assertEqual(body["dimensionFilter"]["filter"]["inListFilter"]
                         ["values"], ga_report.EVENTS)

    def test_counts_split_by_range_missing_is_zero(self):
        c = ga_report.event_counts(report(
            ("share_story", "yesterday", 2), ("share_story", "last7", 9),
            ("expand_summary", "last7", 4), ("not_listed", "last7", 99)))
        self.assertEqual(c["share_story"], {"yesterday": 2, "last7": 9})
        self.assertEqual(c["expand_summary"], {"yesterday": 0, "last7": 4})
        self.assertEqual(c["follow_prompt_shown"], {"yesterday": 0, "last7": 0})
        self.assertNotIn("not_listed", c)

    def test_lines_cover_every_event(self):
        lines = ga_report.event_lines(ga_report.event_counts(report(
            ("trending_click", "yesterday", 1), ("trending_click", "last7", 5))))
        self.assertEqual(len(lines), len(ga_report.EVENTS))
        self.assertIn("- trending_click: 1 yesterday, 5 last 7d", lines)


if __name__ == "__main__":
    unittest.main()
