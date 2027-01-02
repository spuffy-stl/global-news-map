"""Anonymous per-session engagement log (SMA-816, mirrors Timeline Compare's
SMA-528).

GA4 stays the topline source, but it aggregates and thresholds tiny numbers
and cannot return one visit's step-by-step path. This log records the same
funnel the frontend already fires to GA (selections, story clicks, search,
share, landing hook) plus session_start/session_end, keyed by a random
per-tab session id the client keeps in sessionStorage (dies with the tab).

Privacy (2026-09-27 analytics stance — anonymous session analytics only):
no cookies, no IP, no user agent, no persistent or cross-session id. Event
names and prop keys are allow-listed; props are limited to taxonomy slugs /
country names, view levels, source names, story URLs, landing path,
referrer host and the truncated search text GA already receives.

Storage: its own SQLite file (`sessions.db`) in DATA_DIR, separate from the
rebuildable headline cache. In production DATA_DIR is the host directory
/opt/news-data bind-mounted into the container (deploy/deploy.sh), so the
log survives app restarts, container redeploys and VM reboots.
"""
import json
import os
import re
import sqlite3
import threading
import time

from . import config

_lock = threading.Lock()
DB_PATH = os.path.join(config.DATA_DIR, "sessions.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    event TEXT NOT NULL,
    props TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_session_events_session_ts
    ON session_events(session_id, ts);
CREATE INDEX IF NOT EXISTS idx_session_events_ts
    ON session_events(ts);
"""

# The GA funnel (app/static/app.js trackEvent call sites) + session bounds.
EVENTS = frozenset({
    "session_start", "page_load", "session_end",
    "select_world", "select_continent", "select_region", "select_country",
    "stories_shown", "click_story",
    "search_focus", "search_country", "search_story", "search_no_results",
    "share_country",
    "share_story",  # SMA-1051: per-story share (card + /story/<id> page)
    "expand_summary",  # SMA-1050: country-card summary expander (expand only)
    "hook_shown", "hook_explore", "hook_dismiss",
    "return_visit", "return_badge_click",
    "reset_zoom",
    "trending_click",  # SMA-835: homepage trending-countries strip
    "world_list_cta_click",  # SMA-849: end of the homepage world list
    "follow_country", "unfollow_country",  # SMA-927: country follow
    "follow_strip_shown", "follow_strip_click",  # SMA-927: homepage follow strip
    "follow_prompt_shown", "follow_prompt_dismissed",  # SMA-1049: follow prompt
    "world5_teaser_click",  # SMA-1117: homepage World in 5 teaser
})

# Allowed prop keys -> max string length. Anything else is dropped.
PROP_LIMITS = {
    "path": 200, "ref": 100,
    "continent": 60, "region": 60, "country": 80,
    "level": 20, "source": 120, "via": 20, "method": 20, "kind": 20,
    "value": 80, "query": 40, "story": 400,
    "count": 0, "hours_away": 0, "new_count": 0,  # integers
}

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9-]{16,64}$")
MAX_BODY_BYTES = 4096
MAX_EVENTS_PER_SESSION = 300
RETENTION_DAYS = 180
MAX_ROWS = 500_000  # hard ceiling against junk POSTs on the e2-micro disk
_PRUNE_EVERY = 500

_inserts_since_prune = 0


def _connect():
    os.makedirs(config.DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _lock:
        conn = _connect()
        try:
            conn.executescript(SCHEMA)
            _prune(conn)
            conn.commit()
        finally:
            conn.close()


def _prune(conn):
    cutoff = int((time.time() - RETENTION_DAYS * 86400) * 1000)
    conn.execute("DELETE FROM session_events WHERE ts < ?", (cutoff,))
    total = conn.execute("SELECT COUNT(*) FROM session_events").fetchone()[0]
    if total > MAX_ROWS:
        conn.execute(
            "DELETE FROM session_events WHERE id IN "
            "(SELECT id FROM session_events ORDER BY id LIMIT ?)",
            (total - MAX_ROWS,),
        )


def clean_props(props):
    """Allow-listed keys only; strings truncated, integers coerced."""
    out = {}
    if not isinstance(props, dict):
        return out
    for key, limit in PROP_LIMITS.items():
        val = props.get(key)
        if val is None or isinstance(val, (dict, list)):
            continue
        if limit == 0:
            if isinstance(val, bool):
                continue
            try:
                out[key] = int(val)
            except (TypeError, ValueError):
                continue
        else:
            s = " ".join(str(val).split())[:limit]
            if s:
                out[key] = s
    return out


def parse_event(payload):
    """Validate a POST /api/events body. Returns (session_id, event, props)
    or None when it is not an event we record."""
    if not isinstance(payload, dict):
        return None
    sid = payload.get("session_id")
    event = payload.get("event")
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid):
        return None
    if event not in EVENTS:
        return None
    return sid, event, clean_props(payload.get("props"))


def record_event(session_id, event, props, ts_ms=None):
    """Append one event. Returns False when the session hit its cap."""
    global _inserts_since_prune
    ts_ms = int(ts_ms if ts_ms is not None else time.time() * 1000)
    with _lock:
        conn = _connect()
        try:
            n = conn.execute(
                "SELECT COUNT(*) FROM session_events WHERE session_id = ?",
                (session_id,),
            ).fetchone()[0]
            if n >= MAX_EVENTS_PER_SESSION:
                return False
            conn.execute(
                "INSERT INTO session_events (session_id, ts, event, props)"
                " VALUES (?, ?, ?, ?)",
                (session_id, ts_ms, event, json.dumps(props, separators=(",", ":"))),
            )
            _inserts_since_prune += 1
            if _inserts_since_prune >= _PRUNE_EVERY:
                _inserts_since_prune = 0
                _prune(conn)
            conn.commit()
            return True
        finally:
            conn.close()


# Stage reach in the summary: a session "reached" a stage if it fired any of
# the listed events.
STAGES = [
    ("session_start", ("session_start",)),
    ("hook_shown", ("hook_shown",)),
    ("hook_explore", ("hook_explore",)),
    ("select_any", ("select_continent", "select_region", "select_country")),
    ("select_country", ("select_country",)),
    ("trending_click", ("trending_click",)),
    ("world_list_cta_click", ("world_list_cta_click",)),
    ("follow_country", ("follow_country",)),  # SMA-927
    ("follow_strip_click", ("follow_strip_click",)),  # SMA-927
    ("search_any", ("search_country", "search_story", "search_no_results")),
    ("stories_shown", ("stories_shown",)),
    ("click_story", ("click_story",)),
    ("share_country", ("share_country",)),
    ("share_story", ("share_story",)),  # SMA-1051
    ("expand_summary", ("expand_summary",)),  # SMA-1050
    ("session_end", ("session_end",)),
]


# SMA-918: bot-like session flag. The log over-counted sessions 2.5-10x vs GA
# (SMA-889, Nov 29: 49 log starts vs 5 GA sessions); the excess was thin
# (<10s), rigid and click-free. Computed from the stored events only — no
# UA/IP is collected. A session is bot-like when it lasted under
# BOT_MAX_DURATION_MS (first to last event) AND has no interaction.
BOT_MAX_DURATION_MS = 10_000

# Events that only a visitor's action fires. Everything else (session_start,
# page_load, session_end, stories_shown, hook_shown, follow_strip_shown,
# follow_prompt_shown, return_visit) fires on its own during a page load or
# unload (or a read timer). search_focus
# is excluded: it is a focus, not a completed search.
INTERACTION_EVENTS = frozenset({
    "click_story",
    "select_world", "select_continent",
    "search_country", "search_story", "search_no_results",
    "share_country", "share_story",
    "expand_summary",  # SMA-1050
    "hook_explore", "hook_dismiss",
    "return_badge_click", "reset_zoom",
    "trending_click", "world_list_cta_click",
    "follow_country", "unfollow_country", "follow_strip_click",
    "follow_prompt_dismissed",
    "world5_teaser_click",  # SMA-1117
})
# select_country / select_region are interactions EXCEPT the one boot fires
# on a deep-link landing (/country/<slug>, /region/<slug>), which is
# indistinguishable from a tap in the event itself — see _boot_selects.
DEEP_LINK_SELECTS = {"select_country": "/country/", "select_region": "/region/"}
LOAD_EVENTS = ("session_start", "page_load")


def _slug(name):
    """Mirror of app.js countrySlug()."""
    return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")


def _select_path(event):
    props = event.get("props") or {}
    if event["event"] == "select_country" and props.get("country"):
        return "/country/" + _slug(props["country"])
    if event["event"] == "select_region" and props.get("region"):
        return "/region/" + props["region"]
    return None


def _boot_selects(events):
    """Indexes of select_country/select_region events fired by deep-link
    boot routing rather than by the visitor. Each page load
    (session_start/page_load) on /country/<slug> or /region/<slug> fires one
    selection for that place; the first matching selection is attributed
    to it. When the load event never arrived (missing session_start), the
    earliest path any event carries (usually session_end's) stands in for
    the landing path."""
    paths = [(e.get("props") or {}).get("path") for e in events
             if e["event"] in LOAD_EVENTS]
    if not paths:
        paths = [next((p for p in ((e.get("props") or {}).get("path")
                                   for e in events) if p), None)]
    boot = set()
    for path in paths:
        if not path or not path.startswith(tuple(DEEP_LINK_SELECTS.values())):
            continue
        for i, e in enumerate(events):
            if i not in boot and e["event"] in DEEP_LINK_SELECTS and _select_path(e) == path:
                boot.add(i)
                break
    return boot


def classify_session(events):
    """SMA-918: bot-like vs human-like for one session's ordered events.

    Returns {"bot_like", "duration_ms", "interactions", "has_start",
    "has_end"}. Duration is first to last stored event (server receive
    time), so a session missing session_start or session_end is measured
    over the events that did arrive — a lone session_end is 0ms. Missing
    bounds never decide the class on their own; they are reported so the
    sessions can be counted separately."""
    names = [e["event"] for e in events]
    duration = (events[-1]["ts"] - events[0]["ts"]) if events else 0
    boot = _boot_selects(events)
    interactions = sum(
        1 for i, e in enumerate(events)
        if e["event"] in INTERACTION_EVENTS
        or (e["event"] in DEEP_LINK_SELECTS and i not in boot)
    )
    return {
        "bot_like": duration < BOT_MAX_DURATION_MS and interactions == 0,
        "duration_ms": duration,
        "interactions": interactions,
        "has_start": "session_start" in names,
        "has_end": "session_end" in names,
    }


def country_engagement(days=7):
    """SMA-835: country ADMIN name -> number of distinct sessions that
    selected it (select_country) in the last `days` days. The session log
    is JS-only, so this is the bot-free engagement signal; counting
    sessions rather than events keeps one busy tab from dominating.
    (click_story carries no country prop, so selection is the signal.)"""
    cutoff = int((time.time() - days * 86400) * 1000)
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT session_id, props FROM session_events"
                " WHERE event = 'select_country' AND ts >= ?",
                (cutoff,),
            ).fetchall()
        finally:
            conn.close()
    seen = {}
    for r in rows:
        try:
            country = json.loads(r["props"] or "{}").get("country")
        except ValueError:
            continue
        if country:
            seen.setdefault(country, set()).add(r["session_id"])
    return {country: len(sids) for country, sids in seen.items()}


HUMAN_SCAN_MAX = 1000  # sessions examined at most to fill a human-only page


def _load_sessions(conn, limit, offset=0):
    """Sessions [offset, offset+limit) by latest activity, most recent
    first, each with all of its stored events in order."""
    sids = [
        r["session_id"] for r in conn.execute(
            "SELECT session_id, MAX(ts) AS last_ts FROM session_events"
            " GROUP BY session_id ORDER BY last_ts DESC, session_id LIMIT ? OFFSET ?",
            (limit, offset),
        )
    ]
    events = {sid: [] for sid in sids}
    if sids:
        marks = ",".join("?" * len(sids))
        rows = conn.execute(
            "SELECT session_id, ts, event, props FROM session_events"
            " WHERE session_id IN ({}) ORDER BY ts, id".format(marks),
            sids,
        ).fetchall()
        for r in rows:
            events[r["session_id"]].append({
                "ts": r["ts"],
                "event": r["event"],
                "props": json.loads(r["props"] or "{}"),
            })
    return [{"session_id": sid, "events": events[sid]} for sid in sids]


def get_sessions(limit=25, human_only=False):
    """Last `limit` sessions (by latest activity, most recent first), each
    with its events in order and its SMA-918 classification
    (classify_session fields), plus stage reach over the returned sessions.

    human_only: skip bot-like sessions and keep scanning older ones (up to
    HUMAN_SCAN_MAX) until `limit` human-like sessions are found. The
    summary's scanned/human_like/bot_like/missing_* counts cover every
    session examined, so the excluded volume stays visible."""
    scanned = []
    with _lock:
        conn = _connect()
        try:
            if not human_only:
                scanned = _load_sessions(conn, limit)
            else:
                batch = max(limit, 50)
                while len(scanned) < HUMAN_SCAN_MAX:
                    page = _load_sessions(
                        conn, min(batch, HUMAN_SCAN_MAX - len(scanned)), len(scanned))
                    for s in page:
                        s.update(classify_session(s["events"]))
                    scanned.extend(page)
                    if len(page) < batch or sum(
                            1 for s in scanned if not s["bot_like"]) >= limit:
                        break
        finally:
            conn.close()

    for s in scanned:
        if "bot_like" not in s:
            s.update(classify_session(s["events"]))
    if human_only:
        sessions = [s for s in scanned if not s["bot_like"]][:limit]
        if len(sessions) == limit:
            # Count only the window the page covers (newest through the
            # oldest returned session), not the rest of the last batch.
            scanned = scanned[:scanned.index(sessions[-1]) + 1]
    else:
        sessions = scanned
    summary = {"sessions": len(sessions)}
    for stage, names in STAGES:
        summary[stage] = sum(
            1 for s in sessions if any(e["event"] in names for e in s["events"])
        )
    # Of the sessions whose start is in the window, the share that clicked
    # through to at least one story.
    started = [
        s for s in sessions if any(e["event"] == "session_start" for e in s["events"])
    ]
    clicked = sum(
        1 for s in started if any(e["event"] == "click_story" for e in s["events"])
    )
    summary["start_to_click"] = round(clicked / len(started), 3) if started else None
    # SMA-918: classification over every session examined (equal to the
    # returned sessions unless human_only skipped bot-like ones).
    summary["filter"] = "human" if human_only else "all"
    summary["scanned"] = len(scanned)
    summary["human_like"] = sum(1 for s in scanned if not s["bot_like"])
    summary["bot_like"] = sum(1 for s in scanned if s["bot_like"])
    summary["missing_start"] = sum(1 for s in scanned if not s["has_start"])
    summary["missing_end"] = sum(1 for s in scanned if not s["has_end"])
    return {"sessions": sessions, "summary": summary}
