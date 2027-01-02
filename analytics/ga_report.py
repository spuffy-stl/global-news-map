"""Daily Google Analytics summary for the Global News Map.

Queries the GA4 Data API as muse-agent@muse-spuffy.iam.gserviceaccount.com
(Viewer on the property) and prints a Markdown summary for the daily loop.

Usage: .venv/bin/python analytics/ga_report.py
Config: analytics/config.json -> {"property_id": "<numeric GA4 property id>"}
"""
import json
import os
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gauth import get_token

CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
BASE = "https://analyticsdata.googleapis.com/v1beta"
SCOPES = ["https://www.googleapis.com/auth/analytics.readonly"]
EVENTS = ["select_region", "click_story",
          "stories_shown",  # SMA-460: impression events for story CTR
          # SMA-800: share_country dropped too — the panel Share button was retired (zero uses).
          # SMA-757 dropped share_story while no surface could fire it; SMA-1051
          # brought a per-story Share back (card + /story/<id>), so it is listed
          # again below. The share_nudge_* funnel (SMA-617) stays absent — the
          # post-click nudge is gone (app.js note), so it can only read 0.
          "select_world", "select_continent", "select_country",
          "return_visit", "return_badge_click",  # SMA-497: return-hook reach
          "hook_shown",  # SMA-582: hook impression (funnel denominator)
          "hook_explore", "hook_dismiss",  # SMA-579: SMA-561 landing-hook readout
          "search_country", "reset_zoom",  # SMA-579: topbar search + map reset usage
          "search_focus", "search_no_results",  # SMA-599: search funnel denominator + failed queries
          "search_story",  # SMA-691: story picks from headline search (vs search_country place picks)
          "trending_click",  # SMA-835: homepage trending-countries strip
          "world_list_cta_click",  # SMA-849: end-of-world-list CTA
          # SMA-1065: retention funnel (shipped Dec 25), read together:
          "follow_prompt_shown", "follow_prompt_dismissed",  # SMA-1049: read-depth follow prompt
          "follow_country", "unfollow_country",  # SMA-927: country-follow uptake
          "follow_strip_shown", "follow_strip_click",  # SMA-927: homepage follow-strip funnel
          "expand_summary",  # SMA-1050: country-card summary expander
          "share_story",  # SMA-1051: per-story share (card + /story/<id> page)
          "world5_view", "world5_share", "world5_country_click",  # SMA-1049: /world-in-5 page (inline ga() in app/main.py)
          "world5_teaser_click",  # SMA-1117: homepage World in 5 teaser
          ]  # SMA-489: full drill-down funnel per view level

# SMA-1065: custom events are read for yesterday AND the last 7 days, in one
# request (two named dateRanges; GA appends a dateRange dimension).
EVENT_RANGES = [("yesterday", "yesterday", "yesterday"),
                ("last7", "7daysAgo", "yesterday")]


def events_body():
    return {
        "dateRanges": [{"startDate": s, "endDate": e, "name": n}
                       for n, s, e in EVENT_RANGES],
        "dimensions": [{"name": "eventName"}],
        "metrics": [{"name": "eventCount"}],
        "dimensionFilter": {"filter": {
            "fieldName": "eventName",
            "inListFilter": {"values": EVENTS},
        }},
    }


def event_counts(report):
    """{event: {range name: count}} for every EVENTS name (missing = 0)."""
    out = {ev: {n: 0 for n, _, _ in EVENT_RANGES} for ev in EVENTS}
    for dims, vals in rows(report):
        if len(dims) >= 2 and dims[0] in out and dims[-1] in out[dims[0]]:
            out[dims[0]][dims[-1]] = int(vals[0])
    return out


def event_lines(counts):
    return [f"- {ev}: {counts[ev]['yesterday']} yesterday, "
            f"{counts[ev]['last7']} last 7d" for ev in EVENTS]


