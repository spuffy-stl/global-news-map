"""SQLite storage for headlines (stdlib sqlite3, thread-safe via a lock).

Headlines are tagged with the full taxonomy: continent > region > country
(ADMIN name). Migrated from the old single `region` column (which held the
six continent slugs) in SMA-360.
"""
import hashlib
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from . import config, corroboration, ranking
from .textclean import (
    clean_summary,
    clean_title,
    is_non_latin,
    normalize_title,
    normalize_url,
)

_lock = threading.Lock()
DB_PATH = os.path.join(config.DATA_DIR, "news.db")

TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS headlines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    continent TEXT NOT NULL,
    region TEXT NOT NULL,
    country TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT,
    url TEXT NOT NULL,
    source TEXT,
    published_at TEXT,
    fetched_at TEXT NOT NULL,
    title_norm TEXT,
    image_url TEXT,
    categories TEXT,
    feed_url TEXT,
    UNIQUE(url, country)
);
"""

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_headlines_country_fetched
    ON headlines(country, fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_headlines_continent_fetched
    ON headlines(continent, fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_headlines_country_title
    ON headlines(country, title_norm);
"""

FEED_HEALTH_SCHEMA = """
CREATE TABLE IF NOT EXISTS feed_health (
    url TEXT PRIMARY KEY,
    name TEXT,
    last_attempt TEXT,
    last_success TEXT,
    last_item_count INTEGER,
    newest_entry_at TEXT,
    last_error TEXT,
    undated_item_count INTEGER
);
"""

# SMA-714: first-party aggregate of failed story searches. GA captures no
# query text for search_no_results (the param is sent but not registered as
# a custom dimension, and the SA has Viewer-only access so it cannot
# register one), so the server records the dead-end terms itself. Privacy:
# normalized query text only, aggregated counts, no IP, no user id, no
# per-event timestamps beyond first/last seen — consistent with the
# 2026-09-27 analytics stance (anonymous, no persistent identifiers).
FAILED_SEARCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS failed_searches (
    query TEXT PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT,
    last_seen TEXT
);
"""

# SMA-829: lazy headline translations, stored next to the originals in this
# database. Keyed by a hash of the original title (not the row id), so a
# headline shared by several countries' feeds — or re-inserted after a
# prune — is translated once per language, ever. source_languages memoises
# each outlet's detected language so, e.g., English outlets are never sent
# to the provider for English readers. translation_usage is the monthly
# character counter behind the spend ceiling. No visitor data in any table.
#
# SMA-862: the cache is independent of the headline lifecycle — pruning a
# headline never deletes its translation (the old prune_translations did,
# so feeds that re-surface pruned stories were paid for on every crawl).
# story_url (normalized) + title_norm give a second lookup key so a
# retitled story still hits the cache (rule: i18n.is_material_retitle).
# Eviction is by age only: see TRANSLATION_CACHE_TTL_DAYS.
TRANSLATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS headline_translations (
    title_hash TEXT NOT NULL,
    lang TEXT NOT NULL,
    translated TEXT NOT NULL,
    source_lang TEXT,
    created_at TEXT NOT NULL,
    story_url TEXT,
    title_norm TEXT,
    PRIMARY KEY (title_hash, lang)
);
CREATE TABLE IF NOT EXISTS source_languages (
    source TEXT PRIMARY KEY,
    lang TEXT NOT NULL,
    agree INTEGER NOT NULL DEFAULT 1,
    seeded INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS translation_usage (
    month TEXT PRIMARY KEY,
    chars INTEGER NOT NULL DEFAULT 0,
    calls INTEGER NOT NULL DEFAULT 0
);
"""

# Backwards-compatible alias (tests/scripts may import SCHEMA).
SCHEMA = TABLE_SCHEMA + INDEXES

MAX_PER_COUNTRY = 100


