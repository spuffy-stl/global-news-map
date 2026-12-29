"""Polite RSS crawler: fetches top headlines per country from local sources.

- Sources come from app/sources.yaml (continent > region > country > feeds).
- Each unique feed URL is fetched once per run, then attributed to every
  subscribed country.
- Proper User-Agent, request timeouts, 1s pause between feeds.
- Browser-like Accept / Accept-Language headers (SMA-702 option 1): some
  publishers/CDNs 403 feeds that send only a bare User-Agent; a full
  header set is the cheap first attempt before any proxy work.
- Per-feed error handling: one dead feed can never kill a run.
"""
import logging
import re
import ssl
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import feedparser
import requests
from requests.adapters import HTTPAdapter

from . import config, db
from .ranking import entry_categories
from .textclean import clean_summary, clean_title

log = logging.getLogger("global-news-map.crawler")

_session = requests.Session()
_session.headers.update({
    "User-Agent": config.USER_AGENT,
    # SMA-702 option 1: a bare UA-only request gets 403s from several
    # publishers/CDNs that block datacenter IPs; a full browser-like
    # header set is the cheap first attempt at passing their filters.
    "Accept": "application/rss+xml, application/xml, text/xml, */*; q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://globalnewsmap.net/",
})


class _StdlibTLSAdapter(HTTPAdapter):
    """HTTPS with ssl.create_default_context() instead of urllib3's context.

    SMA-937: khaleejtimes.com's Cloudflare zone 403s urllib3's TLS handshake
    from the prod VM on every attempt, yet returns 200 to curl and to Python's
    stdlib client with identical headers and IP.
    """

    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = ssl.create_default_context()
        return super().init_poolmanager(*args, **kwargs)


_stdlib_tls_session = requests.Session()
_stdlib_tls_session.headers.update(_session.headers)
_stdlib_tls_session.mount("https://", _StdlibTLSAdapter())


def _fetch(feed):
    # One retry with a short backoff: transient network/proxy failures are
    # common across 234 feeds (observed with a Cloudflare-fronted feed that
    # succeeded on retry), and a single failed attempt leaves a country empty
    # until the next crawl (twice daily).
    # SMA-937: per-feed overrides from sources.yaml (config.FEED_FETCH_OPTIONS).
    url = feed["url"]
    session = _stdlib_tls_session if feed.get("stdlib_tls") else _session
    headers = {"User-Agent": feed["user_agent"]} if feed.get("user_agent") else None
    timeout = feed.get("timeout") or config.REQUEST_TIMEOUT
    # SMA-984: per-feed attempts / retry_delay (see config.FEED_FETCH_OPTIONS).
    attempts = max(1, int(feed.get("attempts") or 2))
    retry_delay = feed.get("retry_delay") or 3
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            resp = session.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            return resp.content
        except Exception as exc:
            last_exc = exc
            if attempt < attempts:
                time.sleep(retry_delay)
    raise last_exc


def _published_iso(entry):
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        try:
            return datetime(*parsed[:6], tzinfo=timezone.utc).isoformat()
        except Exception:
            return None
    return None