def run_report(token, property_id, body):
    url = f"{BASE}/properties/{property_id}:runReport"
    last = None
    for attempt in range(4):
        try:
            r = requests.post(
                url,
                headers={"Authorization": "Bearer " + token},
                json=body,
                timeout=60,
            )
            if r.status_code == 200:
                return r.json()
            last = f"GA API {r.status_code}: {r.text[:300]}"
        except Exception as e:  # transient proxy/network hiccup
            last = f"{type(e).__name__}: {e}"
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(last)


def rows(report):
    out = []
    for row in report.get("rows", []):
        dims = [v["value"] for v in row.get("dimensionValues", [])]
        vals = [v["value"] for v in row.get("metricValues", [])]
        out.append((dims, vals))
    return out


# SMA-1056: likely-human segment. Desktop · Direct sessions run ~2% engaged
# (bot traffic) and dilute the raw totals; mobile and referral channels engage
# normally. GA has no per-session "engaged" dimension, so the rule is applied
# client-side from two filtered queries (see likely_human()).
HUMAN_RANGES = [("yesterday", "yesterday", "yesterday"),
                ("last7", "7daysAgo", "yesterday")]
HUMAN_METRICS = ["activeUsers", "sessions", "engagedSessions"]
HUMAN_RULE = ("likely-human = all sessions EXCEPT non-engaged sessions with "
              "deviceCategory=desktop AND sessionDefaultChannelGroup=Direct. "
              "Sessions/engaged are exact; users = users outside desktop·Direct "
              "+ desktop·Direct engaged sessions (upper bound: GA can't "
              "dedupe those users per session)")
_DESKTOP_DIRECT = {"andGroup": {"expressions": [
    {"filter": {"fieldName": "deviceCategory",
                "stringFilter": {"value": "desktop"}}},
    {"filter": {"fieldName": "sessionDefaultChannelGroup",
                "stringFilter": {"value": "Direct"}}},
]}}


def human_body(desktop_direct):
    """Report body for either side of the segment: desktop·Direct only
    (desktop_direct=True) or everything else. Two dateRanges in one request,
    so GA dedupes users within each range and adds a dateRange dimension."""
    filt = _DESKTOP_DIRECT if desktop_direct else {"notExpression": _DESKTOP_DIRECT}
    return {
        "dateRanges": [{"startDate": s, "endDate": e, "name": n}
                       for n, s, e in HUMAN_RANGES],
        "metrics": [{"name": m} for m in HUMAN_METRICS],
        "dimensionFilter": filt,
    }


def by_range(report):
    """{range name: [users, sessions, engaged]} from a human_body() report;
    a range with no rows (no traffic) is all zeros."""
    out = {n: [0, 0, 0] for n, _, _ in HUMAN_RANGES}
    for dims, vals in rows(report):
        if dims and dims[-1] in out:
            out[dims[-1]] = [int(v) for v in vals]
    return out


def likely_human(rest, dd):
    """Combine the two sides into the segment, per range.
    rest = everything outside desktop·Direct (kept whole); dd = desktop·Direct
    (only its engaged sessions are kept). Returns
    {range: {"users", "sessions", "engaged", "dropped"}}."""
    out = {}
    for n in rest:
        r_users, r_sess, r_eng = rest[n]
        _, d_sess, d_eng = dd.get(n, [0, 0, 0])
        out[n] = {"users": r_users + d_eng, "sessions": r_sess + d_eng,
                  "engaged": r_eng + d_eng, "dropped": d_sess - d_eng}
    return out


# SMA-1088: world5_view ran 22 on a day with 8 likely-human users — Direct
# /world-in-5 is mostly bots. Split these events by the SMA-1056 segment.
# GA can't tie an event to an engaged session, so the desktop·Direct side is
# reported whole as excluded; at most dd_engaged of it can be human.
SEGMENT_EVENTS = ["world5_view", "follow_prompt_shown"]
SEGMENT_METRICS = ["eventCount", "totalUsers"]