def _connect():
    os.makedirs(config.DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _migrate(conn):
    """Bring old databases (single `region` column) to the new schema."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(headlines)")}
    if not cols:
        return
    if "region" in cols and "continent" not in cols:
        # Old `region` held the six continent slugs: rename preserves data.
        conn.execute("ALTER TABLE headlines RENAME COLUMN region TO continent")
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(headlines)")}
    if "region" not in cols:
        conn.execute("ALTER TABLE headlines ADD COLUMN region TEXT NOT NULL DEFAULT ''")
    if "country" not in cols:
        conn.execute("ALTER TABLE headlines ADD COLUMN country TEXT NOT NULL DEFAULT ''")
    if "title_norm" not in cols:
        # SMA-695: dedupe key (see textclean.normalize_title). Backfilled
        # here so the insert-time 48h check works on pre-existing rows.
        conn.execute("ALTER TABLE headlines ADD COLUMN title_norm TEXT")
        for row in conn.execute("SELECT id, title FROM headlines").fetchall():
            conn.execute(
                "UPDATE headlines SET title_norm = ? WHERE id = ?",
                (normalize_title(row["title"] or ""), row["id"]),
            )
    if "image_url" not in cols:
        # SMA-1051: story image from the feed (OG preview on /story/<id>).
        # Existing rows stay NULL until re-crawled; upsert backfills them.
        conn.execute("ALTER TABLE headlines ADD COLUMN image_url TEXT")
    if "categories" not in cols:
        # SMA-1054: feed <category> tags (ranking.normalize_categories).
        # Existing rows stay NULL (scored as uncategorized) until re-crawled.
        conn.execute("ALTER TABLE headlines ADD COLUMN categories TEXT")
    if "feed_url" not in cols:
        # SMA-1054: the configured feed a row was crawled from, so a feed
        # URL change can purge the old feed's rows. Existing rows stay NULL
        # until re-crawled (see purge_unconfigured_sources).
        conn.execute("ALTER TABLE headlines ADD COLUMN feed_url TEXT")
    _migrate_uniqueness(conn)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_headlines_country_fetched "
        "ON headlines(country, fetched_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_headlines_continent_fetched "
        "ON headlines(continent, fetched_at DESC)"
    )


def _migrate_uniqueness(conn):
    """Replace the old global UNIQUE(url) with UNIQUE(url, country).

    A feed can be subscribed to by several countries (e.g. a shared
    English-language feed); the story must exist once per country, not once
    globally. SQLite cannot drop a constraint, so rebuild the table when the
    old single-column unique index is present.
    """
    auto = [
        r for r in conn.execute("PRAGMA index_list(headlines)")
        if r["origin"] == "u" and r["name"].startswith("sqlite_autoindex")
    ]
    needs_rebuild = False
    for idx in auto:
        quoted = '"' + idx["name"].replace('"', '""') + '"'
        cols = [r["name"] for r in conn.execute("PRAGMA index_info({})".format(quoted))]
        if cols == ["url"]:
            needs_rebuild = True
    if not needs_rebuild:
        return
    conn.execute(
        """CREATE TABLE headlines_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            continent TEXT NOT NULL,
            region TEXT NOT NULL,
            country TEXT NOT NULL,
            title TEXT NOT NULL,
            summary TEXT,
            url TEXT NOT NULL,
            source TEXT,
            published_at TEXT,
            fetched_at TEXT NOT NULL,
            title_norm TEXT,
            image_url TEXT,
            categories TEXT,
            feed_url TEXT,
            UNIQUE(url, country)
        )"""
    )
    conn.execute(
        """INSERT INTO headlines_new
           (id, continent, region, country, title, summary, url, source, published_at, fetched_at, title_norm, image_url, categories,
            feed_url)
           SELECT id, continent, region, country, title, summary, url, source, published_at, fetched_at, title_norm, image_url, categories,
            feed_url
           FROM headlines"""
    )
    conn.execute("DROP TABLE headlines")
    conn.execute("ALTER TABLE headlines_new RENAME TO headlines")


def init_db():
    with _lock:
        conn = _connect()
        try:
            conn.executescript(TABLE_SCHEMA)
            _migrate(conn)
            conn.executescript(INDEXES)
            conn.executescript(FEED_HEALTH_SCHEMA)
            _migrate_feed_health(conn)
            conn.executescript(FAILED_SEARCH_SCHEMA)
            conn.executescript(TRANSLATION_SCHEMA)
            _migrate_translations(conn)
            conn.commit()
        finally:
            conn.close()
    clamp_future_dates()
    clean_stored_text()


def utcnow_iso():
    return datetime.now(timezone.utc).isoformat()


def _sanitize_published_at(published_at, fallback_iso):
    """SMA-693: feeds sometimes emit nonsense future dates (Taipei Times
    date-only entries landing tomorrow, ADIAC items dated 2029/2030). A
    future-dated row sorts above everything forever, pinning the world
    list and emitting an invalid JSON-LD datePublished. Anything later
    than now + 1h is replaced with the fetch time; unparseable values
    are dropped (ordering then falls back to fetched_at)."""
    if not published_at:
        return None
    try:
        pub = datetime.fromisoformat(published_at)
    except (ValueError, TypeError):
        return None
    if pub.tzinfo is None:
        pub = pub.replace(tzinfo=timezone.utc)
    horizon = datetime.now(timezone.utc) + timedelta(hours=1)
    if pub > horizon:
        return fallback_iso
    return published_at


def clamp_future_dates():
    """One-shot cleanup for rows already stored with future dates.

    Runs at startup (init_db) so a deploy immediately un-pins any world
    list held hostage by a bad feed date. Returns rows fixed.
    """
    horizon = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE headlines SET published_at = fetched_at"
                " WHERE published_at IS NOT NULL AND published_at > ?",
                (horizon,),
            )
            fixed = cur.rowcount
            conn.commit()
            return fixed
        finally:
            conn.close()


def clean_stored_text():
    """SMA-694: run the crawl-time text cleaning over rows stored before
    it existed (raw-HTML titles, entity-laden and boilerplate summaries).
    Runs at startup; idempotent, so repeat runs are no-ops. Returns the
    number of rows rewritten."""
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute("SELECT id, title, summary FROM headlines").fetchall()
            changed = 0
            for row in rows:
                title = clean_title(row["title"] or "")
                summary = clean_summary(row["summary"] or "", title=title)
                if title != row["title"] or summary != (row["summary"] or ""):
                    conn.execute(
                        "UPDATE headlines SET title = ?, summary = ? WHERE id = ?",
                        (title, summary, row["id"]),
                    )
                    changed += 1
            conn.commit()
            return changed
        finally:
            conn.close()


def upsert_headline(continent, region, country, title, summary, url, source, published_at,
                    image_url=None, categories=None, feed_url=None):
    fetched = utcnow_iso()
    published_at = _sanitize_published_at(published_at, fetched)
    # SMA-695: normalize the URL (utm_*/fragment stripped) so re-posts of
    # the same story with fresh tracking strings hit UNIQUE(url, country),
    # and skip stories whose normalized title already appeared in this
    # country within 48h (re-posted live blogs, daily roundups).
    url = normalize_url(url)
    title_norm = normalize_title(title)
    cutoff_48h = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
    with _lock:
        conn = _connect()
        try:
            if image_url:
                # SMA-1051: a story stored before its feed carried an image
                # (or before image capture existed) gains it on re-crawl.
                # Runs before the dupe check, which returns early for
                # exactly these re-crawled stories.
                conn.execute(
                    "UPDATE headlines SET image_url = ?"
                    " WHERE url = ? AND country = ? AND image_url IS NULL",
                    (image_url, url, country),
                )
            if categories:
                # SMA-1054: same backfill for feed categories, so stories
                # stored before category capture get scored on re-crawl.
                conn.execute(
                    "UPDATE headlines SET categories = ?"
                    " WHERE url = ? AND country = ? AND categories IS NULL",
                    (categories, url, country),
                )
            if feed_url:
                # SMA-1054: stamp (or re-stamp, after a feed URL change) the
                # feed a stored story is still being served by. Same source
                # only: UNIQUE(url, country) keeps the first source's row.
                conn.execute(
                    "UPDATE headlines SET feed_url = ?"
                    " WHERE url = ? AND country = ? AND source = ?"
                    " AND (feed_url IS NULL OR feed_url != ?)",
                    (feed_url, url, country, source, feed_url),
                )
            if title_norm:
                dupe = conn.execute(
                    "SELECT 1 FROM headlines WHERE country = ? AND title_norm = ?"
                    " AND fetched_at >= ? LIMIT 1",
                    (country, title_norm, cutoff_48h),
                ).fetchone()
                if dupe:
                    conn.commit()
                    return False
            cur = conn.execute(
                """INSERT OR IGNORE INTO headlines
                   (continent, region, title, summary, url, source, published_at, fetched_at, country, title_norm, image_url,
                    categories, feed_url)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (continent, region, title, summary, url, source, published_at, fetched, country, title_norm,
                 image_url, categories, feed_url),
            )
            conn.commit()
            return cur.rowcount > 0  # SMA-1072: True = a new story was stored
        finally:
            conn.close()


