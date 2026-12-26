"""Configuration: source taxonomy (continent > region > country > feeds),
paths, environment knobs. The taxonomy lives in app/sources.yaml."""
import json
import os

import yaml

APP_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(APP_DIR)
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(PROJECT_ROOT, "data"))

SOURCES_PATH = os.path.join(APP_DIR, "sources.yaml")
GEOJSON_PATH = os.path.join(APP_DIR, "static", "data", "countries-110m.geojson")


def _load_taxonomy():
    with open(SOURCES_PATH, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data.get("continents", [])


CONTINENTS = _load_taxonomy()

# ADMIN name -> {continent, region, country} for quick lookup.
_COUNTRY_INDEX = {}
# Feed URL -> {name, url, subscribers: [{continent, region, country, source_name}]}
# plus any FEED_FETCH_OPTIONS set on the source.
_FEED_INDEX = {}
# Per-source keys in sources.yaml that change how the crawler fetches a feed:
#   user_agent: str   -- replaces the default User-Agent for this feed only
#   stdlib_tls: true  -- fetch with Python's default SSL context instead of
#                        urllib3's (some Cloudflare zones block urllib3's TLS
#                        handshake but accept the stdlib one)
#   timeout: int      -- read timeout in seconds, for slow-but-working feeds
#   attempts: int     -- fetch attempts before giving up (default 2)
#   retry_delay: int  -- seconds between attempts (default 3); SMA-984: set it
#                        past the DNS TTL for hosts that round-robin between a
#                        reachable and an unreachable IP, so a retry re-resolves
FEED_FETCH_OPTIONS = ("user_agent", "stdlib_tls", "timeout", "attempts", "retry_delay")
# SMA-1042: optional per-source `cadence:` (only "weekly" so far) — how often
# the outlet publishes. Copied onto the feed index entry so /api/status can
# tell a weekly's normal between-issue quiet from a frozen feed.
FEED_CADENCE_KEY = "cadence"
# SMA-950: optional per-source `lang:` (an i18n.LANGUAGES code) — the
# outlet's publishing language, seeded into db.source_languages at startup
# so same-language readers skip the translation provider from day one.
# Source name -> lang; a name is seeded only when every source sharing it
# declares the same lang (headlines are keyed by source name, not URL).
SOURCE_LANGS = {}
# SMA-1054: optional per-source `previous_url:` -- the feed URL this source
# was crawled from before its `url:` changed. Headlines stored before the
# feed_url column existed have no origin; for a source with previous_url
# they are presumed to come from the old feed and purged once the new feed
# has been crawled (db.purge_unconfigured_sources). Rows stored since carry
# their feed_url, so later URL changes need no key. Safe to delete the key
# once the old rows are gone.
FEED_PREVIOUS_URL_KEY = "previous_url"


def _build_indexes():
    langs = {}  # source name -> set of declared langs (None = undeclared)
    for cont in CONTINENTS:
        for region in cont.get("regions", []):
            for country in region.get("countries", []):
                name = country["name"]
                _COUNTRY_INDEX[name] = {
                    "continent": cont["slug"],
                    "region": region["slug"],
                    "country": name,
                }
                for src in country.get("sources", []) or []:
                    langs.setdefault(src["name"], set()).add(src.get("lang"))
                    url = src["url"]
                    entry = _FEED_INDEX.setdefault(url, {"name": src["name"], "url": url, "subscribers": []})
                    # SMA-937: optional per-feed fetch overrides for publishers
                    # whose edge rejects the crawler's default client (see
                    # crawler._fetch). Absent keys keep the defaults.
                    for key in FEED_FETCH_OPTIONS:
                        if key in src:
                            entry[key] = src[key]
                    if FEED_CADENCE_KEY in src:
                        entry[FEED_CADENCE_KEY] = src[FEED_CADENCE_KEY]
                    sub = {
                        "continent": cont["slug"],
                        "region": region["slug"],
                        "country": name,
                        "source_name": src["name"],
                    }
                    if FEED_PREVIOUS_URL_KEY in src:
                        sub[FEED_PREVIOUS_URL_KEY] = src[FEED_PREVIOUS_URL_KEY]
                    entry["subscribers"].append(sub)
    for name, declared in langs.items():
        if len(declared) == 1 and None not in declared:
            SOURCE_LANGS[name] = declared.pop()


_build_indexes()


def country_location(admin):
    """ADMIN -> (continent_slug, region_slug) or None."""
    return _COUNTRY_INDEX.get(admin)


def iter_countries():
    """Yield (continent, region, country_dict) for every country."""
    for cont in CONTINENTS:
        for region in cont.get("regions", []):
            for country in region.get("countries", []):
                yield cont, region, country


def iter_feeds():
    """Yield each unique feed once: {name, url, subscribers}."""
    return list(_FEED_INDEX.values())


def configured_sources():
    """SMA-1054: country -> {source name -> set of configured feed URLs},
    from the current feed index. A source name can serve several countries
    (and a country several feeds under one name), so membership is always
    checked per country."""
    out = {}
    for feed in iter_feeds():
        for sub in feed["subscribers"]:
            out.setdefault(sub["country"], {}).setdefault(
                sub["source_name"], set()).add(feed["url"])
    return out


def country_count():
    return len(_COUNTRY_INDEX)


def feed_count():
    return len(_FEED_INDEX)


# --- Map positions -----------------------------------------------------------
# Country positions come from the vendored Natural Earth GeoJSON (LABEL_X/Y,
# falling back to the feature centroid). Region positions are the mean of
# their countries' positions; continents keep hand-picked coordinates.

def _load_positions():
    positions = {}
    try:
        with open(GEOJSON_PATH, encoding="utf-8") as f:
            gj = json.load(f)
    except OSError:
        return positions
    for feat in gj.get("features", []):
        props = feat.get("properties", {})
        admin = props.get("ADMIN")
        if not admin:
            continue
        lon, lat = props.get("LABEL_X"), props.get("LABEL_Y")
        if not isinstance(lon, (int, float)) or not isinstance(lat, (int, float)):
            try:
                # crude centroid: average of first ring's coordinates
                ring = feat["geometry"]["coordinates"][0]
                if feat["geometry"]["type"] == "MultiPolygon":
                    ring = feat["geometry"]["coordinates"][0][0]
                xs = [p[0] for p in ring]
                ys = [p[1] for p in ring]
                lon, lat = sum(xs) / len(xs), sum(ys) / len(ys)
            except Exception:
                continue
        positions[admin] = (lon, lat)
    return positions


_POSITIONS = _load_positions()


def country_pos(admin):
    return _POSITIONS.get(admin)


def region_pos(region_countries):
    pts = [_POSITIONS[c["name"]] for c in region_countries if c["name"] in _POSITIONS]
    if not pts:
        return None
    return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))