def segment_events_body(desktop_direct):
    """SEGMENT_EVENTS counts on one side of the likely-human segment, for
    both HUMAN_RANGES (GA appends a dateRange dimension)."""
    side = _DESKTOP_DIRECT if desktop_direct else {"notExpression": _DESKTOP_DIRECT}
    return {
        "dateRanges": [{"startDate": s, "endDate": e, "name": n}
                       for n, s, e in HUMAN_RANGES],
        "dimensions": [{"name": "eventName"}],
        "metrics": [{"name": m} for m in SEGMENT_METRICS],
        "dimensionFilter": {"andGroup": {"expressions": [
            {"filter": {"fieldName": "eventName",
                        "inListFilter": {"values": SEGMENT_EVENTS}}},
            side,
        ]}},
    }


def segment_event_counts(report):
    """{event: {range name: [events, users]}} for every SEGMENT_EVENTS name."""
    out = {ev: {n: [0, 0] for n, _, _ in HUMAN_RANGES} for ev in SEGMENT_EVENTS}
    for dims, vals in rows(report):
        if len(dims) >= 2 and dims[0] in out and dims[-1] in out[dims[0]]:
            out[dims[0]][dims[-1]] = [int(v) for v in vals[:2]]
    return out


def segment_event_lines(rest, dd, err=None):
    """SMA-1088: lines ADDED after the custom-event list (existing lines are
    untouched — the daily loop parses them)."""
    head = "Segment split (likely-human vs excluded desktop·Direct; yesterday / last 7d):"
    if rest is None or dd is None:
        return [head, f"- unavailable ({(err or '')[:120]})"]
    out = [head]
    for ev in SEGMENT_EVENTS:
        h, x = rest[ev], dd[ev]
        out.append(f"- {ev}: likely-human {h['yesterday'][0]} / {h['last7'][0]} events "
                   f"({h['yesterday'][1]} / {h['last7'][1]} users); excluded "
                   f"desktop·Direct {x['yesterday'][0]} / {x['last7'][0]} events "
                   f"({x['yesterday'][1]} / {x['last7'][1]} users)")
    out.append("Split rule: likely-human = outside desktop·Direct (lower bound — "
               "GA can't tie an event to an engaged session, so desktop·Direct "
               "events are excluded whole; at most the segment's desktop·Direct "
               "engaged sessions could be human).")
    return out


# SMA-1118: the combined "Top landing pages by channel" list is all Direct
# (bot-dominated), so the channels that matter for growth never show. One
# query for just these channels, grouped client-side into a top-N per channel.
LANDING_CHANNELS = ["AI Assistant", "Organic Search"]
LANDING_TOP_N = 5


def channel_landing_body():
    return {
        "dateRanges": [{"startDate": "7daysAgo", "endDate": "yesterday"}],
        "dimensions": [{"name": "sessionDefaultChannelGroup"}, {"name": "landingPage"}],
        "metrics": [{"name": "sessions"}, {"name": "engagedSessions"}],
        "dimensionFilter": {"filter": {
            "fieldName": "sessionDefaultChannelGroup",
            "inListFilter": {"values": LANDING_CHANNELS},
        }},
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
        "limit": 100,
    }


def channel_landing_lines(report, err=None):
    """SMA-1118: one compact line per LANDING_CHANNELS channel — its top
    LANDING_TOP_N landing pages as `page sessions/engaged`. Lines ADDED
    after the combined list (existing lines untouched)."""
    head = ("Top landing pages, AI Assistant / Organic Search (last 7 days; "
            "page sessions/engaged):")
    if report is None:
        return [head, f"- unavailable ({(err or '')[:120]})"]
    per = {c: [] for c in LANDING_CHANNELS}
    for dims, vals in rows(report):
        if len(dims) >= 2 and dims[0] in per:
            per[dims[0]].append((int(vals[0]), int(vals[1]), dims[1] or "(not set)"))
    out = [head]
    for chan in LANDING_CHANNELS:
        pages = sorted(per[chan], key=lambda p: (-p[0], -p[1], p[2]))
        total_s = sum(p[0] for p in pages)
        total_e = sum(p[1] for p in pages)
        top = ", ".join(f"{page} {sess}/{eng}" for sess, eng, page in pages[:LANDING_TOP_N])
        out.append(f"- {chan} ({total_s} sessions, {total_e} engaged): {top or 'none'}")
    return out