def get_headline_by_id(headline_id):
    """One stored headline (incl. image_url) for /story/<id> (SMA-1051), or
    None when the id is unknown or was pruned. No freshness filter: a
    shared link should keep working while the row exists."""
    with _lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT id, continent, region, country, title, summary, url, source,"
                " published_at, fetched_at, image_url FROM headlines WHERE id = ?",
                (headline_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def purge_unknown_continents(valid_slugs):
    """Delete headlines whose continent slug is not in the current taxonomy.

    Guards against stale rows from retired taxonomy versions (e.g. the
    pre-hierarchy 'latin-america' slug left behind by the SMA-360 rebuild):
    without this, /api/status keeps reporting dead continents. Returns the
    number of rows deleted.
    """
    valid = list(valid_slugs)
    with _lock:
        conn = _connect()
        try:
            if not valid:
                return 0
            placeholders = ",".join("?" for _ in valid)
            cur = conn.execute(
                f"DELETE FROM headlines WHERE continent NOT IN ({placeholders})",
                valid,
            )
            deleted = cur.rowcount
            conn.commit()
            return deleted
        finally:
            conn.close()


def purge_unconfigured_sources(configured, previous=()):
    """SMA-1054: delete headlines whose source is no longer configured for
    their country, so a sources.yaml change takes effect on the next
    startup/crawl instead of after the old rows age out of the 72h pool.

    `configured` is config.configured_sources() (country -> {source name ->
    feed URLs}). A row goes when its country has no sources, its source
    name is not configured for that country (the same name may still serve
    other countries -- those rows stay), or its feed_url is set and is not
    one of that source's configured feeds for the country (feed URL
    changed). Rows with feed_url NULL predate the column and are kept,
    except for `previous` -- (country, source name) pairs with a
    `previous_url:` whose new feed was just crawled: their NULL rows were
    not re-stamped by that crawl, so they came from the old feed. Returns rows deleted.
    """
    if not configured:
        return 0  # never wipe the table on an empty/broken config
    legacy = set(previous)
    with _lock:
        conn = _connect()
        try:
            doomed = []
            for row in conn.execute(
                    "SELECT id, country, source, feed_url FROM headlines"):
                feeds = configured.get(row["country"], {}).get(row["source"])
                if feeds is None:
                    doomed.append(row["id"])
                elif row["feed_url"] is None:
                    if (row["country"], row["source"]) in legacy:
                        doomed.append(row["id"])
                elif row["feed_url"] not in feeds:
                    doomed.append(row["id"])
            for i in range(0, len(doomed), 500):
                chunk = doomed[i:i + 500]
                conn.execute(
                    "DELETE FROM headlines WHERE id IN ({})".format(
                        ",".join("?" for _ in chunk)), chunk)
            conn.commit()
            return len(doomed)
        finally:
            conn.close()


def prune_country(country, keep=MAX_PER_COUNTRY):
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                """DELETE FROM headlines WHERE country = ? AND id NOT IN (
                       SELECT id FROM headlines WHERE country = ?
                       ORDER BY fetched_at DESC, id DESC LIMIT ?
                   )""",
                (country, country, keep),
            )
            conn.commit()
        finally:
            conn.close()


# --- Freshness (SMA-692) -----------------------------------------------------
# Nothing enforces staleness today except prune_country's 100-row cap, so a
# dead feed's last items stay on its country page forever (Bangladesh was
# serving July 2022 stories in Oct 2026; Belgium's newest was Jun 2025).
# A story is servable when its effective date COALESCE(published_at,
# fetched_at) is within FRESH_HOURS — or, per-country fallback, within
# FALLBACK_DAYS when the country has nothing fresher (keeps slow-publishing
# countries on the map without letting genuinely dead feeds linger).
FRESH_HOURS = 72
FALLBACK_DAYS = 7


def _fresh_cutoffs():
    now = datetime.now(timezone.utc)
    return (
        (now - timedelta(hours=FRESH_HOURS)).isoformat(),
        (now - timedelta(days=FALLBACK_DAYS)).isoformat(),
    )


_FRESH_PREDICATE = (
    "(COALESCE(published_at, fetched_at) >= ?"
    " OR (COALESCE(published_at, fetched_at) >= ?"
    "     AND NOT EXISTS (SELECT 1 FROM headlines f2"
    "                     WHERE f2.country = headlines.country"
    "                     AND COALESCE(f2.published_at, f2.fetched_at) >= ?)))"
)


def _mix_panel(pool, limit, per_country_cap=None):
    """SMA-695: turn a recency-ordered pool into a panel that reads like a
    local front page instead of one feed's firehose.

    - Duplicate normalized titles are dropped (newest occurrence wins) —
      a title never appears twice in one panel, not even via backfill.
    - Region/continent panels cap each country (rows beyond the cap are
      deferred and only backfill if the panel would otherwise be short).
    - Sources are interleaved round-robin (each source's stories stay in
      recency order; buckets cycle in first-appearance order, so the
      pool's newest story stays first). A source at the ~40% soft cap
      yields while another under-cap source still has stories — dominance
      survives only when the alternatives literally run out.

    SMA-1054: the pool now arrives score-ordered (ranking.rank) rather
    than recency-ordered — every rule above holds with "best" in place of
    "newest". Opinion pieces (ranking.is_opinion) are held out of the main
    selection and backfill last, after country-capped rows, so they never
    take a top slot but a thin pool still fills the panel.
    """
    seen_titles = set()
    rows, country_deferred, opinion_deferred = [], [], []
    per_country_seen = {}
    for row in pool:
        norm = row.get("title_norm") or normalize_title(row.get("title") or "")
        if norm and norm in seen_titles:
            continue
        if norm:
            seen_titles.add(norm)
        if per_country_cap is not None:
            c = row.get("country")
            per_country_seen[c] = per_country_seen.get(c, 0) + 1
            if per_country_seen[c] > per_country_cap:
                country_deferred.append(row)
                continue
        if ranking.is_opinion(row):
            opinion_deferred.append(row)
            continue
        rows.append(row)

    buckets, order = {}, []
    for row in rows:
        s = row.get("source")
        if s not in buckets:
            buckets[s] = []
            order.append(s)
        buckets[s].append(row)

    source_cap = max(1, math.ceil(limit * 0.4))
    counts = {s: 0 for s in order}
    picked = []

    def other_has_room(skip):
        return any(
            buckets[s] and counts[s] < source_cap
            for s in order if s != skip
        )

    while len(picked) < limit:
        progressed = False
        for s in order:
            if len(picked) >= limit:
                break
            if not buckets[s]:
                continue
            if counts[s] >= source_cap and other_has_room(s):
                continue  # dominant source yields while alternatives last
            picked.append(buckets[s].pop(0))
            counts[s] += 1
            progressed = True
        if not progressed:
            break
    for row in country_deferred + opinion_deferred:
        if len(picked) >= limit:
            break
        picked.append(row)
    return picked[:limit]