# --- Misc --------------------------------------------------------------------

# Crawl anchor time (UTC), repeated every 6 hours (SMA-576).
# 13:00 UTC = 06:00 PDT / 09:00 EDT, then 19:00, 01:00, 07:00 UTC.
CRAWL_HOUR_UTC = int(os.environ.get("CRAWL_HOUR_UTC", "13"))
CRAWL_MINUTE_UTC = int(os.environ.get("CRAWL_MINUTE_UTC", "0"))
REQUEST_TIMEOUT = int(os.environ.get("REQUEST_TIMEOUT", "20"))
USER_AGENT = os.environ.get(
    "USER_AGENT", "GlobalNewsMap/1.0 (world news map aggregator)"
)

# Google Analytics 4 measurement ID, e.g. "G-XXXXXXXXXX".
# When empty, no analytics snippet is injected and the page stays fully self-contained.
GA_MEASUREMENT_ID = os.environ.get("GA_MEASUREMENT_ID", "").strip()

# SMA-829: visitor-language UI + lazy headline translation. DEFAULT OFF —
# with the flag off the site renders exactly as before (English UI,
# original-language headlines) and no translation provider is ever called.
# All translation spend sits behind this flag (see app/i18n.py).
TRANSLATION_ENABLED = os.environ.get("TRANSLATION_ENABLED", "").strip().lower() in (
    "1", "true", "yes", "on",
)
# "azure" (recommended, cheapest), "google", or "dev" (offline stub for
# local testing only — never spends, prefixes "[<lang>] ").
TRANSLATION_PROVIDER = os.environ.get("TRANSLATION_PROVIDER", "azure").strip().lower()
AZURE_TRANSLATOR_KEY = os.environ.get("AZURE_TRANSLATOR_KEY", "").strip()
AZURE_TRANSLATOR_REGION = os.environ.get("AZURE_TRANSLATOR_REGION", "").strip()
GOOGLE_TRANSLATE_API_KEY = os.environ.get("GOOGLE_TRANSLATE_API_KEY", "").strip()
# Hard spend ceiling: characters sent to the provider per calendar month
# (UTC). Once reached, untranslated headlines are served in the original
# language until the month rolls over. SMA-987: 1M, approved Dec 25, 2026
# for the Google provider production runs — the first 500K chars/month are
# free, then ~$20/1M, so the cap costs ~$10/mo at most.
TRANSLATION_MONTHLY_CHAR_BUDGET = int(
    os.environ.get("TRANSLATION_MONTHLY_CHAR_BUDGET", "1000000")
)
# SMA-926: crawlers exhausted the December budget in 2 days. Daily pacing
# caps each UTC day at (budget left at the start of the day) / (days left
# in the month), so no single day can eat the month. Search-engine
# indexers (Googlebot etc.) may spend only this share of a day's
# allowance, leaving the rest for human visitors. Other bots never reach
# the provider (see i18n.client_class).
TRANSLATION_DAILY_PACING = os.environ.get("TRANSLATION_DAILY_PACING", "1").strip().lower() in (
    "1", "true", "yes", "on",
)
TRANSLATION_INDEXER_DAILY_SHARE = float(
    os.environ.get("TRANSLATION_INDEXER_DAILY_SHARE", "0.5")
)