def main():
    with open(CONFIG) as f:
        pid = json.load(f)["property_id"]
    token = get_token(SCOPES)

    daily = run_report(token, pid, {
        "dateRanges": [{"startDate": "7daysAgo", "endDate": "yesterday"}],
        "dimensions": [{"name": "date"}],
        "metrics": [{"name": m} for m in
                    ["activeUsers", "sessions", "engagedSessions", "screenPageViews"]],
        "orderBys": [{"dimension": {"dimensionName": "date"}}],
    })
    new_ret = run_report(token, pid, {
        "dateRanges": [{"startDate": "7daysAgo", "endDate": "yesterday"}],
        "dimensions": [{"name": "newVsReturning"}],
        "metrics": [{"name": "activeUsers"}],
    })
    events = run_report(token, pid, events_body())
    # SMA-400: device + traffic-source visibility so mobile-UX and SEO-source
    # decisions stop being guesses. SMA-850: + engagedSessions, so the loop can
    # tell whether mobile visitors engage worse than desktop.
    devices = run_report(token, pid, {
        "dateRanges": [{"startDate": "7daysAgo", "endDate": "yesterday"}],
        "dimensions": [{"name": "deviceCategory"}],
        "metrics": [{"name": "activeUsers"}, {"name": "sessions"},
                    {"name": "engagedSessions"}],
    })
    # SMA-850: click_story per device — does the small-screen panel convert?
    device_clicks = run_report(token, pid, {
        "dateRanges": [{"startDate": "7daysAgo", "endDate": "yesterday"}],
        "dimensions": [{"name": "deviceCategory"}],
        "metrics": [{"name": "eventCount"}],
        "dimensionFilter": {"filter": {
            "fieldName": "eventName",
            "stringFilter": {"value": "click_story"},
        }},
    })
    channels = run_report(token, pid, {
        "dateRanges": [{"startDate": "7daysAgo", "endDate": "yesterday"}],
        "dimensions": [{"name": "sessionDefaultChannelGroup"}],
        "metrics": [{"name": "sessions"}],
    })
    # SMA-498: which pages pull organic/AI-assistant traffic — needed to judge
    # whether the country SEO pages (SMA-399) and llms.txt (SMA-494) earn
    # their keep or whether it is all the homepage.
    landing = run_report(token, pid, {
        "dateRanges": [{"startDate": "7daysAgo", "endDate": "yesterday"}],
        "dimensions": [{"name": "sessionDefaultChannelGroup"}, {"name": "landingPage"}],
        "metrics": [{"name": "sessions"}, {"name": "engagedSessions"}],
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
        "limit": 10,
    })
    # SMA-1118: AI Assistant / Organic Search landing pages (never blocks).
    chan_landing, chan_landing_err = None, None
    try:
        chan_landing = run_report(token, pid, channel_landing_body())
    except RuntimeError as e:
        chan_landing_err = str(e)
    # SMA-814: country x channel engagement, so a 0-engagement cell (e.g. the
    # Nov 8-9 China · Direct wave) is visible at a glance. Falls back to
    # country-only if the API rejects the combination.
    geo_body = {
        "dateRanges": [{"startDate": "7daysAgo", "endDate": "yesterday"}],
        "dimensions": [{"name": "country"}, {"name": "sessionDefaultChannelGroup"}],
        "metrics": [{"name": "sessions"}, {"name": "engagedSessions"}],
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
        "limit": 12,
    }
    geo_fallback = None
    try:
        geo = run_report(token, pid, geo_body)
    except RuntimeError as e:
        geo_fallback = str(e)
        geo_body["dimensions"] = [{"name": "country"}]
        geo = run_report(token, pid, geo_body)
    # SMA-863: device x channel engagement, so a desktop-vs-mobile gap can be
    # read as bot mix (Direct/Unassigned) vs a real UX gap without a one-off
    # query. Falls back to device-only if the API rejects the combination.
    devchan_body = {
        "dateRanges": [{"startDate": "7daysAgo", "endDate": "yesterday"}],
        "dimensions": [{"name": "deviceCategory"}, {"name": "sessionDefaultChannelGroup"}],
        "metrics": [{"name": "sessions"}, {"name": "engagedSessions"}],
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
    }
    devchan_fallback = None
    try:
        devchan = run_report(token, pid, devchan_body)
    except RuntimeError as e:
        devchan_fallback = str(e)
        devchan_body["dimensions"] = [{"name": "deviceCategory"}]
        devchan = run_report(token, pid, devchan_body)
    # SMA-1056: likely-human segment (never blocks the rest of the report).
    human, human_err = None, None
    try:
        human = likely_human(by_range(run_report(token, pid, human_body(False))),
                             by_range(run_report(token, pid, human_body(True))))
    except RuntimeError as e:
        human_err = str(e)
    # SMA-1088: world5_view / follow_prompt_shown by segment (never blocks).
    seg_rest, seg_dd, seg_err = None, None, None
    try:
        seg_rest = segment_event_counts(run_report(token, pid, segment_events_body(False)))
        seg_dd = segment_event_counts(run_report(token, pid, segment_events_body(True)))
    except RuntimeError as e:
        seg_err = str(e)

    days = rows(daily)
    tot = [0, 0, 0, 0]
    for _, vals in days:
        for i in range(4):
            tot[i] += int(vals[i])
    y = days[-1][1] if days else ["0"] * 4

    lines = ["## Google Analytics — Global News Map", ""]
    lines.append(f"Yesterday ({days[-1][0][0] if days else 'n/a'}): **{y[0]}** users, "
                 f"**{y[1]}** sessions, **{y[2]}** engaged sessions, **{y[3]}** page views.")
    lines.append(f"Last 7 days: **{tot[0]}** users, **{tot[1]}** sessions, "
                 f"**{tot[2]}** engaged sessions, **{tot[3]}** page views.")
    lines.extend(human_lines(human, human_err))
    lines.append("")
    lines.append("Daily active users (last 7 days):")
    for dims, vals in days:
        lines.append(f"- {dims[0]}: {vals[0]}")
    lines.append("")
    lines.append("New vs returning (last 7 days):")
    for dims, vals in rows(new_ret):
        label = dims[0] or "(unassigned)"  # SMA-498: GA returns a blank label row
        lines.append(f"- {label}: {vals[0]} users")
    lines.append("")
    lines.append("Custom events (yesterday / last 7 days):")
    lines.extend(event_lines(event_counts(events)))
    lines.append("")
    lines.extend(segment_event_lines(seg_rest, seg_dd, seg_err))
    lines.append("")
    lines.append("Device category (last 7 days):")
    clicks = {dims[0]: int(vals[0]) for dims, vals in rows(device_clicks)}
    for dims, vals in sorted(rows(devices)):
        sess, engaged = int(vals[1]), int(vals[2])
        rate = f"{engaged / sess:.0%}" if sess else "n/a"
        n_clicks = clicks.get(dims[0], 0)
        per_sess = f"{n_clicks / sess:.2f}" if sess else "n/a"
        lines.append(f"- {dims[0]}: {vals[0]} users, {vals[1]} sessions, "
                     f"{engaged} engaged ({rate} engagement rate), "
                     f"{n_clicks} click_story ({per_sess}/session)")
    lines.append("")
    if devchan_fallback:
        lines.append("Device engagement (last 7 days; device x channel rejected: "
                     f"{devchan_fallback[:120]}):")
    else:
        lines.append("Device by channel (last 7 days):")
    # Group by device, then sessions desc within each device.
    for dims, vals in sorted(rows(devchan), key=lambda r: (r[0][0], -int(r[1][0]))):
        sess, engaged = int(vals[0]), int(vals[1])
        rate = f"{engaged / sess:.0%}" if sess else "n/a"
        label = " · ".join(dims)
        lines.append(f"- {label}: {sess} sessions, {engaged} engaged "
                     f"({rate} engagement rate)")
    lines.append("")
    lines.append("Traffic source, default channel group (last 7 days):")
    chan_rows = sorted(rows(channels), key=lambda r: int(r[1][0]), reverse=True)
    for dims, vals in chan_rows:
        lines.append(f"- {dims[0]}: {vals[0]} sessions")
    lines.append("")
    lines.append("Top landing pages by channel (last 7 days):")
    for dims, vals in rows(landing):
        lines.append(f"- {dims[0]} · {dims[1]}: {vals[0]} sessions, {vals[1]} engaged")
    lines.extend(channel_landing_lines(chan_landing, chan_landing_err))
    lines.append("")
    if geo_fallback:
        lines.append("Top countries (last 7 days; country x channel rejected: "
                     f"{geo_fallback[:120]}):")
    else:
        lines.append("Top countries by channel (last 7 days):")
    for dims, vals in rows(geo):
        sess, engaged = int(vals[0]), int(vals[1])
        rate = f"{engaged / sess:.0%}" if sess else "n/a"
        label = " · ".join(dims)
        lines.append(f"- {label}: {sess} sessions, {engaged} engaged "
                     f"({rate} engagement rate)")

    # SMA-543: Search Console snapshot — indexed-page count (cached, refreshed
    # by analytics/sc_snapshot.py) + top queries, alongside the GA numbers.
    lines.append("")
    lines.append("## Search Console — globalnewsmap.net (last 7d)")
    lines.extend(sc_section())
    print("\n".join(lines))