def get_headlines(level, key, limit=10):
    """level: 'continent' | 'region' | 'country'. Fresh stories only
    (SMA-692 — see _FRESH_PREDICATE), source-mixed (SMA-695). The recency
    pool is re-ordered by ranking.score (SMA-1054: recency decay + feed
    category adjustments) before mixing. SMA-1054 PR C: near-duplicate
    stories from several feeds collapse to one representative per country,
    and stories corroborated by 2+ distinct sources get a score boost
    (app/corroboration.py)."""
    if level not in ("continent", "region", "country"):
        raise ValueError("bad level")
    cut_fresh, cut_fallback = _fresh_cutoffs()
    pool_limit = _pool_limit(limit)
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT id, continent, region, country, title, summary, url, source,"
                " published_at, fetched_at, title_norm, categories FROM headlines WHERE {} = ?"
                " AND {}"
                " ORDER BY COALESCE(published_at, fetched_at) DESC, id DESC LIMIT ?".format(
                    level, _FRESH_PREDICATE
                ),
                (key, cut_fresh, cut_fallback, cut_fresh, pool_limit),
            )
            pool = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
    per_country_cap = None if level == "country" else max(2, limit // 3)
    return _rank_panel(pool, limit, per_country_cap=per_country_cap)


def _pool_limit(limit):
    """Recency pool size a panel of `limit` stories is ranked from."""
    return max(limit * 10, 60)


def _rank_panel(pool, limit, per_country_cap=None, now=None):
    """Recency-ordered pool -> ranked, source-mixed panel (SMA-1054):
    corroboration merge/boost + ranking.score, then _mix_panel. Internal
    ranking fields are stripped from the returned rows. Shared by the
    story panels and /llms-full.txt (SMA-1061) so both rank identically."""
    mixed = _mix_panel(corroboration.corroborate(pool, now), limit,
                       per_country_cap=per_country_cap)
    for row in mixed:
        row.pop("title_norm", None)  # internal dedupe key, not API surface
        row.pop("categories", None)  # internal ranking input
    return mixed


def get_top_headlines(limit=15):
    """Most recent headlines across all continents (world view).

    SMA-607: a plain global recency sort lets one feed's fresh crawl batch
    fill the whole world panel (live check 2026-10-14: 11/15 Sri Lanka, all
    one source). Select from a larger recent pool with per-country (<=3) and
    per-source (<=4) caps, preserving recency order, then backfill by recency
    if the caps leave the list short.

    SMA-668: those caps still let the staggered crawl's freshest feeds fill
    the list — live check 2026-10-22: 15 stories from just 5 countries /
    5 sources (3 each). Tighten to per-country <=2, per-source <=2 and add
    per-continent <=5, so the world list spans >=8 countries and >=4
    continents; recency backfill still guarantees a full list.

    SMA-693: undated items (published_at NULL) must rank below every dated
    item — previously the COALESCE fell back to fetched_at, so a just-fetched
    undated story outranked genuinely newer dated stories and took top
    slots (live check 2026-10-22: 4 of the top 15 had published_at null).

    SMA-692: the world list is strictly fresh — no per-country fallback
    here; a week-old story never belongs in "Top stories right now".

    SMA-695: duplicate normalized titles are dropped, and non-Latin-script
    titles are deferred to the backfill so the list opens in a script most
    visitors can read; they still fill the list when Latin-script stories
    run short.

    SMA-1054: within the dated and undated groups the pool is ordered by
    ranking.score instead of raw recency, and opinion pieces are deferred
    to the backfill like non-Latin titles (non-opinion backfill first).
    PR C: corroboration boost + near-duplicate merge (per country) within
    each group, as in get_headlines.
    """
    pool_limit = max(limit * 20, 100)
    cut_fresh, _ = _fresh_cutoffs()
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT id, continent, region, country, title, summary, url, source,"
                " published_at, fetched_at, categories FROM headlines"
                " WHERE COALESCE(published_at, fetched_at) >= ?"
                " ORDER BY (published_at IS NULL) ASC,"
                " COALESCE(published_at, fetched_at) DESC, id DESC LIMIT ?",
                (cut_fresh, pool_limit),
            )
            pool = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
    now = datetime.now(timezone.utc)
    pool = (corroboration.corroborate([r for r in pool if r.get("published_at")], now)
            + corroboration.corroborate([r for r in pool if not r.get("published_at")], now))
    for row in pool:
        row["_opinion"] = ranking.is_opinion(row)
        row.pop("categories", None)  # internal ranking input
    picked, deferred = [], []
    per_country, per_source, per_continent = {}, {}, {}
    seen_titles = set()
    for row in pool:
        norm = normalize_title(row.get("title") or "")
        if norm and norm in seen_titles:
            continue  # duplicate title never appears twice
        if row["_opinion"] or is_non_latin(row.get("title") or ""):
            deferred.append(row)
            continue
        c, s = row.get("country"), row.get("source")
        cont = row.get("continent")
        if (
            per_country.get(c, 0) < 2
            and per_source.get(s, 0) < 2
            and per_continent.get(cont, 0) < 5
        ):
            picked.append(row)
            if norm:
                seen_titles.add(norm)
            per_country[c] = per_country.get(c, 0) + 1
            per_source[s] = per_source.get(s, 0) + 1
            per_continent[cont] = per_continent.get(cont, 0) + 1
            if len(picked) >= limit:
                break
        else:
            deferred.append(row)
    deferred.sort(key=lambda r: r["_opinion"])  # stable: opinion backfills last
    for row in deferred:
        if len(picked) >= limit:
            break
        norm = normalize_title(row.get("title") or "")
        if norm and norm in seen_titles:
            continue
        if norm:
            seen_titles.add(norm)
        picked.append(row)
    for row in picked:
        row.pop("_opinion", None)
    return picked


def get_headlines_by_country(limit_per_country=3):
    """ADMIN name -> up to `limit_per_country` top headlines (SMA-810).

    One query over the same freshness window as get_headlines (SMA-692),
    grouped in code — feeds /llms-full.txt so AI assistants get citable
    per-country story content, not just links. Countries with no fresh
    stories are absent from the result (the caller lists them as empty).

    SMA-1061: each country's group is ranked exactly like its country page
    (get_headlines level='country'): the same recency pool size, then
    _rank_panel — opinion deferral, category boosts, recency decay and
    corroboration/near-duplicate merging — instead of pure recency.
    """
    cut_fresh, cut_fallback = _fresh_cutoffs()
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT id, continent, region, country, title, summary, url, source,"
                " published_at, fetched_at, title_norm, categories FROM headlines WHERE "
                + _FRESH_PREDICATE
                + " ORDER BY country ASC,"
                " COALESCE(published_at, fetched_at) DESC, id DESC",
                (cut_fresh, cut_fallback, cut_fresh),
            )
            rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
    pool_limit = _pool_limit(limit_per_country)
    pools = {}
    for row in rows:
        items = pools.setdefault(row.get("country") or "", [])
        if len(items) < pool_limit:
            items.append(row)
    now = datetime.now(timezone.utc)
    return {
        country: _rank_panel(pool, limit_per_country, now=now)
        for country, pool in pools.items()
    }


