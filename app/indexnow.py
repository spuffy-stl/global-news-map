"""IndexNow ping after each crawl (SMA-1072).

After a crawl stores new headlines, tell IndexNow-enabled search engines
(Bing, Yandex, Seznam, Naver, ...; one POST reaches all of them) which pages
changed: /, /top, /world-in-5 and the pages of countries that gained stories.
The key is public by design — engines verify ownership by fetching
https://globalnewsmap.net/<KEY>.txt, served by app.main.

Off unless INDEXNOW_ENABLED is set (production only, see deploy/deploy.sh),
so tests and local runs never reach the network. One POST per crawl, a
short timeout, and every failure is logged and swallowed — a ping can never
break or slow a crawl meaningfully. Only public page URLs are sent.
"""
import logging
import os
import re

import requests

log = logging.getLogger("global-news-map.indexnow")

KEY = "500463192546d078996bf94b65b21c08"
HOST = "globalnewsmap.net"
SITE_URL = "https://" + HOST
ENDPOINT = "https://api.indexnow.org/indexnow"
TIMEOUT_S = 10
MAX_COUNTRY_URLS = 200  # well under the 10,000-URL limit; > the 141 countries
FIXED_PATHS = ("/", "/top", "/world-in-5")


def enabled():
    return os.environ.get("INDEXNOW_ENABLED", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _slug(admin):
    # Same rule as app.main.country_slug (kept local to avoid a circular import).
    return re.sub(r"[^a-z0-9]+", "-", admin.lower()).strip("-")


def build_payload(changed_countries):
    """IndexNow JSON body: the fixed pages plus one URL per changed country
    (sorted, deduped, capped at MAX_COUNTRY_URLS)."""
    slugs = sorted({_slug(c) for c in changed_countries if c and _slug(c)})
    urls = [SITE_URL + p for p in FIXED_PATHS]
    urls += [f"{SITE_URL}/country/{s}" for s in slugs[:MAX_COUNTRY_URLS]]
    return {
        "host": HOST,
        "key": KEY,
        "keyLocation": f"{SITE_URL}/{KEY}.txt",
        "urlList": urls,
    }


def ping(changed_countries, post=None):
    """POST the changed URLs once. Returns the HTTP status, or None when
    disabled, when nothing changed, or on any error. Never raises."""
    if not enabled():
        return None
    changed = [c for c in changed_countries or () if c]
    if not changed:
        return None  # no new stories this crawl -> nothing to announce
    try:
        payload = build_payload(changed)
        resp = (post or requests.post)(
            ENDPOINT, json=payload, timeout=TIMEOUT_S,
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        status = resp.status_code
        if status in (200, 202):
            log.info("indexnow: pinged %d urls (HTTP %d)", len(payload["urlList"]), status)
        else:
            log.warning("indexnow: HTTP %d for %d urls", status, len(payload["urlList"]))
        return status
    except Exception as exc:
        log.warning("indexnow ping failed: %s", str(exc)[:200])
        return None