MAX_IMAGE_URL_LEN = 1000
_IMG_SRC_RE = re.compile(r"""<img\b[^>]*?\bsrc\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def _valid_image_url(candidate, base):
    """Absolute http(s) image URL or None (SMA-1051). Relative URLs resolve
    against the story link; data:, javascript:, empty and oversized values
    are rejected."""
    if not candidate or not isinstance(candidate, str):
        return None
    candidate = candidate.strip()
    if not candidate or candidate.lower().startswith("data:"):
        return None
    try:
        absolute = urljoin(base or "", candidate)
        parsed = urlparse(absolute)
    except Exception:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if len(absolute) > MAX_IMAGE_URL_LEN:
        return None
    return absolute


def _is_image_type(mime):
    return not mime or str(mime).lower().startswith("image/")


def _entry_image(entry, link):
    """Story image from a feed entry (SMA-1051), in priority order:
    media:content, media:thumbnail, image enclosures / entry.image, then the
    first <img src> in the raw summary/description HTML. Feed data only —
    article pages are never fetched. Never raises."""
    try:
        candidates = []
        for m in entry.get("media_content") or []:
            if _is_image_type(m.get("type")) and m.get("medium", "image") == "image":
                candidates.append(m.get("url"))
        for m in entry.get("media_thumbnail") or []:
            candidates.append(m.get("url"))
        for l in entry.get("links") or []:
            if l.get("rel") == "enclosure" and str(l.get("type") or "").lower().startswith("image/"):
                candidates.append(l.get("href"))
        for e in entry.get("enclosures") or []:
            if str(e.get("type") or "").lower().startswith("image/"):
                candidates.append(e.get("href") or e.get("url"))
        image = entry.get("image")
        if isinstance(image, dict):
            candidates.append(image.get("href") or image.get("url"))
        elif isinstance(image, str):
            candidates.append(image)
        for field in ("summary", "description"):
            m = _IMG_SRC_RE.search(entry.get(field) or "")
            if m:
                candidates.append(m.group(1))
        for c in candidates:
            url = _valid_image_url(c, link)
            if url:
                return url
    except Exception:
        log.debug("image extraction failed for %s", link, exc_info=True)
    return None


def crawl_feed(feed):
    """Fetch and parse one feed. Returns (items, error): error is None on a
    usable fetch, else a short string. Never raises. (SMA-692: the error
    used to be swallowed, leaving feed health invisible.)"""
    try:
        raw = _fetch(feed)
    except Exception as exc:
        log.warning("feed fetch failed: %s (%s): %s", feed["name"], feed["url"], exc)
        return [], "fetch: {}".format(str(exc)[:120])
    try:
        parsed = feedparser.parse(raw)
    except Exception as exc:
        log.warning("feed parse failed: %s: %s", feed["name"], exc)
        return [], "parse: {}".format(str(exc)[:120])
    if getattr(parsed, "bozo", False) and not parsed.entries:
        log.warning("feed bozo with no entries: %s", feed["name"])
        return [], "unparseable feed"
    items = []
    for entry in parsed.entries[:25]:
        # SMA-694: clean titles too — previously only summaries were
        # cleaned, which is how raw <a href> HTML reached the site.
        title = clean_title(entry.get("title") or "")
        link = (entry.get("link") or "").strip()
        if not title or not link:
            continue
        # SMA-1051: image first — clean_summary strips the <img> tags.
        image_url = _entry_image(entry, link)
        summary = clean_summary(
            entry.get("summary") or entry.get("description") or "", title=title
        )
        items.append(
            {
                "title": title,
                "summary": summary,
                "url": link,
                "published_at": _published_iso(entry),
                "image_url": image_url,
                # SMA-1054: feed section tags drive headline scoring.
                "categories": entry_categories(entry),
            }
        )
    time.sleep(1)  # be polite to publishers
    return items, None


def crawl_all(continents=None, changed=None):
    """Crawl every unique feed, attribute items to subscribed countries.

    SMA-632: `continents` (an iterable of continent slugs) restricts the
    crawl to feeds whose subscribers belong to those continents, so the
    scheduler can stagger one continent per hour instead of bursting all
    six at once. No feed in sources.yaml serves more than one continent
    (verified 2026-10-19: 0 of 235 feeds are multi-continent), so a
    filtered crawl fetches each feed exactly as often as a full crawl —
    same total load, phases only.

    SMA-1072: `changed`, when given (a set), receives the ADMIN name of
    every country that stored at least one new story in this crawl.
    """
    wanted = set(continents) if continents else None
    feeds = config.iter_feeds()
    if wanted is not None:
        feeds = [
            f for f in feeds
            if any(s["continent"] in wanted for s in f["subscribers"])
        ]
    log.info("starting crawl of %d unique feeds (continents=%s)",
             len(feeds), sorted(wanted) if wanted else "all")
    counts = {}
    touched = set()
    previous = set()  # SMA-1054: (country, source) whose new feed was crawled
    for feed in feeds:
        items, error = crawl_feed(feed)
        # SMA-692: record per-feed health (last success, item count, newest
        # entry date) so dead/stale feeds are visible in /api/status instead
        # of silently leaving countries stale.
        newest = max(
            (i["published_at"] for i in items if i.get("published_at")),
            default=None,
        )
        if error is None and not items:
            error = "no usable entries"
        try:
            db.record_feed_health(
                url=feed["url"], name=feed["name"],
                ok=error is None, item_count=len(items),
                newest_entry_at=newest, error=error,
                # SMA-1007: items with no usable pubDate, so /api/status can
                # tell undated feeds from feeds with genuinely old items.
                undated_count=sum(1 for i in items if not i.get("published_at")),
            )
        except Exception:
            log.exception("feed health record failed for %s", feed["url"])
        subs = feed["subscribers"]
        if wanted is not None:
            subs = [s for s in subs if s["continent"] in wanted]
        for sub in subs:
            for item in items:
                stored = db.upsert_headline(
                    continent=sub["continent"],
                    region=sub["region"],
                    country=sub["country"],
                    title=item["title"],
                    summary=item["summary"],
                    url=item["url"],
                    source=sub["source_name"],
                    published_at=item["published_at"],
                    image_url=item.get("image_url"),
                    categories=item.get("categories"),
                    feed_url=feed["url"],
                )
                if stored and changed is not None:
                    changed.add(sub["country"])
            if error is None and sub.get(config.FEED_PREVIOUS_URL_KEY):
                previous.add((sub["country"], sub["source_name"]))
            key = (sub["continent"], sub["country"])
            counts[key] = counts.get(key, 0) + len(items)
            touched.add(sub["country"])
        log.info("feed %-28s subscribers %2d items %d",
                 feed["name"], len(feed["subscribers"]), len(items))
    # SMA-713: prune health rows for feeds removed from sources.yaml.
    # Uses the FULL configured URL set — a staggered (continent-filtered)
    # crawl must not delete rows for feeds it simply didn't visit.
    try:
        pruned = db.prune_feed_health({f["url"] for f in config.iter_feeds()})
        if pruned:
            log.info("pruned %d stale feed-health rows", pruned)
    except Exception:
        log.exception("feed health prune failed")
    # SMA-1054: drop rows from sources (or feed URLs) removed from
    # sources.yaml. Uses the FULL configured map, like the health prune.
    try:
        removed = db.purge_unconfigured_sources(config.configured_sources(), previous)
        if removed:
            log.info("purged %d headlines from unconfigured sources/feeds", removed)
    except Exception:
        log.exception("unconfigured-source purge failed")
    for country in touched:
        db.prune_country(country)
    if config.TRANSLATION_ENABLED:
        # SMA-862: age-only eviction (TRANSLATION_CACHE_TTL_DAYS). Pruned
        # headlines keep their translations so re-surfacing stories are free.
        try:
            dropped = db.prune_translations()
            if dropped:
                log.info("evicted %d cached translations past the %d-day TTL",
                         dropped, db.TRANSLATION_CACHE_TTL_DAYS)
        except Exception:
            log.exception("translation cache prune failed")
    purged = db.purge_unknown_continents({c["slug"] for c in config.CONTINENTS})
    if purged:
        log.info("purged %d headlines with retired continent slugs", purged)
    log.info("crawl finished: %d countries touched", len(touched))
    return counts


# Backwards-compatible alias (old scheduler entry point).
def crawl_all_regions():
    return crawl_all()