def get_status():
    """Per-continent headline counts and latest fetch timestamps, plus totals."""
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                """SELECT continent, COUNT(*) AS count, MAX(fetched_at) AS last_fetched
                   FROM headlines GROUP BY continent"""
            )
            continents = {
                r["continent"]: {"count": r["count"], "last_fetched": r["last_fetched"]}
                for r in cur.fetchall()
            }
            cur = conn.execute(
                "SELECT COUNT(*) AS count, MAX(fetched_at) AS last_fetched FROM headlines"
            )
            total = cur.fetchone()
            return {
                "continents": continents,
                "total_count": total["count"],
                "last_fetched": total["last_fetched"],
            }
        finally:
            conn.close()


_NEAR_PREFIX_MIN = 4  # SMA-893: shortest prefix tried for an unmatched word


def _search_stem(w):
    """SMA-893: light plural folding so 'accidents' finds 'accident' and
    'industries' finds 'industry'/'industrial' (substring match does the
    rest). Leaves -ss/-us/-is words ('crisis', 'virus') alone."""
    if len(w) >= 6 and w.endswith("ies"):
        return w[:-3]
    if len(w) >= 5 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def _like_clause(w):
    esc = w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return (
        "(LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(summary) LIKE ? ESCAPE '\\')",
        ["%" + esc + "%", "%" + esc + "%"],
    )


def _fresh_search_rows(clauses, params, joiner, limit=None):
    cut_fresh, cut_fallback = _fresh_cutoffs()
    sql = (
        "SELECT continent, region, country, title, summary, url, source,"
        " published_at, fetched_at FROM headlines WHERE "
        + _FRESH_PREDICATE
        + " AND ("
        + joiner.join(clauses)
        + ") ORDER BY (published_at IS NULL) ASC,"
          " COALESCE(published_at, fetched_at) DESC, id DESC"
        + (" LIMIT ?" if limit else "")
    )
    args = [cut_fresh, cut_fallback, cut_fresh, *params] + ([limit] if limit else [])
    with _lock:
        conn = _connect()
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()


def search_headlines(query, limit=8):
    """SMA-691: topic search over fresh headlines. Every query word (>=2
    chars, max 5) must appear in the title or summary (LIKE on ~14k rows
    is milliseconds; FTS5 would need a shadow table + triggers for the
    same result set). Freshness follows the same predicate as panels.

    SMA-893: when no headline holds every word, fall back to nearest
    matches (marked match="near") instead of an empty list: rows holding
    any word, ranked by how many words they hold, then by how rare those
    words are; a word with no hits at all is retried as its longest
    prefix that has some ('solarvest' -> 'solar')."""
    words = [_search_stem(w) for w in (query or "").lower().split() if len(w) >= 2][:5]
    if not words:
        return []
    clauses, params = [], []
    for w in words:
        c, p = _like_clause(w)
        clauses.append(c)
        params.extend(p)
    exact = _fresh_search_rows(clauses, params, " AND ", limit)
    if exact:
        return exact
    return _near_headlines(words, limit)


def _near_headlines(words, limit):
    # 2-char words ('us', 'uk') are substrings of almost every headline;
    # they only help in the exact (AND) tier.
    words = list(dict.fromkeys(w for w in words if len(w) >= 3))
    if not words:
        return []
    voc = _search_vocab()
    # Each word becomes the substrings a row must hold to count for it.
    resolved = [_resolve_word(w, voc) for w in words]
    groups = [g for g, _ in resolved if g]
    if not groups:
        return []
    clauses, params = [], []
    for g in groups:
        cs = []
        for pat in g:
            c, p = _like_clause(pat)
            cs.append(c)
            params.extend(p)
        clauses.append("(" + " AND ".join(cs) + ")")
    pool = _fresh_search_rows(clauses, params, " OR ")
    hays = [((r.get("title") or "") + "\n" + (r.get("summary") or "")).lower()
            for r in pool]
    hits = []  # per word: set of pool indexes holding all its substrings
    for g in groups:
        found = {i for i, h in enumerate(hays) if all(pat in h for pat in g)}
        if found:
            hits.append(found)
    if not hits:
        return []
    scored = []
    for i in set().union(*hits):
        held = [s for s in hits if i in s]
        # i is the pool's SQL recency order, so it breaks score ties.
        scored.append((-len(held), -sum(1.0 / len(s) for s in held), i))
    scored.sort()
    extra = {"match": "near"}
    if any(fixed for _, fixed in resolved) and all(
            pat in voc["freq"] for g in groups for pat in g):
        # SMA-917: "did you mean" — the query the near tier actually ran,
        # offered only when it is made of whole words.
        extra["suggest"] = " ".join(" ".join(g) for g, _ in resolved if g)
    return [dict(pool[i], **extra) for _, _, i in scored[:limit]]


# --- Typo tolerance (SMA-917) ----------------------------------------------
# Prefix retries ('solarvest' -> 'solar') cannot repair a letter missing
# inside a word ('fctory') or two words typed without a space
# ('factoryfire', 'factoryvfire'). A word with no fresh hit at all is
# repaired against the fresh-headline vocabulary: split into two words,
# or corrected to the closest word by edit distance (<= 1, <= 2 from 8
# letters; swapping two neighbouring letters counts as one edit). The
# vocabulary is built only on this fallback path and cached until
# headlines change; a bigram index keeps each lookup to milliseconds.
# The exact tier stays plain LIKE.

_VOCAB_TTL = 600  # seconds; also bounds drift of the freshness window
_vocab_cache = {"key": None, "at": 0.0, "voc": None}


def _search_vocab():
    with _lock:
        conn = _connect()
        try:
            n, top = conn.execute("SELECT COUNT(*), MAX(id) FROM headlines").fetchone()
        finally:
            conn.close()
    key = (DB_PATH, n, top)
    now = time.monotonic()
    c = _vocab_cache
    if c["key"] == key and now - c["at"] < _VOCAB_TTL:
        return c["voc"]
    cut_fresh, cut_fallback = _fresh_cutoffs()
    with _lock:
        conn = _connect()
        try:
            # LOWER() in SQL, as the LIKE tiers do, so a fix found here
            # matches the same rows there.
            hays = [r[0] for r in conn.execute(
                "SELECT LOWER(title) || '\n' || LOWER(COALESCE(summary, ''))"
                " FROM headlines WHERE " + _FRESH_PREDICATE,
                (cut_fresh, cut_fallback, cut_fresh))]
        finally:
            conn.close()
    freq = {}
    for h in hays:
        for t in set(_WORD_RE.findall(h)):
            freq[t] = freq.get(t, 0) + 1
    tokens = list(freq)
    bigrams = {}
    for i, t in enumerate(tokens):
        for b in {t[j:j + 2] for j in range(len(t) - 1)}:
            bigrams.setdefault(b, []).append(i)
    voc = {"hays": hays, "blob": "\n".join(hays), "freq": freq,
           "tokens": tokens, "bigrams": bigrams}
    c.update(key=key, at=now, voc=voc)
    return voc