def human_lines(human, err=None):
    """SMA-1056: the likely-human lines printed under the raw totals."""
    if human is None:
        return [f"Likely-human segment: unavailable ({(err or '')[:120]})"]
    out = []
    for n, label in (("yesterday", "Likely-human yesterday"),
                     ("last7", "Likely-human last 7 days")):
        h = human[n]
        rate = f"{h['engaged'] / h['sessions']:.0%}" if h["sessions"] else "n/a"
        out.append(f"{label}: **{h['users']}** users, **{h['sessions']}** "
                   f"sessions, **{h['engaged']}** engaged sessions "
                   f"({rate} engagement rate; {h['dropped']} desktop·Direct "
                   f"non-engaged sessions excluded).")
    out.append(f"Segment rule: {HUMAN_RULE}.")
    return out


def _snapshot_age_h(snap_path):
    """SMA-624: age of a snapshot in hours, from its own generated_at field.
    File mtime is NOT a freshness signal — a git checkout/merge touches the
    file and made a 9-day-old snapshot report as 'fresh, 24.0h old' on
    2026-10-17, so the SMA-573 auto-refresh never fired. mtime is only the
    fallback when generated_at is missing/unparseable. None = no snapshot."""
    try:
        with open(snap_path) as f:
            generated = json.load(f).get("generated_at", "")
        from datetime import datetime, timezone
        ts = datetime.strptime(generated, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
        return (time.time() - ts) / 3600
    except Exception:
        pass
    try:
        return (time.time() - os.path.getmtime(snap_path)) / 3600
    except OSError:
        return None


def maybe_refresh_snapshot(snap_path):
    """SMA-573: kick off a detached sc_snapshot.py refresh when the cached
    snapshot is >24h old (or missing), so the daily loop never silently
    reads indexing data older than ~48h. Detached on purpose: a full
    refresh inspects ~165 URLs and takes several minutes — the report
    must not block on it; the NEXT run reads the fresh snapshot.
    Returns a human-readable note, or None when no refresh was needed."""
    age_h = _snapshot_age_h(snap_path)
    if age_h is not None and age_h <= 24:
        return None
    pid_path = snap_path + ".refresh.pid"
    try:  # don't stack a second refresh on one already running
        with open(pid_path) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return "Snapshot refresh already in progress (SMA-573 auto-refresh)."
    except Exception:
        pass
    try:
        import subprocess
        here = os.path.dirname(os.path.abspath(__file__))
        log = open(os.path.join(here, "sc_snapshot_refresh.log"), "ab")
        proc = subprocess.Popen(
            [sys.executable, os.path.join(here, "sc_snapshot.py")],
            stdout=log, stderr=log, start_new_session=True, cwd=here)
        with open(pid_path, "w") as f:
            f.write(str(proc.pid))
        age_txt = "missing" if age_h is None else f"{age_h:.1f}h old"
        return (f"Snapshot {age_txt} — auto-refresh kicked off in the "
                f"background (SMA-573, pid {proc.pid}); next run reads "
                f"fresh data.")
    except Exception as e:
        return f"Snapshot auto-refresh FAILED to start ({e}) — run analytics/sc_snapshot.py manually."


def sc_section():
    """Indexed-page count from the cached snapshot + top-5 queries via the
    Search Analytics API. Never blocks the GA report on failure."""
    out = []
    snap_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "sc_snapshot.json")
    refresh_note = maybe_refresh_snapshot(snap_path)
    if refresh_note:
        out.append(refresh_note)
    try:
        with open(snap_path) as f:
            snap = json.load(f)
        age_h = _snapshot_age_h(snap_path)
        freshness = "fresh" if (age_h is not None and age_h < 48) else "STALE"
        out.append(f"Indexed pages: **{snap['indexed']}/{snap['sitemap_urls']}** "
                   f"(snapshot {snap['generated_at']}, {freshness}, {age_h:.1f}h old)")
        other = {k: v for k, v in snap.get("by_coverage", {}).items()
                 if k != "Submitted and indexed"}
        if other:
            out.append("Non-indexed coverage states: " +
                       ", ".join(f"{k}={v}" for k, v in sorted(other.items())))
    except FileNotFoundError:
        out.append("Indexed pages: n/a (no snapshot yet — run analytics/sc_snapshot.py)")
    except Exception as e:
        out.append(f"Indexed pages: n/a (snapshot unreadable: {e})")
    try:
        token = get_token(["https://www.googleapis.com/auth/webmasters.readonly"])
        r = requests.post(
            "https://www.googleapis.com/webmasters/v3/sites/"
            "sc-domain%3Aglobalnewsmap.net/searchAnalytics/query",
            headers={"Authorization": "Bearer " + token},
            json={"startDate": time.strftime("%Y-%m-%d",
                                             time.gmtime(time.time() - 7 * 86400)),
                  "endDate": time.strftime("%Y-%m-%d", time.gmtime()),
                  "dimensions": ["query"], "rowLimit": 5},
            timeout=45)
        if r.status_code == 200:
            out.append("Top search queries (7d):")
            for row in (r.json().get("rows") or []):
                out.append(f"- {row['keys'][0]}: {row['clicks']} clicks, "
                           f"{row['impressions']} impressions, "
                           f"avg pos {row['position']:.1f}")
        else:
            out.append(f"Top queries: unavailable (SC API {r.status_code})")
    except Exception as e:
        out.append(f"Top queries: unavailable ({type(e).__name__})")
    return out


if __name__ == "__main__":
    main()