_WORD_RE = re.compile(r"[^\W\d_]{3,}")


def _resolve_word(w, voc):
    """Substrings a row must hold to count for word w, and whether they
    are a typo repair (SMA-917) rather than w itself or its prefix."""
    blob = voc["blob"]
    if w in blob:
        return [w], False
    prefix = next((w[:n] for n in range(len(w) - 1, _NEAR_PREFIX_MIN - 1, -1)
                   if w[:n] in blob), None)
    if not w.isalpha() or len(w) < _NEAR_PREFIX_MIN:
        return ([prefix] if prefix else []), False
    # Two words without a space, maybe with one stray key between
    # ('factoryfire', 'factoryvfire'): split before trusting a prefix.
    fix = _split_word(w, voc, 4)
    if fix:
        return fix, True
    # A prefix missing only a couple of trailing letters is the user's
    # word ('solarve' -> 'solar'); prefer it to an edit-distance guess.
    if prefix and len(prefix) >= len(w) - 2:
        return [prefix], False
    # Short words may be a mistyped fragment of a longer word, as typed
    # mid-word ('fcto' -> 'facto'ry).
    t = _closest_word(w, voc, prefixes=len(w) <= 5)
    if t:
        return [t], True
    # Riskier splits: a 3-letter part ('carbomb'), or a typo in one part
    # ('fctoryfire'). They come after the single-word fix, which keeps
    # 'factroy' from reading as 'fact roy'.
    fix = _split_word(w, voc, 3) or _split_word(w, voc, 4, fuzzy=True)
    if fix:
        return fix, True
    return ([prefix] if prefix else []), False


def _split_word(w, voc, m, fuzzy=False):
    """w read as two fresh words (parts >= m letters, one stray key
    allowed between them), the pair that shares the most stories."""
    freq, hays = voc["freq"], voc["hays"]
    best = None
    for gap in (0, 1):
        # A stray key needs longer parts: 'solar' + 'est' out of
        # 'solarvest' is noise, not a reading of it.
        n = max(m, 4) if gap else m
        for i in range(n, len(w) - n - gap + 1):
            a, b = w[:i], w[i + gap:]
            if fuzzy:
                # One side may hold a typo; the other must be a real word.
                if a in freq and b not in freq and len(b) >= _NEAR_PREFIX_MIN:
                    b = _closest_word(b, voc)
                elif b in freq and a not in freq and len(a) >= _NEAR_PREFIX_MIN:
                    a = _closest_word(a, voc)
                else:
                    continue
                if not a or not b:
                    continue
            elif a not in freq or b not in freq:
                continue
            # Both must start a word in the same story: 'vest' inside
            # 'investment' does not make 'solarvest' = 'solar vest'.
            ra = re.compile(r"\b" + re.escape(a))
            rb = re.compile(r"\b" + re.escape(b))
            both = sum(1 for h in hays if a in h and b in h
                       and ra.search(h) and rb.search(h))
            if both and (best is None or both > best[0]):
                best = (both, [a, b])
        if best:
            return best[1]
    return None


def _closest_word(w, voc, prefixes=False):
    """Most frequent fresh word within edit distance k of w (k = 1, or 2
    from 8 letters); with prefixes, word starts are candidates too.
    Ties prefer keeping w's first letter, which typos rarely hit."""
    k = 2 if len(w) >= 8 else 1
    tokens, freq = voc["tokens"], voc["freq"]
    grams = {w[j:j + 2] for j in range(len(w) - 1)}
    shared = {}
    for g in grams:
        for i in voc["bigrams"].get(g, ()):
            shared[i] = shared.get(i, 0) + 1
    # Each edit breaks at most three of w's bigrams (a swap: 'ct|tr|ro'
    # of 'factroy' are all missing from 'factory').
    need = max(1, len(grams) - 3 * k)
    found = {}  # candidate -> [(distance, first letter changed), frequency]
    for i, n in shared.items():
        if n < need:
            continue
        t = tokens[i]
        cands = (t,) if abs(len(t) - len(w)) <= k else ()
        if prefixes and len(t) > len(w):
            cands += (t[:len(w)], t[:len(w) + 1])
        for c in cands:
            d = _edit_distance(w, c, k)
            if d <= k:
                found.setdefault(c, [(d, c[0] != w[0]), 0])[1] += freq[t]
                break
    if not found:
        return None
    # Nearest first; among equals, the most common word.
    return min(found, key=lambda c: (found[c][0], -found[c][1], c))


def _edit_distance(a, b, k):
    """Edit distance counting a swap of two neighbours as one edit
    ('factroy'), giving up (k + 1) once it must exceed k."""
    if abs(len(a) - len(b)) > k:
        return k + 1
    prev2, prev = None, list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            d = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                d = min(d, prev2[j - 2] + 1)
            cur.append(d)
        if min(cur) > k:
            return k + 1
        prev2, prev = prev, cur
    return prev[-1]


def get_country_counts():
    """ADMIN name -> fresh story count (SMA-692: only stories inside the
    freshness window count, so countries whose feeds died drop off the map
    — markers render only when stories > 0 — and out of the sitemap)."""
    cut_fresh, cut_fallback = _fresh_cutoffs()
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT country, COUNT(*) AS count FROM headlines"
                " WHERE country != '' AND " + _FRESH_PREDICATE +
                " GROUP BY country",
                (cut_fresh, cut_fallback, cut_fresh),
            )
            return {r["country"]: r["count"] for r in cur.fetchall()}
        finally:
            conn.close()


def get_country_lastmod():
    """ADMIN name -> newest headline timestamp, COALESCE(published_at,
    fetched_at) (SMA-1062: per-page sitemap <lastmod>). Every row counts;
    for any country with fresh stories the max is a fresh row anyway."""
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT country, MAX(COALESCE(published_at, fetched_at)) AS latest"
                " FROM headlines WHERE country != '' GROUP BY country"
            )
            return {r["country"]: r["latest"] for r in cur.fetchall() if r["latest"]}
        finally:
            conn.close()


def get_recent_by_country(hours=48, limit=1000):
    """Newest headline per country published (or, undated, fetched) within
    the last `hours`, newest first, at most `limit` countries (SMA-1072:
    /sitemap-news.xml). Relies on SQLite's bare-column rule: with MAX() the
    other selected columns come from the row holding the max."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT id, country, title, source,"
                " MAX(COALESCE(published_at, fetched_at)) AS ts"
                " FROM headlines WHERE country != ''"
                " AND COALESCE(published_at, fetched_at) >= ?"
                " GROUP BY country ORDER BY ts DESC LIMIT ?",
                (cutoff, limit),
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()


# --- Failed story searches (SMA-714) ---------------------------------------
# Note: the server sees every story-search query, including ones that matched
# a place client-side, so this aggregate is a superset of GA's
# search_no_results dead ends — the GA count stays the dead-end denominator,
# this table supplies the actual terms.

def record_failed_search(query):
    """Count one empty story-search result, keyed by normalized query."""
    q = " ".join((query or "").lower().split())[:40]
    if not q:
        return
    now = utcnow_iso()
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                """INSERT INTO failed_searches (query, count, first_seen, last_seen)
                   VALUES (?, 1, ?, ?)
                   ON CONFLICT(query) DO UPDATE SET
                       count = count + 1, last_seen = excluded.last_seen""",
                (q, now, now),
            )
            conn.commit()
        finally:
            conn.close()


# SMA-956: entries with no recurrence inside this window drop out of the
# readout, so a term fixed by search changes (or simply no longer typed)
# stops masking new failures. Rows stay in the table; a recurrence makes
# the term visible again with its lifetime count.
FAILED_SEARCH_WINDOW = timedelta(hours=48)


def get_failed_searches(limit=20, now=None):
    """Top failed story-search terms by count, for the /api/status readout.
    Only terms seen within FAILED_SEARCH_WINDOW are listed."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - FAILED_SEARCH_WINDOW).isoformat()
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                """SELECT query, count, last_seen FROM failed_searches
                   WHERE last_seen >= ?
                   ORDER BY count DESC, last_seen DESC LIMIT ?""",
                (cutoff, limit),
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()


# --- Headline translations (SMA-829) ----------------------------------------

def title_hash(title):
    return hashlib.sha1((title or "").encode("utf-8")).hexdigest()


def get_translations(hashes, lang):
    """title_hash -> (translated, source_lang) for the cached subset."""
    hashes = list(set(hashes))
    if not hashes:
        return {}
    with _lock:
        conn = _connect()
        try:
            marks = ",".join("?" * len(hashes))
            cur = conn.execute(
                "SELECT title_hash, translated, source_lang FROM headline_translations"
                " WHERE lang = ? AND title_hash IN ({})".format(marks),
                [lang, *hashes],
            )
            return {r["title_hash"]: (r["translated"], r["source_lang"]) for r in cur}
        finally:
            conn.close()


def get_translations_by_url(urls, lang):
    """SMA-862: normalized story URL -> [(title_norm, translated,
    source_lang)] cached for lang, newest first. The caller decides which
    (if any) is close enough to the current title to reuse."""
    urls = [u for u in set(urls) if u]
    if not urls:
        return {}
    with _lock:
        conn = _connect()
        try:
            marks = ",".join("?" * len(urls))
            cur = conn.execute(
                "SELECT story_url, title_norm, translated, source_lang"
                " FROM headline_translations"
                " WHERE lang = ? AND story_url IN ({})"
                " ORDER BY created_at DESC".format(marks),
                [lang, *urls],
            )
            out = {}
            for r in cur:
                out.setdefault(r["story_url"], []).append(
                    (r["title_norm"] or "", r["translated"], r["source_lang"]))
            return out
        finally:
            conn.close()


def get_known_source_langs(hashes):
    """SMA-862: title_hash -> source language already detected for that
    exact title while translating it into ANY language. Lets a title known
    to be, e.g., English skip the provider for English readers."""
    hashes = list(set(hashes))
    if not hashes:
        return {}
    with _lock:
        conn = _connect()
        try:
            marks = ",".join("?" * len(hashes))
            cur = conn.execute(
                "SELECT title_hash, source_lang FROM headline_translations"
                " WHERE source_lang IS NOT NULL AND source_lang != ''"
                " AND title_hash IN ({})".format(marks),
                hashes,
            )
            return {r["title_hash"]: r["source_lang"] for r in cur}
        finally:
            conn.close()


def put_translations(rows, lang):
    """rows: [(title_hash, translated, source_lang, story_url, title_norm)].
    First write wins. story_url/title_norm may be None (no URL known)."""
    if not rows:
        return
    now = utcnow_iso()
    with _lock:
        conn = _connect()
        try:
            conn.executemany(
                "INSERT OR IGNORE INTO headline_translations"
                " (title_hash, lang, translated, source_lang, created_at,"
                "  story_url, title_norm)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(h, lang, t, s, now, u, n) for h, t, s, u, n in rows],
            )
            conn.commit()
        finally:
            conn.close()


def get_source_languages(sources):
    """source name -> (lang, agree) for outlets with a detected language."""
    sources = [s for s in set(sources) if s]
    if not sources:
        return {}
    with _lock:
        conn = _connect()
        try:
            marks = ",".join("?" * len(sources))
            cur = conn.execute(
                "SELECT source, lang, agree FROM source_languages"
                " WHERE source IN ({})".format(marks),
                sources,
            )
            return {r["source"]: (r["lang"], r["agree"]) for r in cur}
        finally:
            conn.close()


def record_source_languages(detections):
    """detections: [(source, detected_lang)]. A run of agreeing detections
    builds confidence; a disagreeing one resets it — seeded rows included
    (SMA-950: the reset also clears `seeded`, so a wrong seed is corrected
    by runtime detection and the next startup's seeding leaves it alone)."""
    detections = [(s, l) for s, l in detections if s and l]
    if not detections:
        return
    with _lock:
        conn = _connect()
        try:
            for source, lang in detections:
                conn.execute(
                    """INSERT INTO source_languages (source, lang, agree)
                       VALUES (?, ?, 1)
                       ON CONFLICT(source) DO UPDATE SET
                           agree = CASE WHEN source_languages.lang = excluded.lang
                                        THEN source_languages.agree + 1 ELSE 1 END,
                           seeded = CASE WHEN source_languages.lang = excluded.lang
                                         THEN source_languages.seeded ELSE 0 END,
                           lang = excluded.lang""",
                    (source, lang),
                )
            conn.commit()
        finally:
            conn.close()


def seed_source_languages(seeds, confidence):
    """SMA-950: seeds is {source: lang} from sources.yaml. Writes each seed
    at `confidence` agreements (marked seeded) so the memoised-outlet skip
    applies before any detection. Idempotent, and runtime learning wins:
      - no row, or a seeded row          -> the seed (agree never inflated
                                            past max(agree, confidence))
      - learned row, same lang           -> agree raised to confidence
      - learned row, different lang      -> untouched (runtime evidence,
                                            including a corrected seed)
    Seeded rows whose source no longer declares a lang are dropped, so
    removing a wrong `lang:` is never sticky. Returns rows written."""
    seeds = {s: l for s, l in seeds.items() if s and l}
    with _lock:
        conn = _connect()
        try:
            n = 0
            for source, lang in seeds.items():
                n += conn.execute(
                    """INSERT INTO source_languages (source, lang, agree, seeded)
                       VALUES (?, ?, ?, 1)
                       ON CONFLICT(source) DO UPDATE SET
                           agree = CASE WHEN source_languages.lang = excluded.lang
                                        THEN MAX(source_languages.agree, excluded.agree)
                                        ELSE excluded.agree END,
                           lang = excluded.lang,
                           seeded = 1
                       WHERE source_languages.seeded = 1
                          OR source_languages.lang = excluded.lang""",
                    (source, lang, confidence),
                ).rowcount
            stale = [r["source"] for r in conn.execute(
                "SELECT source FROM source_languages WHERE seeded = 1")
                if r["source"] not in seeds]
            conn.executemany("DELETE FROM source_languages WHERE source = ?",
                             [(s,) for s in stale])
            conn.commit()
            return n
        finally:
            conn.close()


def get_translation_usage(month):
    with _lock:
        conn = _connect()
        try:
            r = conn.execute(
                "SELECT chars, calls FROM translation_usage WHERE month = ?", (month,)
            ).fetchone()
            return {"month": month, "chars": r["chars"] if r else 0,
                    "calls": r["calls"] if r else 0}
        finally:
            conn.close()


def add_translation_usage(month, chars):
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                """INSERT INTO translation_usage (month, chars, calls) VALUES (?, ?, 1)
                   ON CONFLICT(month) DO UPDATE SET
                       chars = chars + excluded.chars, calls = calls + 1""",
                (month, chars),
            )
            conn.commit()
        finally:
            conn.close()


# SMA-862: cached translations are kept for this long, then evicted by age.
# Never tied to headline pruning. A year is far beyond the freshness window
# (FRESH_HOURS / FALLBACK_DAYS), so a live story is never evicted while it
# is being served; at ~200 bytes a row the cache stays a few MB even at
# tens of thousands of translations.
TRANSLATION_CACHE_TTL_DAYS = 365


def prune_translations(ttl_days=TRANSLATION_CACHE_TTL_DAYS):
    """Evict cached translations older than ttl_days (by created_at).
    Deliberately independent of the headlines table: a pruned headline's
    translation stays cached so a re-surfacing story costs nothing.
    Returns rows deleted."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=ttl_days)).isoformat()
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "DELETE FROM headline_translations WHERE created_at < ?", (cutoff,)
            )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()


def _migrate_translations(conn):
    """SMA-862: add story_url/title_norm to pre-existing caches and backfill
    them from headlines still stored (matched by title hash). Rows whose
    headline is already gone keep working through the title-hash key."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(headline_translations)")}
    if "story_url" not in cols:
        conn.execute("ALTER TABLE headline_translations ADD COLUMN story_url TEXT")
    if "title_norm" not in cols:
        conn.execute("ALTER TABLE headline_translations ADD COLUMN title_norm TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_translations_url "
        "ON headline_translations(story_url, lang)"
    )
    # SMA-950: seeded outlet languages (see seed_source_languages).
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(source_languages)")}
    if "seeded" not in cols:
        conn.execute("ALTER TABLE source_languages"
                     " ADD COLUMN seeded INTEGER NOT NULL DEFAULT 0")
    missing = {
        r["title_hash"] for r in conn.execute(
            "SELECT DISTINCT title_hash FROM headline_translations"
            " WHERE story_url IS NULL"
        )
    }
    if not missing:
        return
    found = {}
    for r in conn.execute("SELECT title, url FROM headlines ORDER BY fetched_at DESC"):
        h = title_hash(r["title"])
        if h in missing and h not in found:
            found[h] = (r["url"], normalize_title(r["title"] or ""))
    conn.executemany(
        "UPDATE headline_translations SET story_url = ?, title_norm = ?"
        " WHERE title_hash = ? AND story_url IS NULL",
        [(u, n, h) for h, (u, n) in found.items()],
    )


# --- Feed health (SMA-692) ---------------------------------------------------

def _migrate_feed_health(conn):
    """SMA-1007: per-feed count of undated items (no usable pubDate), so
    /api/status can tell undated feeds from feeds with genuinely old items.
    Pre-existing rows stay NULL until their next crawl."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(feed_health)")}
    if "undated_item_count" not in cols:
        conn.execute("ALTER TABLE feed_health ADD COLUMN undated_item_count INTEGER")


def record_feed_health(url, name, ok, item_count, newest_entry_at, error,
                       undated_count=None):
    """Upsert one feed's health row after a crawl attempt."""
    now = utcnow_iso()
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                """INSERT INTO feed_health
                       (url, name, last_attempt, last_success, last_item_count,
                        newest_entry_at, last_error, undated_item_count)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(url) DO UPDATE SET
                       name = excluded.name,
                       last_attempt = excluded.last_attempt,
                       last_success = CASE WHEN excluded.last_success IS NOT NULL
                                           THEN excluded.last_success
                                           ELSE feed_health.last_success END,
                       last_item_count = excluded.last_item_count,
                       newest_entry_at = excluded.newest_entry_at,
                       last_error = excluded.last_error,
                       undated_item_count = excluded.undated_item_count""",
                (url, name, now, now if ok else None, item_count,
                 newest_entry_at, error, undated_count),
            )
            conn.commit()
        finally:
            conn.close()


def prune_feed_health(valid_urls):
    """SMA-713: drop health rows for feeds no longer in sources.yaml —
    removed feeds otherwise linger in /api/status forever, inflating the
    total and masking the real health ratio. Returns rows deleted."""
    urls = list(valid_urls)
    with _lock:
        conn = _connect()
        try:
            if urls:
                placeholders = ",".join("?" for _ in urls)
                cur = conn.execute(
                    f"DELETE FROM feed_health WHERE url NOT IN ({placeholders})",
                    urls,
                )
            else:
                cur = conn.execute("DELETE FROM feed_health")
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()


def get_feed_health():
    """All recorded feed-health rows, worst first (never-succeeded, then
    oldest newest-entry), so /api/status surfaces problems at the top."""
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "SELECT url, name, last_attempt, last_success, last_item_count,"
                " newest_entry_at, last_error, undated_item_count FROM feed_health"
                " ORDER BY (last_success IS NULL) DESC, newest_entry_at ASC"
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
