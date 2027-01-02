"""FastAPI app: serves the map UI and the headlines JSON API."""
import html
import json
import logging
import os
import re
import threading
import time
import zlib
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import config, crawler, db, i18n, indexnow, sessions

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("global-news-map")

scheduler = AsyncIOScheduler(timezone="UTC")

CONTINENT_SLUGS = {c["slug"] for c in config.CONTINENTS}


def country_slug(admin):
    """URL slug for a country ADMIN name. Mirrored client-side by countrySlug()
    in app.js — keep the two in sync."""
    return re.sub(r"[^a-z0-9]+", "-", admin.lower()).strip("-")


# slug -> country dict, built once at import (slugs verified unique across the
# 141-country taxonomy).
_SLUG_TO_COUNTRY = {}
# slug -> (continent_dict, region_dict) for breadcrumb/prev-next nav (SMA-505).
_SLUG_TO_PLACE = {}
for _cont, _region, _country in config.iter_countries():
    _slug = country_slug(_country["name"])
    _SLUG_TO_COUNTRY[_slug] = _country
    _SLUG_TO_PLACE[_slug] = (_cont, _region)

# region slug -> (continent_dict, region_dict), built once at import (slugs
# verified unique across the 22-region taxonomy; SMA-511).
_SLUG_TO_REGION = {}
for _cont in config.CONTINENTS:
    for _region in _cont.get("regions", []):
        assert _region["slug"] not in _SLUG_TO_REGION, _region["slug"]
        _SLUG_TO_REGION[_region["slug"]] = (_cont, _region)


def _country_label(country):
    return country.get("label") or country["name"]


def _country_nav(slug):
    """Server-rendered breadcrumb + prev/next pager for /country/<slug> (SMA-505).

    The client-side breadcrumb is made of <button>s, so it is invisible to
    crawlers and useless to a visitor who lands directly on the page. These
    real <a> links give organic landings an onward path (within the same
    region) and give crawlers internal links between the 141 country pages.

    SMA-791: also renders a same-region neighbor strip — every other country
    in the region with fresh stories — so a deep landing (e.g. from an AI
    assistant) has a discovery surface instead of a single-page dead end.
    Neighbors use the SMA-692 coverage rule (fresh-story count > 0), so
    zero-coverage countries are never linked.
    """
    cont, region = _SLUG_TO_PLACE[slug]
    siblings = region["countries"]
    idx = next(i for i, c in enumerate(siblings) if country_slug(c["name"]) == slug)
    country = siblings[idx]
    prev_c = siblings[idx - 1] if idx > 0 else None
    next_c = siblings[idx + 1] if idx < len(siblings) - 1 else None

    def country_link(c, rel_text):
        c_slug = country_slug(c["name"])
        return (
            f'<a class="crumb" href="/country/{c_slug}" rel="{rel_text}">'
            f"{html.escape(rel_text.title(), quote=True)} · {html.escape(_country_label(c))}</a>"
        )

    pager = ""
    if prev_c or next_c:
        parts = []
        if prev_c:
            parts.append(country_link(prev_c, "prev"))
        parts.append(f'<span class="crumb current">{html.escape(_country_label(country))}</span>')
        if next_c:
            parts.append(country_link(next_c, "next"))
        pager = (
            '<span class="pager" aria-label="More countries in this region">'
            + '<span class="crumb-sep">|</span>'.join(parts)
            + "</span>"
        )
    # SMA-791: same-region neighbor strip (excludes this country and any
    # zero-coverage country, per the SMA-692 fresh-story rule).
    # SMA-1048: the strip is a labelled group ("More news nearby", with a
    # visible label wired via aria-labelledby) that ends with a link to the
    # region page. It stays in the nav rather than moving into the summary:
    # the nav survives the client's first panel refetch, so JS visitors keep
    # the discovery links too, and there is only one neighbor list on the page.
    neighbors = ""
    try:
        counts = db.get_country_counts()
    except Exception:
        counts = {}
    region_name = html.escape(region["name"])
    neighbor_links = [
        f'<a class="crumb" href="/country/{country_slug(c["name"])}">'
        f"{html.escape(_country_label(c))}</a>"
        for c in siblings
        if country_slug(c["name"]) != slug
        and counts.get(c["name"], 0) > 0
    ]
    if neighbor_links:
        region_link = (
            f'<a class="crumb" href="/region/{region["slug"]}">'
            f"All {region_name} news →</a>"
        )
        neighbors = (
            '<div class="neighbors" role="group" aria-labelledby="nearby-label">'
            f'<span class="crumb current" id="nearby-label">More news nearby in {region_name}:</span> '
            + '<span class="crumb-sep">·</span>'.join(neighbor_links + [region_link])
            + "</div>"
        )
    # SMA-866: the region crumb is a real link to /region/<slug>. It was a
    # plain <span>, so region pages had almost no internal links (only the
    # neighbouring region's pager) — /region/caribbean ranked for
    # "caribbean news" with none of its 5 country pages linking to it.
    return (
        '<nav class="country-nav" aria-label="Country navigation">'
        '<span class="breadcrumb">'
        '<a class="crumb" href="/">🌐 World</a>'
        '<span class="crumb-sep">›</span>'
        f'<a class="crumb" href="/region/{region["slug"]}">{html.escape(region["name"])}</a>'
        '<span class="crumb-sep">›</span>'
        f'<span class="crumb current">{html.escape(_country_label(country))}</span>'
        "</span>"
        + pager
        + neighbors
        + "</nav>"
    )


def _story_card(it):
    title = html.escape(it.get("title") or "")
    url = html.escape(it.get("url") or "#", quote=True)
    source = html.escape(it.get("source") or "")
    admin = it.get("country") or ""
    # SMA-1068: the country is a real link to its page (internal linking
    # from /top), when it is a country on the map.
    if country_slug(admin) in _SLUG_TO_COUNTRY:
        country = (f'<a class="country" href="/country/{country_slug(admin)}">'
                   f"{html.escape(admin)}</a>")
    else:
        country = html.escape(admin)
    when = html.escape(it.get("published_at") or it.get("fetched_at") or "")
    summary = html.escape(it.get("summary") or "")
    summary_html = f'<p class="summary">{summary}</p>' if summary else ""
    return (
        f'<article class="story">\n'
        f'  <h2><a href="{url}" target="_blank" rel="noopener">{title}</a></h2>\n'
        f'  <div class="meta">{source} · {country} · {when}</div>\n'
        f"{summary_html}\n"
        f"</article>"
    )


def _rel_time(iso, lang=i18n.DEFAULT_LANG):
    """'3h ago' — mirror of relTime() in app.js for server-rendered cards."""
    if not iso:
        return ""
    try:
        t = datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return ""
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    s = max(0.0, (datetime.now(timezone.utc) - t).total_seconds())
    if s < 60:
        return i18n.t(lang, "just_now")
    if s < 3600:
        return i18n.t(lang, "m_ago", n=int(s // 60))
    if s < 86400:
        return i18n.t(lang, "h_ago", n=int(s // 3600))
    return i18n.t(lang, "d_ago", n=int(s // 86400))


def _orig_title_html(it, lang):
    """SMA-829: for a translated headline, the original title (always
    retrievable — shown under the translation, and as the link tooltip).
    Mirrored by origTitleHTML() in app.js."""
    return (
        f'<p class="orig-title" lang="{html.escape(it.get("title_lang") or "", quote=True)}">'
        f'<span class="orig-label">{html.escape(i18n.t(lang, "original"))}:</span> '
        f'{html.escape(it.get("title") or "")}</p>'
    )


def _panel_card(it, level, lang=i18n.DEFAULT_LANG):
    """Server-rendered twin of storyCard() in app.js (SMA-687): same
    structure and classes, so the panel's first paint (this markup, inside
    #stories) is visually identical to what renderStories() swaps in after
    the first fetch. level is 'world' | 'continent' | 'region' | 'country';
    the country label link is omitted on country pages (SMA-690 anatomy).
    SMA-829: a translated headline (title_translated, see i18n.localize)
    renders in the visitor's language with the original beneath it.
    SMA-1051: a per-story Share button sits inline in the CTA row."""
    translated = it.get("title_translated")
    title = html.escape(translated or it.get("title") or "")
    raw_url = it.get("url") or "#"
    url = html.escape(raw_url, quote=True)
    source = html.escape(it.get("source") or "")
    country = it.get("country") or ""
    when = _rel_time(it.get("published_at") or it.get("fetched_at"), lang)
    favicon = ""
    try:
        host = urlparse(raw_url).hostname or ""
        if host:
            host = host[4:] if host.startswith("www.") else host
            favicon = (
                '<img class="favicon" src="https://www.google.com/s2/favicons?domain='
                f'{html.escape(host, quote=True)}&sz=32" alt="" loading="lazy" '
                'onerror="this.remove()">'
            )
    except Exception:
        favicon = ""
    country_link = ""
    if level != "country" and country:
        country_link = (
            f'<a class="story-country" href="/country/{country_slug(country)}">'
            f"{html.escape(country)}</a>"
        )
    summary_html = ""
    if level == "country":
        summary_html = _summary_expander(it, lang)
    elif it.get("summary"):
        summary_html = f"<p>{html.escape(it.get('summary') or '')}</p>"
    cta = i18n.t(lang, "read_full_at", source=source) if source else i18n.t(lang, "read_full")
    title_attr = orig_html = ""
    if translated:
        title_attr = (
            f' title="{html.escape(i18n.t(lang, "original"), quote=True)}: '
            f'{html.escape(it.get("title") or "", quote=True)}"'
        )
        orig_html = _orig_title_html(it, lang)
    return (
        f'<article class="story" data-source="{html.escape(it.get("source") or "", quote=True)}">'
        f'<div class="meta">{country_link}'
        f'<span class="story-source">{source}</span>'
        f"<span>{when}</span></div>"
        f'<h3>{favicon}<a href="{url}" target="_blank" rel="noopener"{title_attr}>{title}</a></h3>'
        f"{orig_html}"
        f"{summary_html}"
        f'<div class="story-cta"><a href="{url}" target="_blank" rel="noopener">'
        f"{cta} →</a>{_share_button(it, lang)}</div>"
        "</article>"
    )


def _usable_summary(it):
    """SMA-1050: the card's summary text, or "" when there is nothing worth
    expanding — missing, whitespace-only, or just the headline repeated.
    Mirrored by usableSummary() in app.js."""
    summary = (it.get("summary") or "").strip()
    norm = lambda v: " ".join((v or "").split()).casefold()
    if not summary or norm(summary) in (norm(it.get("title")), norm(it.get("title_translated"))):
        return ""
    return summary


def _summary_expander(it, lang=i18n.DEFAULT_LANG):
    """SMA-1050: country-card "Summary" toggle + the collapsed summary it
    reveals in place. A real <button>, so the SMA-566 whole-card handler
    ignores the tap (no story open, no click_story); the delegated
    [data-expand-summary] handler in app.js toggles it and fires
    expand_summary. Mirrored by summaryExpanderHTML() in app.js. Empty when
    there is no usable summary — no empty expanders."""
    summary = _usable_summary(it)
    if not summary:
        return ""
    sid = it.get("id")
    rid = f"sum-{sid}" if sid is not None else "sum-u%08x" % zlib.crc32((it.get("url") or "").encode())
    attr = lambda v: html.escape(str(v or ""), quote=True)
    return (
        f'<button type="button" class="story-expand" data-expand-summary'
        f' aria-expanded="false" aria-controls="{attr(rid)}"'
        f' data-expand-country="{attr(it.get("country"))}">'
        f'<span class="story-expand-label">{html.escape(i18n.t(lang, "summary_toggle"))}</span>'
        '<span class="story-expand-chevron" aria-hidden="true"></span></button>'
        f'<p class="story-expand-body" id="{attr(rid)}" hidden>{html.escape(summary)}</p>'
    )


def _share_button(it, lang=i18n.DEFAULT_LANG):
    """SMA-1051: per-story Share pill for the card CTA row. Mirrored by
    shareButtonHTML() in app.js; the click handler builds /story/<id>.
    Empty when the row has no id (e.g. a caller that doesn't select it)."""
    sid = it.get("id")
    if sid is None:
        return ""
    attr = lambda v: html.escape(str(v or ""), quote=True)
    return (
        f'<button type="button" class="story-share" data-share-id="{attr(sid)}"'
        f' data-share-title="{attr(it.get("title"))}"'
        f' data-share-source="{attr(it.get("source"))}"'
        f' data-share-country="{attr(it.get("country"))}">'
        f'{html.escape(i18n.t(lang, "share"))}</button>'
    )


def run_crawl(continents=None):
    changed = set()
    try:
        crawler.crawl_all(continents=continents, changed=changed)
    except Exception:
        log.exception("crawl failed")
    # SMA-1072: one IndexNow ping per crawl for the pages that gained
    # stories. Off unless INDEXNOW_ENABLED; never raises.
    indexnow.ping(changed)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    sessions.init_db()  # SMA-816
    try:
        i18n.seed_source_languages()  # SMA-950
    except Exception:
        log.exception("outlet language seeding failed")
    # Purge rows from retired taxonomy versions (e.g. pre-hierarchy
    # 'latin-america' rows left by the SMA-360 rebuild) so /api/status
    # only reports live continents. crawl_all() repeats this after each crawl.
    purged = db.purge_unknown_continents(CONTINENT_SLUGS)
    if purged:
        log.info("startup purge removed %d headlines with retired continent slugs", purged)
    # SMA-1054: same for sources removed from sources.yaml (or rows from a
    # feed URL that changed), so a config deploy clears them from panels at
    # once instead of after the 72h pool ages them out. crawl_all() repeats it.
    try:
        removed = db.purge_unconfigured_sources(config.configured_sources())
        if removed:
            log.info("startup purge removed %d headlines from unconfigured sources", removed)
    except Exception:
        log.exception("unconfigured-source purge failed")
    # Every-6-hours crawl per continent, staggered by 1h across continents
    # (SMA-632, building on SMA-576): the burst schedule fetched all 6
    # continents within ~10 minutes, so the newest-region age in
    # /api/status aged to ~6h just before the next burst. Each continent
    # keeps its own every-6h cadence (same frequency, same total load —
    # phases only), offset by its index in config.CONTINENTS, so at any
    # moment the newest continent was fetched <1h ago (<2h gate met with
    # margin even if one job is delayed).
    continent_slugs = [c["slug"] for c in config.CONTINENTS]
    for offset, slug in enumerate(continent_slugs):
        crawl_hours = ",".join(
            str((config.CRAWL_HOUR_UTC + offset + 6 * i) % 24)
            for i in range(4)
        )
        scheduler.add_job(
            run_crawl, "cron", args=[[slug]],
            hour=crawl_hours, minute=config.CRAWL_MINUTE_UTC,
            id=f"every_6h_crawl_{slug}", replace_existing=True,
            max_instances=1,
        )
    # Crawl once on startup so the map has headlines immediately.
    scheduler.add_job(
        run_crawl, "date", run_date=datetime.now(timezone.utc),
        id="startup_crawl", replace_existing=True, max_instances=1,
    )
    scheduler.start()
    log.info(
        "scheduler started; staggered every-6-hours crawl per continent "
        "anchored at %02d:%02d UTC (SMA-632)",
        config.CRAWL_HOUR_UTC, config.CRAWL_MINUTE_UTC,
    )
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title="Global News Map", lifespan=lifespan)


class HeadAsGetMiddleware:
    """SMA-1036: FastAPI's @app.get routes accept GET only, so HEAD (uptime
    checks, link checkers, some crawlers) got 405 on every public page and
    API. Serve HEAD as the GET it mirrors — same status and headers, body
    dropped. POST-only routes still answer 405 (there is no GET to run).
    Handlers can tell via request.scope.get(HEAD_SCOPE_KEY) and skip
    side effects that only make sense for a real read."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "HEAD":
            return await self.app(scope, receive, send)

        async def send_without_body(message):
            if message["type"] == "http.response.body":
                message = {**message, "body": b""}
            await send(message)

        await self.app({**scope, "method": "GET", HEAD_SCOPE_KEY: True},
                       receive, send_without_body)


HEAD_SCOPE_KEY = "gnm.head_request"
app.add_middleware(HeadAsGetMiddleware)

# SMA-1057: edge caching for HTML. Pages were sent with no Cache-Control
# (Cloudflare: DYNAMIC, ~1s TTFB). Only HTML that is byte-identical for every
# visitor of a URL may be cached in a shared cache, because Cloudflare ignores
# Vary (except Accept-Encoding): one cached copy per URL is served to all.
# - /top, /world-in-5: fixed English, read nothing from the request -> public.
# - /, /country, /region, /story (_html): with translation on, the language
#   comes from the gnm_lang cookie, Accept-Language or CF-IPCountry on the
#   SAME URL. Any cached copy (English included) would be served to visitors
#   of every other language, so these stay out of shared caches ("private,
#   no-cache"); with translation off they are English for everyone -> public.
# 5 min at the edge + 10 min stale-while-revalidate is well inside the 6h
# crawl cadence. Never public: /api/* and any response carrying Set-Cookie
# (enforced by CachePolicyGuardMiddleware below).
HTML_CACHE_PUBLIC = "public, s-maxage=300, stale-while-revalidate=600"
HTML_CACHE_PRIVATE = "private, no-cache"


class CachePolicyGuardMiddleware:
    """SMA-1057: a public Cache-Control never leaves on /api/* or alongside
    Set-Cookie — such responses are downgraded to "private, no-store"."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        is_api = scope["path"].startswith("/api/")

        async def guarded_send(message):
            if message["type"] == "http.response.start":
                headers = message.get("headers", [])
                public = any(k.lower() == b"cache-control" and b"public" in v.lower()
                             for k, v in headers)
                if public and (is_api or any(k.lower() == b"set-cookie" for k, _ in headers)):
                    headers = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
                    headers.append((b"cache-control", b"private, no-store"))
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, guarded_send)


app.add_middleware(CachePolicyGuardMiddleware)

STATIC_DIR = os.path.join(config.APP_DIR, "static")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# SMA-753: feed/country counts come from app/sources.yaml (the source of
# truth), never hard-coded copy. index.html carries __FEED_COUNT__ /
# __COUNTRY_COUNT__ tokens, filled once at startup; editing sources.yaml
# alone updates every stated count (shell meta, SSR summaries, llms.txt).
FEED_COUNT = config.feed_count()
COUNTRY_COUNT = config.country_count()
REGION_COUNT = sum(len(c.get("regions", [])) for c in config.CONTINENTS)


def _fill_counts(text):
    return text.replace("__FEED_COUNT__", str(FEED_COUNT)).replace(
        "__COUNTRY_COUNT__", str(COUNTRY_COUNT)
    )


# SMA-1070: installability tags shared by every page head — the app shell
# (home, country, region; injected into INDEX_HTML below) and the standalone
# /top, /world-in-5 and /story pages. theme_color is the site's --bg.
THEME_COLOR = "#0b1220"
PWA_HEAD = (
    f'<meta name="theme-color" content="{THEME_COLOR}">\n'
    '<link rel="manifest" href="/manifest.webmanifest">\n'
    '<link rel="apple-touch-icon" href="/static/icons/apple-touch-icon.png">'
)
# SMA-1069: RSS autodiscovery for the worldwide feed.
FEED_LINK_GLOBAL = (
    '<link rel="alternate" type="application/rss+xml" '
    'title="Global News Map — top world headlines" href="/feed.xml">'
)

with open(os.path.join(STATIC_DIR, "index.html"), encoding="utf-8") as f:
    INDEX_HTML = _fill_counts(f.read()).replace(
        '<link rel="stylesheet" href="/static/style.css">',
        PWA_HEAD + '\n<link rel="stylesheet" href="/static/style.css">', 1)

# The shell's default meta description, exactly as filled into index.html —
# _app_page swaps it for the per-page description.
DEFAULT_DESCRIPTION = (
    f"Explore today's headlines from {FEED_COUNT} local news outlets across "
    f"{COUNTRY_COUNT} countries on a free interactive world news map. Updated every 6 hours."
)

# Cache-buster: version the app.js/style.css URLs from their mtimes at startup.
# FastAPI StaticFiles serves static assets with a 4h Cache-Control, so without
# versioned URLs browsers keep stale pre-deploy bundles (broke zoom on
# SMA-353, would break styling on SMA-354). Each deploy restarts the
# container -> new mtime -> new URL -> fresh fetch.
def _asset_version(name):
    return str(int(os.path.getmtime(os.path.join(STATIC_DIR, name))))

APP_JS_TAG = 'src="/static/app.js"'
APP_JS_TAG_VERSIONED = 'src="/static/app.js?v=' + _asset_version("app.js") + '"'
STYLE_TAG = 'href="/static/style.css"'
STYLE_TAG_VERSIONED = 'href="/static/style.css?v=' + _asset_version("style.css") + '"'

GA4_PLACEHOLDER = "<!--GA4-->"


def ga4_snippet(measurement_id):
    """Google tag (gtag.js) snippet. Only loaded when a measurement ID is set."""
    return (
        '<script async src="https://www.googletagmanager.com/gtag/js?id='
        + measurement_id
        + '"></script>\n'
        '<script>\n'
        "window.dataLayer = window.dataLayer || [];\n"
        "function gtag(){dataLayer.push(arguments);}\n"
        "gtag('js', new Date());\n"
        "gtag('config', '" + measurement_id + "');\n"
        "</script>"
    )


def _request_lang(request):
    """SMA-829: the visitor's language for this request (always "en" with
    translation off). Derived per request; never stored or logged."""
    return i18n.detect_lang(request.headers, request.cookies)


def _url_lang(request):
    """SMA-1071: a supported ?lang= on the URL (normalised), else None.
    Always None with translation off, so the parameter is inert there and
    every ?lang= URL canonicalises to the bare page."""
    if not config.TRANSLATION_ENABLED:
        return None
    return i18n.normalize(request.query_params.get("lang"))


def _country_path(slug, lang=i18n.DEFAULT_LANG):
    """SMA-1071: the canonical path of a country page in lang. English is
    the bare URL (also x-default); every other language is ?lang=<code>."""
    path = "/country/" + slug
    return path if lang == i18n.DEFAULT_LANG else path + "?lang=" + lang


def _hreflang_links(slug):
    """SMA-1071: the full hreflang alternate set for a country page — one
    per supported language plus x-default (the bare English URL)."""
    return "\n" + "\n".join(
        f'<link rel="alternate" hreflang="{code}" href="{href}">'
        for code, href in _hreflang_alternates(slug)
    )


def _hreflang_alternates(slug):
    """(hreflang, absolute URL) pairs for a country page — the one source
    for both its <link> tags and its sitemap xhtml:link set (SMA-1110)."""
    pairs = [(code, SITE_URL + _country_path(slug, code)) for code in i18n.LANGUAGES]
    pairs.append(("x-default", SITE_URL + _country_path(slug)))
    return pairs


def _ua(request):
    """SMA-926: the User-Agent, for i18n.localize's bot gating only
    (None when a route is called directly, i.e. not by a visitor)."""
    return request.headers.get("user-agent", "") if request else None


def _api_lang(lang):
    """Normalised ?lang= for the JSON APIs, or None when translation is
    off / the language is unsupported (the response is then unchanged)."""
    lang = i18n.normalize(lang)
    return lang if lang and i18n.is_active(lang) else None


def _html(page, lang):
    """HTMLResponse; with translation on, the page varies by the inputs
    detect_lang() reads, so shared caches must key on them. SMA-1057:
    Cloudflare cannot key on them (it ignores Vary), so the language-
    negotiated page is kept out of shared caches; English-only is public."""
    if not config.TRANSLATION_ENABLED:
        return HTMLResponse(page, headers={"Cache-Control": HTML_CACHE_PUBLIC})
    return HTMLResponse(page, headers={
        "Vary": "Accept-Language, Cookie, CF-IPCountry",
        "Content-Language": lang,
        "Cache-Control": HTML_CACHE_PRIVATE,
    })


def _lang_switcher(lang, pref):
    """Manual language switcher (SMA-829). The choice persists in the
    gnm_lang preference cookie (set by app.js); "Auto" clears it."""
    opts = [
        f'<option value=""{" selected" if not pref else ""}>'
        f'{html.escape(i18n.t(lang, "lang_auto"))}</option>'
    ]
    for code, name in i18n.LANGUAGES.items():
        sel = " selected" if code == pref else ""
        opts.append(f'<option value="{code}" lang="{code}"{sel}>{html.escape(name)}</option>')
    label = html.escape(i18n.t(lang, "language"), quote=True)
    return (
        f'<select id="langSelect" class="lang-select" aria-label="{label}" title="{label}">'
        + "".join(opts) + "</select>\n    "
    )


def _localize_shell(page, lang, pref):
    """Swap index.html's English chrome for lang and inject the client's
    string table + the switcher. Only called with translation on."""
    T = lambda key, **kw: i18n.t(lang, key, **kw)
    if lang != i18n.DEFAULT_LANG:
        dir_attr = ' dir="rtl"' if lang in i18n.RTL else ""
        n = str(COUNTRY_COUNT)
        for old, new in [
            ('<html lang="en">', f'<html lang="{lang}"{dir_attr}>'),
            (f'placeholder="🔍 Search {n} countries and stories… ( / )"',
             'placeholder="' + html.escape(T("search_ph", n=n), quote=True) + '"'),
            ('class="updated">loading…</span>',
             'class="updated">' + html.escape(T("loading")) + "</span>"),
            (">Tip: scroll or pinch to zoom — regions appear, then country-level stories.</p>",
             ">" + html.escape(T("zoom_tip")) + "</p>"),
            ('<h2 id="panelTitle">Top stories</h2>',
             '<h2 id="panelTitle">' + html.escape(T("top_stories")) + "</h2>"),
            (">↗ Share</button>", ">" + html.escape(T("share")) + "</button>"),
            ('<p class="hint">Select a region on the map to see its top headlines.</p>',
             '<p class="hint">' + html.escape(T("select_hint")) + "</p>"),
        ]:
            page = page.replace(old, new, 1)
    boot = {"lang": lang, "strings": i18n.strings(lang)}
    page = page.replace(
        '<script src="/static/vendor/d3.min.js">',
        "<script>window.GNM_I18N=" + json.dumps(boot, ensure_ascii=False).replace("</", "<\\/")
        + ";</script>\n"
        '<script src="/static/vendor/d3.min.js">',
        1,
    )
    page = page.replace(
        '<span id="updated" class="updated">',
        _lang_switcher(lang, pref) + '<span id="updated" class="updated">',
        1,
    )
    return page


def _app_page(title=None, description=None, canonical_path="/",
              initial_country=None, initial_region=None, body_prefix="", head_extra="",
              body_suffix="", panel_title=None, panel_meta=None, stories_html=None,
              lang=i18n.DEFAULT_LANG, lang_pref=None, page_heading=None):
    """Render the interactive app shell with per-page head tags (SMA-380,
    SMA-399). When initial_country (an ADMIN name) is given, the client boots
    straight into that country view; initial_region (a (cont_slug, region_slug)
    pair, SMA-511) boots into a region view; body_prefix (e.g. server-rendered
    nav links) gives crawlers and no-JS readers content without JavaScript.
    body_suffix (e.g. a link footer, SMA-550) renders after the app shell.
    SMA-687: panel_title/panel_meta/stories_html pre-fill the story panel
    with real markup inside #stories (wrapped in a [data-ssr] block), so
    first paint — and Googlebot's render — shows actual headlines instead
    of a 'Loading headlines…' shell; renderStories() replaces the block on
    the first fetch. SMA-1109: page_heading becomes the page's <h1> (above
    body_prefix) and the topbar's "Global News Map" logo is demoted to a
    styled <p>, so the page has exactly one, page-specific <h1>."""
    page = (
        INDEX_HTML.replace(
            GA4_PLACEHOLDER,
            ga4_snippet(config.GA_MEASUREMENT_ID) if config.GA_MEASUREMENT_ID else "",
        )
        .replace(APP_JS_TAG, APP_JS_TAG_VERSIONED)
        .replace(STYLE_TAG, STYLE_TAG_VERSIONED)
    )
    if title:
        page = page.replace(
            "<title>Global News Map — Free world news map of today's local headlines</title>",
            "<title>" + html.escape(title) + "</title>",
        )
        page = page.replace(
            '<meta property="og:title" content="Global News Map — Free world news map of today\'s local headlines">',
            '<meta property="og:title" content="' + html.escape(title, quote=True) + '">',
        )
        page = page.replace(
            '<meta name="twitter:title" content="Global News Map — Free world news map of today\'s local headlines">',
            '<meta name="twitter:title" content="' + html.escape(title, quote=True) + '">',
        )
    if description:
        page = page.replace(
            '<meta name="description" content="' + DEFAULT_DESCRIPTION + '">',
            '<meta name="description" content="' + html.escape(description, quote=True) + '">',
        )
        page = page.replace(
            '<meta property="og:description" content="' + DEFAULT_DESCRIPTION + '">',
            '<meta property="og:description" content="' + html.escape(description, quote=True) + '">',
        )
        page = page.replace(
            '<meta name="twitter:description" content="' + DEFAULT_DESCRIPTION + '">',
            '<meta name="twitter:description" content="' + html.escape(description, quote=True) + '">',
        )
    canonical = "https://globalnewsmap.net" + canonical_path
    page = page.replace(
        '<link rel="canonical" href="https://globalnewsmap.net/">',
        '<link rel="canonical" href="' + canonical + '">',
    )
    page = page.replace(
        '<meta property="og:url" content="https://globalnewsmap.net/">',
        '<meta property="og:url" content="' + canonical + '">',
    )
    if initial_country is not None:
        page = page.replace(
            '<script src="/static/vendor/d3.min.js">',
            "<script>window.GNM_INITIAL_COUNTRY=" + json.dumps(initial_country) + ";</script>\n"
            '<script src="/static/vendor/d3.min.js">',
        )
    if initial_region is not None:
        page = page.replace(
            '<script src="/static/vendor/d3.min.js">',
            "<script>window.GNM_INITIAL_REGION=" + json.dumps(list(initial_region)) + ";</script>\n"
            '<script src="/static/vendor/d3.min.js">',
        )
    if head_extra:
        page = page.replace("</head>", head_extra + "\n</head>", 1)
    if panel_title is not None:
        page = page.replace(
            '<h2 id="panelTitle">Top stories</h2>',
            '<h2 id="panelTitle">' + html.escape(panel_title) + "</h2>",
        )
    if panel_meta is not None:
        page = page.replace(
            '<div id="panelMeta" class="panel-meta"></div>',
            '<div id="panelMeta" class="panel-meta">' + html.escape(panel_meta) + "</div>",
        )
    if stories_html is not None:
        page = page.replace(
            '<p class="hint">Select a region on the map to see its top headlines.</p>',
            '<div data-ssr="1">' + stories_html + "</div>",
        )
    if page_heading is not None:
        page = page.replace(
            "<h1>Global News Map</h1>", '<p class="brand-name">Global News Map</p>', 1)
        body_prefix = (f'<h1 class="page-heading">{html.escape(page_heading)}</h1>\n'
                       + body_prefix)
    if body_prefix:
        page = page.replace("<body>", "<body>\n" + body_prefix, 1)
    if body_suffix:
        page = page.replace("</body>", body_suffix + "\n</body>", 1)
    if config.TRANSLATION_ENABLED:
        page = _localize_shell(page, lang, i18n.normalize(lang_pref))
    return page


def _popular_countries_footer(n=20):
    """Server-rendered 'Popular countries' link strip for the homepage
    (SMA-550): real <a> links from the site's highest-equity page (/) to the
    top-n countries by live story count, so discovered-not-indexed country
    pages get crawlable internal link equity. Anchor text mirrors the
    query-shaped page titles ("Japan News"). Renders from the live database —
    nothing hard-coded, updates with each crawl (every 6 hours)."""
    try:
        counts = db.get_country_counts()
    except Exception:
        log.exception("popular-countries footer: db unavailable")
        return ""
    ranked = []
    for slug, country in _SLUG_TO_COUNTRY.items():
        c = counts.get(country["name"], 0)
        if c > 0:
            ranked.append((c, slug, _country_label(country)))
    ranked.sort(reverse=True)
    if not ranked:
        return ""
    links = "".join(
        f'<li><a href="/country/{slug}">{html.escape(label)} News</a></li>'
        for _, slug, label in ranked[:n]
    )
    return (
        '<footer class="popular-countries">'
        "<h2>Popular countries today</h2>"
        f"<ul>{links}</ul>"
        '<p class="pc-note">Headlines from local news outlets, refreshed every 6 hours. '
        '<a href="/top">See all top headlines →</a></p>'
        "</footer>"
    )


def _country_directory():
    """SMA-1068: homepage directory of every country and region page,
    grouped continent > region. The popular-countries strip links only the
    top 20 by story count, so most country pages (and every region page)
    had no internal link from /. Real <a> links, no JS; names come from the
    taxonomy (language-neutral, like the URLs), so the block is identical for
    every visitor and is built once at import — it adds nothing to the
    homepage render or its cache key."""
    sections = []
    for cont in config.CONTINENTS:
        regions = []
        for region in cont.get("regions", []):
            links = "".join(
                f'<li><a href="/country/{country_slug(c["name"])}">'
                f"{html.escape(_country_label(c))}</a></li>"
                for c in region.get("countries", [])
            )
            regions.append(
                '<div class="cd-region">'
                f'<h4><a href="/region/{region["slug"]}">{html.escape(region["name"])}</a></h4>'
                f"<ul>{links}</ul></div>"
            )
        sections.append(
            '<section class="cd-continent">'
            f'<h3>{html.escape(cont.get("name") or cont["slug"])}</h3>'
            + "".join(regions)
            + "</section>"
        )
    return (
        '<nav class="country-directory" aria-labelledby="cdTitle">'
        '<h2 id="cdTitle">All countries and regions</h2>'
        '<div class="cd-grid">' + "".join(sections) + "</div>"
        "</nav>"
    )


COUNTRY_DIRECTORY_HTML = _country_directory()


TRENDING_N = 8
TRENDING_DAYS = 7
_TRENDING_TTL_S = 600
_trending_cache = {"at": 0.0, "items": None}
_trending_lock = threading.Lock()


def _trending_countries(n=TRENDING_N):
    """Top-n countries for the homepage trending strip (SMA-835), as
    (slug, admin, label, stories, sessions) tuples.

    Ranked by distinct sessions that selected the country in the last
    TRENDING_DAYS days (bot-free session log, sessions.country_engagement),
    ties broken by fresh story count; remaining slots fill from the
    story-count ranking the popular-countries footer uses (SMA-550), so the
    strip is full even when the log is thin, empty or unreadable. Only
    countries with fresh stories are eligible (SMA-692 coverage rule).
    Cached for _TRENDING_TTL_S so first paint never waits on the ranking
    queries."""
    now = time.monotonic()
    with _trending_lock:
        cached = _trending_cache["items"]
        if cached is not None and now - _trending_cache["at"] < _TRENDING_TTL_S:
            return cached[:n]
    try:
        counts = db.get_country_counts()
    except Exception:
        log.exception("trending strip: db unavailable")
        return []
    try:
        engaged = sessions.country_engagement(TRENDING_DAYS)
    except Exception:
        log.exception("trending strip: session log unavailable; story-count fallback")
        engaged = {}
    ranked = []
    for slug, country in _SLUG_TO_COUNTRY.items():
        admin = country["name"]
        stories = counts.get(admin, 0)
        if stories > 0:
            ranked.append((engaged.get(admin, 0), stories, slug, admin, _country_label(country)))
    ranked.sort(key=lambda r: (-r[0], -r[1], r[2]))
    items = [(slug, admin, label, stories, s) for s, stories, slug, admin, label in ranked[:TRENDING_N]]
    with _trending_lock:
        _trending_cache["at"] = now
        _trending_cache["items"] = items
    return items[:n]


def _trending_strip(lang=i18n.DEFAULT_LANG):
    """Server-rendered trending-countries strip at the top of the homepage's
    map column (SMA-835): visible in the first viewport on desktop and
    mobile, real <a> links to /country/<slug>. app.js intercepts clicks to
    switch views in place and fires trending_click; without JS (or before
    the map is ready) the links navigate normally."""
    items = _trending_countries()
    if not items:
        return ""
    links = "".join(
        f'<li><a href="/country/{slug}" data-country="{html.escape(admin, quote=True)}" '
        f'data-rank="{rank}" title="{html.escape(i18n.t(lang, "stories", n=stories), quote=True)}">'
        f'{html.escape(label)}<span class="ts-count">{stories}</span></a></li>'
        for rank, (slug, admin, label, stories, _s) in enumerate(items, start=1)
    )
    return (
        '<nav id="trendingStrip" class="trending-strip" aria-labelledby="trendingLabel">'
        f'<span id="trendingLabel" class="ts-label">{html.escape(i18n.t(lang, "trending_countries"))}</span>'
        f"<ul>{links}</ul></nav>"
    )


_HOME_TTL_S = 300
_home_cache = {}
_home_lock = threading.Lock()


@app.get("/")
def index(request: Request):
    # SMA-1033: the render is ~90% SQLite (top headlines + country counts,
    # ~95ms in the prod container) for a page that only changes per crawl
    # (every 6h), so serve it from a short in-process cache. Keyed on every
    # input the HTML varies by: visitor language, the switcher preference
    # cookie (selected <option>) and the client kind (localize() gives bots
    # cached translations only and paces indexers). All three are bounded.
    lang = _request_lang(request)
    pref = i18n.normalize(request.cookies.get(i18n.COOKIE_NAME))
    key = (lang, pref, i18n.client_class(_ua(request))[0])
    now = time.monotonic()
    with _home_lock:
        hit = _home_cache.get(key)
    if hit is not None and now - hit[0] < _HOME_TTL_S:
        return _html(hit[1], lang)
    page = _render_index(request, lang)
    with _home_lock:
        _home_cache[key] = (now, page)
    return _html(page, lang)


def _render_index(request, lang):
    # SMA-665: the homepage was a pure JS shell (6,851 bytes, zero story
    # content) while country pages server-render their headlines (SMA-399).
    # SMA-687: that SSR lived inside <noscript>, which Googlebot largely
    # ignores — the indexed page was the app shell. Now the summary + cards
    # render as real markup inside #stories (see _app_page), identical in
    # structure to the client cards; renderStories() replaces them on the
    # first fetch, and setLoadingHint() keeps them on screen until then.
    try:
        items = db.get_top_headlines(15)
    except Exception:
        items = []
    cards = "\n".join(
        _panel_card(it, "world", lang) for it in i18n.localize(items, lang, _ua(request))
    ) or (
        "<p>No headlines yet — the latest crawl is still running.</p>"
    )
    today = datetime.now(timezone.utc).strftime("%B %-d, %Y")
    top = "".join(
        f"<li>{html.escape(it.get('title') or '')}"
        + (f" — {html.escape(it.get('source') or '')}" if it.get("source") else "")
        + "</li>"
        for it in items[:3]
    )
    stories_html = (
        '<section class="answer-summary" aria-label="Today\u2019s summary">\n'
        f"<p>As of {today}, the Global News Map tracks headlines from {FEED_COUNT} local "
        f"news outlets across {COUNTRY_COUNT} countries, updated every 6 hours. "
        f"Top stories right now:</p>\n"
        + (f"<ol>\n{top}\n</ol>\n" if top else "")
        + "</section>\n"
        f"{cards}\n"
        '<p><a href="/world-in-5">Today\u2019s world in 5 headlines</a> · '
        '<a href="/top">See all top headlines</a></p>\n'
    )
    panel_meta = ""
    if items:
        panel_meta = i18n.t(lang, "newest", t=_rel_time(
            items[0].get("published_at") or items[0].get("fetched_at"), lang))
    page = _app_page(
        body_suffix=_popular_countries_footer() + COUNTRY_DIRECTORY_HTML,
        head_extra=_newsarticle_jsonld(items) + "\n" + FEED_LINK_GLOBAL,
        panel_title=i18n.t(lang, "top_now"),
        panel_meta=panel_meta,
        stories_html=stories_html,
        lang=lang,
        lang_pref=request.cookies.get(i18n.COOKIE_NAME),
    )
    # SMA-835: homepage starts reached a selection 0/6 times in the session
    # log while country-page starts engaged in nearly every session — give
    # the front door country destinations above the map.
    page = page.replace(
        '<section class="map-col">',
        '<section class="map-col">\n    ' + _trending_strip(lang),
        1,
    )
    # SMA-1117: the World in 5 teaser sits between the strips (trending,
    # then the visitor's follow strip) and the map.
    page = page.replace('<div class="map-wrap">', _world5_teaser() + '\n    <div class="map-wrap">', 1)
    return page


@app.get("/sitemap.xml")
def sitemap():
    """Sitemap for crawlers (SMA-394). Google auto-discovers /sitemap.xml;
    the live /robots.txt is served by Cloudflare's content-signals feature,
    so we cannot append a Sitemap: line there."""
    st = db.get_status()
    lastmod = st.get("last_fetched") or datetime.now(timezone.utc).isoformat()
    base = "https://globalnewsmap.net"
    # SMA-692: only countries with fresh stories belong in the sitemap —
    # a country whose feeds died is delisted (and its page is noindex)
    # rather than advertising an empty/stale page to crawlers.
    counts = db.get_country_counts()
    country_paths = [
        "/country/" + slug
        for slug in sorted(_SLUG_TO_COUNTRY)
        if counts.get(_SLUG_TO_COUNTRY[slug]["name"], 0) > 0
    ]
    live_regions = set()
    for _c, region, country in config.iter_countries():
        if counts.get(country["name"], 0) > 0:
            live_regions.add(region["slug"])
    region_paths = [
        "/region/" + slug for slug in sorted(_SLUG_TO_REGION)
        if slug in live_regions
    ]
    # SMA-1062: country/region pages carry their own newest headline time
    # (a region's is its newest country's); `/`, `/top`, `/world-in-5` keep
    # the global latest fetch. A page with no headlines falls back to the
    # global value, and no per-page value may run past it (published_at can
    # sit up to 1h ahead, SMA-693) — a sitemap date must not be in the future.
    page_lastmod = {}
    country_latest = db.get_country_lastmod()
    for _c, region, country in config.iter_countries():
        latest = country_latest.get(country["name"])
        if not latest:
            continue
        latest = min(latest, lastmod)
        page_lastmod["/country/" + country_slug(country["name"])] = latest
        key = "/region/" + region["slug"]
        if latest > page_lastmod.get(key, ""):
            page_lastmod[key] = latest
    # SMA-1110: with translation on, every country URL (bare + each ?lang=
    # variant) lists the page's full hreflang set as xhtml:link alternates —
    # the same pairs as its <link rel="alternate"> tags (_hreflang_alternates).
    # Pages without ?lang= variants (/, /top, /world-in-5, regions) get none.
    x = lambda v: xml_escape(v, {'"': "&quot;"})
    alternates = {}
    if config.TRANSLATION_ENABLED:
        for path in country_paths:
            alternates[path] = "".join(
                f'<xhtml:link rel="alternate" hreflang="{code}" '
                f'href="{x(href)}"/>'
                for code, href in _hreflang_alternates(path.rsplit("/", 1)[1])
            )

    def url_entry(path, loc):
        return (f'  <url><loc>{x(base + loc)}</loc>'
                f'<lastmod>{page_lastmod.get(path, lastmod)}</lastmod>'
                f'{alternates.get(path, "")}</url>\n')

    urls = "".join(
        url_entry(path, path)
        for path in ["/", "/top", "/world-in-5"] + country_paths + region_paths
    )
    # SMA-1071: the ?lang= variants of every listed country page (crawlers'
    # discovery path for them — the switcher is a cookie <select>, not links).
    # /robots.txt is Cloudflare's, so they ride in this sitemap.
    if config.TRANSLATION_ENABLED:
        urls += "".join(
            url_entry(path, f"{path}?lang={code}")
            for path in country_paths
            for code in i18n.LANGUAGES if code != i18n.DEFAULT_LANG
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
        + (' xmlns:xhtml="http://www.w3.org/1999/xhtml"' if alternates else "")
        + ">\n"
        + urls
        + "</urlset>"
    )
    return Response(content=xml, media_type="application/xml")


NEWS_SITEMAP_HOURS = 48    # Google News sitemaps: articles from the last 2 days
NEWS_SITEMAP_MAX = 1000    # Google News sitemap URL limit


@app.get("/sitemap-news.xml")
def sitemap_news():
    """Google News sitemap (SMA-1072). <loc> is the story's country page,
    not /story/<id>: story pages are noindex (SMA-1051 share landings), and
    a sitemap must not list noindex URLs. A loc may appear only once, so each
    country with a story in the last 48h gets one entry carrying its newest
    story's title and date, newest first, capped at NEWS_SITEMAP_MAX."""
    x = lambda v: xml_escape(str(v or ""), {'"': "&quot;"})
    now = datetime.now(timezone.utc).replace(microsecond=0)
    try:
        rows = db.get_recent_by_country(NEWS_SITEMAP_HOURS, NEWS_SITEMAP_MAX)
    except Exception:
        log.exception("sitemap-news.xml: db unavailable")
        rows = []
    entries = []
    for row in rows:
        slug = country_slug(row.get("country") or "")
        dt = _parse_utc(row.get("ts"))
        if slug not in _SLUG_TO_COUNTRY or dt is None or not row.get("title"):
            continue
        # published_at may sit up to 1h ahead (SMA-693); never publish a future date.
        published = min(dt, now).isoformat()
        entries.append(
            f"  <url><loc>{SITE_URL}/country/{slug}</loc><news:news>"
            "<news:publication><news:name>Global News Map</news:name>"
            "<news:language>en</news:language></news:publication>"
            f"<news:publication_date>{published}</news:publication_date>"
            f"<news:title>{x(row['title'])}</news:title>"
            "</news:news></url>\n"
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">\n'
        + "".join(entries[:NEWS_SITEMAP_MAX])
        + "</urlset>"
    )
    return Response(content=xml, media_type="application/xml")


@app.get("/" + indexnow.KEY + ".txt")
def indexnow_key():
    """IndexNow key file (SMA-1072): search engines fetch it to confirm the
    pinging host owns the key. Keys are public by design."""
    return Response(content=indexnow.KEY, media_type="text/plain; charset=utf-8")


LLMS_TXT_PATH =os.path.join(os.path.dirname(os.path.abspath(__file__)), "llms.txt")


def _no_feed_line():
    """llms.txt 'Limits' bullet naming the countries with no feeds in
    sources.yaml (editorial choice), or a no-gaps line when every country has one."""
    names = sorted(_country_label(c) for _, _, c in config.iter_countries() if not c.get("sources"))
    if not names:
        return "- Every country on the map has at least one local feed."
    if len(names) == 1:
        listed, verb = names[0], "has"
    else:
        listed, verb = ", ".join(names[:-1]) + " and " + names[-1], "have"
    word = "country" if len(names) == 1 else "countries"
    return (
        f"- {len(names)} {word} ({listed}) {verb} no local feed coverage by\n"
        "  editorial choice and show no headlines."
    )


@app.get("/llms.txt")
def llms_txt():
    """Plain-text site summary for AI assistants (GEO): what the service is,
    the JSON API surface, and attribution rules. The top-stories digest
    section is rendered live from the headline database (SMA-523), so it
    always reflects the latest crawl (every 6 hours) with no manual refresh step."""
    try:
        with open(LLMS_TXT_PATH, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        raise HTTPException(status_code=404, detail="llms.txt not found")
    # SMA-753: counts and the no-coverage list come from sources.yaml.
    text = _fill_counts(text).replace("__NO_FEED_COUNTRIES__", _no_feed_line())
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        stories = db.get_top_headlines(15)
    except Exception:
        stories = []
    lines = [
        "",
        "## Today's top stories (%s)" % today,
        "",
        "Top %d world headlines from the latest crawl. Country links go"
        % len(stories),
        "to that country's shareable page on this site.",
        "",
    ]
    for it in stories:
        slug = country_slug(it.get("country") or "")
        lines.append(
            "- %s — %s (country: https://globalnewsmap.net/country/%s)"
            % (it.get("title", ""), it.get("source", ""), slug)
        )
    if not stories:
        lines.append("No headlines in the database yet.")
    # SMA-801: every country page, grouped continent > region, so an AI
    # assistant grounding an answer about any country has a machine-readable
    # pointer to that country's page (and its fresh headlines). Feedless
    # countries are listed too, annotated — their pages exist but show no
    # headlines (see Limits above).
    lines += ["", "## Countries", ""]
    for cont in config.CONTINENTS:
        lines.append("### %s" % cont.get("name", cont["slug"]))
        lines.append("")
        for region in cont.get("regions", []):
            lines.append("#### %s" % region.get("name", region["slug"]))
            lines.append("")
            for country in region.get("countries", []):
                slug = country_slug(country["name"])
                label = _country_label(country)
                note = (
                    " (no local feed coverage)"
                    if not country.get("sources")
                    else ""
                )
                lines.append(
                    "- %s%s — https://globalnewsmap.net/country/%s"
                    % (label, note, slug)
                )
            lines.append("")
    text = text.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
    return Response(content=text, media_type="text/plain; charset=utf-8")


@app.get("/llms-full.txt")
def llms_full_txt():
    """Per-country top headlines for AI assistants (SMA-810, follow-up to
    SMA-801): /llms.txt is links-only, so an assistant grounding an answer
    about a country gets no story content to cite. This companion file lists
    the top 3 fresh headlines per country, grouped continent > region >
    country, rendered live from the headline database (same freshness window
    as the story panels, SMA-692) — no manual refresh step."""
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        by_country = db.get_headlines_by_country(3)
    except Exception:
        by_country = {}
    lines = [
        "# Global News Map — full country headlines",
        "",
        "> Top 3 fresh headlines per country from local news outlets,",
        "> grouped continent > region > country. Generated %s from the" % today,
        "> latest crawl (headlines refresh every 6 hours). Headlines belong",
        "> to their publishers — cite the article URL and name the outlet.",
        "",
        "Full country pages: https://globalnewsmap.net/country/<slug>",
        "Links-only index: https://globalnewsmap.net/llms.txt",
        "",
    ]
    n_countries = 0
    n_with_stories = 0
    for cont in config.CONTINENTS:
        lines.append("## %s" % cont.get("name", cont["slug"]))
        lines.append("")
        for region in cont.get("regions", []):
            lines.append("### %s" % region.get("name", region["slug"]))
            lines.append("")
            for country in region.get("countries", []):
                n_countries += 1
                slug = country_slug(country["name"])
                label = _country_label(country)
                lines.append(
                    "#### %s — https://globalnewsmap.net/country/%s"
                    % (label, slug)
                )
                if not country.get("sources"):
                    lines.append("")
                    lines.append("- No local feed coverage (editorial choice).")
                    lines.append("")
                    continue
                items = by_country.get(country["name"], [])
                if not items:
                    lines.append("")
                    lines.append("- No fresh headlines right now.")
                    lines.append("")
                    continue
                n_with_stories += 1
                lines.append("")
                for it in items:
                    when = (it.get("published_at") or it.get("fetched_at") or "")[:10]
                    lines.append(
                        "- %s — %s (%s) %s"
                        % (
                            it.get("title", ""),
                            it.get("source", ""),
                            when,
                            it.get("url", ""),
                        )
                    )
                lines.append("")
    lines.insert(
        7,
        "Countries with fresh headlines: %d of %d."
        % (n_with_stories, n_countries),
    )
    return Response(
        content="\n".join(lines), media_type="text/plain; charset=utf-8"
    )


FEED_GLOBAL_N = 30
FEED_COUNTRY_N = 20


def _rfc822(iso):
    """RFC-822 date for RSS (e.g. 'Tue, 29 Dec 2026 06:00:00 +0000'), or
    None when the timestamp is missing or unparseable."""
    dt = _parse_utc(iso) if iso else None
    return format_datetime(dt) if dt else None


def _rss(title, link, description, self_path, items):
    """SMA-1069: RSS 2.0 document for `items` (headline rows). Original
    headlines only — no translation. Every value is XML-escaped; the guid is
    the story id (stable across crawls, not a URL). The outlet is named in
    <dc:creator>, since RSS <source> needs the outlet's own feed URL."""
    x = lambda v: xml_escape(str(v or ""), {'"': "&quot;"})
    build = _rfc822(max((it.get("fetched_at") or "" for it in items), default="")) \
        or format_datetime(datetime.now(timezone.utc).replace(microsecond=0))
    entries = []
    for it in items:
        parts = [f"<title>{x(it.get('title'))}</title>"]
        if it.get("url"):
            parts.append(f"<link>{x(it['url'])}</link>")
        guid = (f"globalnewsmap-story-{it['id']}" if it.get("id") is not None
                else it.get("url") or "")
        parts.append(f'<guid isPermaLink="false">{x(guid)}</guid>')
        pub = _rfc822(it.get("published_at") or it.get("fetched_at"))
        if pub:
            parts.append(f"<pubDate>{pub}</pubDate>")
        summary = _usable_summary(it)
        if summary:
            parts.append(f"<description>{x(summary)}</description>")
        if it.get("source"):
            parts.append(f"<dc:creator>{x(it['source'])}</dc:creator>")
        if it.get("country"):
            parts.append(f"<category>{x(it['country'])}</category>")
        entries.append("<item>" + "".join(parts) + "</item>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">\n<channel>\n'
        f"<title>{x(title)}</title>\n"
        f"<link>{x(SITE_URL + link)}</link>\n"
        f"<description>{x(description)}</description>\n"
        "<language>en</language>\n"
        f"<lastBuildDate>{build}</lastBuildDate>\n"
        "<ttl>60</ttl>\n"
        f'<atom:link href="{x(SITE_URL + self_path)}" rel="self" type="application/rss+xml"/>\n'
        + "\n".join(entries)
        + "\n</channel>\n</rss>\n"
    )
    return Response(content=xml, media_type="application/rss+xml; charset=utf-8",
                    headers={"Cache-Control": HTML_CACHE_PUBLIC})


@app.get("/feed.xml")
def feed_global():
    """SMA-1069: RSS feed of the top fresh world headlines — the same
    ranked pool as /top and the homepage (db.get_top_headlines)."""
    try:
        items = db.get_top_headlines(FEED_GLOBAL_N)
    except Exception:
        log.exception("feed.xml: db unavailable")
        items = []
    return _rss(
        "Global News Map — top world headlines",
        "/",
        f"Today's top headlines from local news outlets across {COUNTRY_COUNT} "
        "countries, updated every 6 hours.",
        "/feed.xml",
        items,
    )


@app.get("/country/{slug}/feed.xml")
def feed_country(slug: str):
    """SMA-1069: RSS feed per country — the same ranked stories as the
    /country/<slug> panel. Unknown slugs 404."""
    country = _SLUG_TO_COUNTRY.get(slug)
    if country is None:
        return Response("unknown country\n", status_code=404,
                        media_type="text/plain; charset=utf-8")
    label = _country_label(country)
    try:
        items = db.get_headlines("country", country["name"], FEED_COUNTRY_N)
    except Exception:
        log.exception("country feed: db unavailable")
        items = []
    return _rss(
        f"{label} News — Global News Map",
        f"/country/{slug}",
        f"Today's top headlines from local news outlets in {label}, "
        "updated every 6 hours.",
        f"/country/{slug}/feed.xml",
        items,
    )


@app.get("/manifest.webmanifest")
def web_manifest():
    """SMA-1070: Web App Manifest, so mobile visitors can install the map
    to their home screen."""
    manifest = {
        "name": "Global News Map",
        "short_name": "News Map",
        "description": DEFAULT_DESCRIPTION,
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "theme_color": THEME_COLOR,
        "background_color": THEME_COLOR,
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192",
             "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512",
             "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-maskable-512.png", "sizes": "512x512",
             "type": "image/png", "purpose": "maskable"},
        ],
    }
    return Response(content=json.dumps(manifest, ensure_ascii=False),
                    media_type="application/manifest+json",
                    headers={"Cache-Control": HTML_CACHE_PUBLIC})


# SMA-1070: the service worker. Cache-first for /static/* only (asset URLs
# are versioned with ?v=<mtime>, so a cached copy is never stale); every
# other request — HTML (language-negotiated per visitor), /api/*, GA — is
# left to the network untouched, so no page or language variant is ever
# served from the worker's cache. The cache name carries the app.js +
# style.css versions, so each deploy installs a new worker and activate
# drops the old caches.
SW_JS = """// Global News Map service worker (SMA-1070). Static assets only.
var CACHE = "gnm-static-__VERSION__";

self.addEventListener("install", function () { self.skipWaiting(); });

self.addEventListener("activate", function (event) {
  event.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) {
      return k.indexOf("gnm-static-") === 0 && k !== CACHE;
    }).map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});

self.addEventListener("fetch", function (event) {
  var req = event.request;
  if (req.method !== "GET") return;
  var url = new URL(req.url);
  if (url.origin !== self.location.origin || url.pathname.indexOf("/static/") !== 0) return;
  event.respondWith(caches.open(CACHE).then(function (cache) {
    return cache.match(req).then(function (hit) {
      if (hit) return hit;
      return fetch(req).then(function (resp) {
        if (resp.ok && resp.type === "basic") cache.put(req, resp.clone());
        return resp;
      });
    });
  }));
});
""".replace("__VERSION__", _asset_version("app.js") + "-" + _asset_version("style.css"))


@app.get("/sw.js")
def service_worker():
    """SMA-1070: served from the root so its scope covers the whole site;
    no-cache so browsers revalidate it and pick up a new deploy promptly."""
    return Response(content=SW_JS, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache"})


@app.get("/top")
def top_stories():
    """Server-rendered list of today's top headlines (SMA-394): crawlable
    without JavaScript, for SEO and for readers who just want the list."""
    items = db.get_top_headlines(50)
    cards = [_story_card(it) for it in items]
    body = "\n".join(cards) or "<p>No headlines yet — the latest crawl is still running.</p>"
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Top world headlines today — Global News Map</title>
<meta name="description" content="Today's top world headlines from local news outlets across {COUNTRY_COUNT} countries, updated every 6 hours by the Global News Map.">
<link rel="canonical" href="https://globalnewsmap.net/top">
<style>
body {{ font-family: system-ui, sans-serif; max-width: 720px; margin: 0 auto; padding: 24px 16px; color: #1a1a1a; }}
header a {{ color: inherit; text-decoration: none; }}
.story {{ border-bottom: 1px solid #e5e5e5; padding: 12px 0; }}
.story h2 {{ font-size: 1.05rem; margin: 0 0 4px; }}
.story h2 a {{ color: #0b5fff; }}
.meta {{ font-size: 0.8rem; color: #666; }}
.meta a.country {{ color: inherit; }}
.summary {{ font-size: 0.9rem; color: #333; margin: 6px 0 0; }}
footer {{ margin-top: 24px; font-size: 0.8rem; color: #666; }}
</style>
{PWA_HEAD}
{FEED_LINK_GLOBAL}
</head>
<body>
<header><h1><a href="/">🌐 Global News Map</a></h1>
<p>Today's top world headlines from local news outlets worldwide. Updated every 6 hours.</p></header>
<main>
{body}
</main>
<footer><a href="/world-in-5">Short on time? Today's world in 5 headlines →</a><br>
Headlines belong to their publishers and link out to the original articles.</footer>
</body>
</html>"""
    return HTMLResponse(page, headers={"Cache-Control": HTML_CACHE_PUBLIC})


WORLD5_N = 5
WORLD5_POOL = 40

# Mirror of CONTINENT_COLORS in app.js (rank badges on /world-in-5).
_CONTINENT_COLORS = {
    "north-america": "#60a5fa",
    "latin-america": "#34d399",
    "europe": "#a78bfa",
    "africa": "#fbbf24",
    "middle-east": "#fb7185",
    "asia-pacific": "#22d3ee",
}


def _pick_world5(pool, n=WORLD5_N):
    """SMA-1049: n headlines from the world-ranked pool (get_top_headlines,
    already recency-ordered, deduped and source-capped), spread for
    diversity: first one per country AND per continent, then one per
    country, then whatever is left — pool order kept within each pass."""
    picked = []  # pool indices
    countries, conts = set(), set()
    for unique_country, unique_continent in ((True, True), (True, False), (False, False)):
        for i, it in enumerate(pool):
            if len(picked) >= n:
                break
            if i in picked:
                continue
            if unique_country and it.get("country") in countries:
                continue
            if unique_continent and it.get("continent") in conts:
                continue
            picked.append(i)
            countries.add(it.get("country"))
            conts.add(it.get("continent"))
    return [pool[i] for i in sorted(picked)]


def _world5_item(rank, it):
    title = html.escape(it.get("title") or "")
    url = html.escape(it.get("url") or "#", quote=True)
    source = html.escape(it.get("source") or "")
    admin = it.get("country") or ""
    country = _SLUG_TO_COUNTRY.get(country_slug(admin)) if admin else None
    label = html.escape(_country_label(country) if country else admin)
    color = _CONTINENT_COLORS.get(it.get("continent") or "", "#38bdf8")
    iso = it.get("published_at") or it.get("fetched_at") or ""
    when = ""
    if iso:
        rel = html.escape(_rel_time(iso))
        try:
            t = datetime.fromisoformat(iso)
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            absolute = t.astimezone(timezone.utc).strftime("%b %-d, %H:%M UTC")
        except (ValueError, TypeError):
            absolute = ""
        when = (f'<time datetime="{html.escape(iso, quote=True)}"'
                f' title="{html.escape(absolute, quote=True)}">{rel}</time>')
    country_html = ""
    if admin:
        country_html = (
            f'<a class="w5-country" href="/country/{country_slug(admin)}" '
            f'data-country="{html.escape(admin, quote=True)}">{label}</a>'
        )
    meta = " · ".join(p for p in (country_html, f"<span>{source}</span>" if source else "", when) if p)
    summary = it.get("summary") or ""
    summary_html = f'<p class="w5-summary">{html.escape(summary)}</p>' if summary else ""
    # SMA-1076: the only country link was a small inline word in the meta row
    # (world5_country_click 0 in 7d); add a 44px "More from <country>" link.
    # Same class + data-country, so it fires the same world5_country_click.
    more_html = ""
    if admin:
        more_html = (
            f'<a class="w5-country w5-more" href="/country/{country_slug(admin)}" '
            f'data-country="{html.escape(admin, quote=True)}">More from {label} →</a>'
        )
    return (
        f'<li class="w5-item">'
        f'<span class="w5-rank" style="--c:{color}" aria-hidden="true">{rank}</span>'
        f'<div class="w5-body"><div class="w5-meta">{meta}</div>'
        f'<h2><a href="{url}" target="_blank" rel="noopener">{title}</a></h2>'
        f"{summary_html}{more_html}</div></li>"
    )


def _world5_teaser():
    """SMA-1117: homepage teaser for /world-in-5 (world5_view ~1 likely-human
    in 7d; the page was linked only from the header). Today's same five
    headlines (_pick_world5 over the same pool, so the teaser and the page
    always agree), each linking to its country page; the heading links to
    /world-in-5. Real <a> tags, server-rendered under the trending strip.
    Titles stay in their original language, like /world-in-5 itself."""
    try:
        items = _pick_world5(db.get_top_headlines(WORLD5_POOL))
    except Exception:
        log.exception("world-in-5 teaser: db unavailable")
        return ""
    lis = []
    for rank, it in enumerate(items, start=1):
        admin = it.get("country") or ""
        if not admin:
            continue
        slug = country_slug(admin)
        country = _SLUG_TO_COUNTRY.get(slug)
        label = html.escape(_country_label(country) if country else admin)
        lis.append(
            f'<li><a href="/country/{slug}" data-country="{html.escape(admin, quote=True)}" '
            f'data-rank="{rank}"><span class="w5t-country">{label}</span>'
            f'<span class="w5t-title">{html.escape(it.get("title") or "")}</span></a></li>'
        )
    if not lis:
        return ""
    return (
        '<section id="world5Teaser" class="w5-teaser" aria-labelledby="world5TeaserHead">'
        '<h2 id="world5TeaserHead"><a href="/world-in-5" data-rank="0">'
        '📰 World in 5 <span class="w5t-sub">today\u2019s top headlines →</span></a></h2>'
        f'<ol>{"".join(lis)}</ol></section>'
    )


@app.get("/world-in-5")
def world_in_5():
    """SMA-1049: daily "World in 5 headlines" — a stable, shareable,
    server-rendered page (crawlable without JS) of today's five top world
    headlines, spread across countries/continents. Rendered live from the
    headline database on every request, so it changes with each crawl and
    its date line rolls over at UTC midnight — no cron or manual step."""
    try:
        items = _pick_world5(db.get_top_headlines(WORLD5_POOL))
    except Exception:
        log.exception("world-in-5: db unavailable")
        items = []
    now = datetime.now(timezone.utc)
    date_line = now.strftime("%A, %B %-d, %Y")
    if items:
        lis = "\n".join(_world5_item(i + 1, it) for i, it in enumerate(items))
        body = f'<ol class="w5-list">\n{lis}\n</ol>'
        # SMA-1076: a second Share where the reader finishes the list — the
        # only one sat in the header corner (world5_share 0 in 7d).
        body += ('<div class="w5-share-end"><button class="w5-btn w5-share" type="button"'
                 ' data-w5-share="end">↗ Share today\'s five</button></div>')
        if len(items) < WORLD5_N:
            body += ('<p class="w5-note">Only a few fresh headlines are in right now — '
                     "the next crawl (every 6 hours) will fill the list.</p>")
    else:
        body = ('<p class="w5-note">No fresh headlines yet — the latest crawl is still running. '
                'Check back soon, or <a href="/">explore the map</a>.</p>')
    title = f"The world in 5 headlines — {now.strftime('%B %-d, %Y')} | Global News Map"
    description = (
        "Today's five top world headlines from local news outlets, picked across "
        f"countries and continents. A new five every day from {COUNTRY_COUNT} countries."
    )
    canonical = "https://globalnewsmap.net/world-in-5"
    ga = ga4_snippet(config.GA_MEASUREMENT_ID) if config.GA_MEASUREMENT_ID else ""
    t_attr = html.escape(title, quote=True)
    d_attr = html.escape(description, quote=True)
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<meta name="description" content="{d_attr}">
<link rel="canonical" href="{canonical}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Global News Map">
<meta property="og:title" content="{t_attr}">
<meta property="og:description" content="{d_attr}">
<meta property="og:url" content="{canonical}">
<meta property="og:image" content="https://globalnewsmap.net/static/og-image.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="https://globalnewsmap.net/static/og-image.png">
<meta name="twitter:title" content="{t_attr}">
<meta name="twitter:description" content="{d_attr}">
{PWA_HEAD}
{FEED_LINK_GLOBAL}
<style>
:root {{ --bg: #0b1220; --card: #0e1930; --ink: #edf3fc; --muted: #93a5c2; --faint: #66788f; --accent: #38bdf8; --line: #1c2a45; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; color: var(--ink); font-family: system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  background: radial-gradient(1100px 700px at 75% -10%, #13253f 0%, rgba(19, 37, 63, 0) 60%), var(--bg); background-attachment: fixed;
  min-height: 100vh; -webkit-font-smoothing: antialiased; line-height: 1.45; }}
.w5-wrap {{ max-width: 720px; margin: 0 auto; padding: 20px 16px 40px; }}
.w5-top {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; }}
.w5-brand {{ color: var(--ink); text-decoration: none; font-weight: 700; font-size: 15px; }}
.w5-btn {{ min-height: 44px; padding: 0 16px; border-radius: 999px; border: 1px solid rgba(120, 170, 255, 0.3);
  background: rgba(120, 170, 255, 0.08); color: var(--ink); font: inherit; font-size: 14px; font-weight: 600; cursor: pointer; }}
.w5-btn:hover {{ background: rgba(120, 170, 255, 0.16); }}
.w5-share {{ color: var(--accent); font-weight: 700; border-color: rgba(56, 189, 248, 0.45); background: rgba(56, 189, 248, 0.1); }}
.w5-share-end {{ display: flex; justify-content: center; margin: 4px 0 0; }}
.w5-share-end .w5-btn {{ min-width: 220px; }}
h1 {{ font-size: 28px; margin: 22px 0 4px; letter-spacing: -0.01em; }}
.w5-date {{ color: var(--accent); font-weight: 600; margin: 0 0 4px; }}
.w5-lede {{ color: var(--muted); margin: 0 0 18px; font-size: 14.5px; }}
.w5-list {{ list-style: none; margin: 0; padding: 0; }}
.w5-item {{ display: flex; gap: 14px; padding: 16px; margin: 0 0 12px; background: var(--card);
  border: 1px solid var(--line); border-radius: 14px; }}
.w5-rank {{ flex: 0 0 36px; height: 36px; border-radius: 50%; display: flex; align-items: center; justify-content: center;
  font-weight: 800; font-size: 17px; color: #071120; background: var(--c); }}
.w5-body {{ min-width: 0; }}
.w5-meta {{ font-size: 12.5px; color: var(--muted); }}
.w5-country {{ color: var(--accent); font-weight: 600; text-decoration: none; }}
.w5-country:hover {{ text-decoration: underline; }}
.w5-more {{ display: inline-flex; align-items: center; min-height: 44px; margin: 4px 0 -8px; font-size: 14px; }}
.w5-item h2 {{ font-size: 17px; margin: 4px 0 0; line-height: 1.35; overflow-wrap: anywhere; }}
.w5-item h2 a {{ color: var(--ink); text-decoration: none; }}
.w5-item h2 a:hover {{ text-decoration: underline; }}
.w5-summary {{ margin: 6px 0 0; font-size: 14px; color: var(--muted); display: -webkit-box; -webkit-line-clamp: 3;
  -webkit-box-orient: vertical; overflow: hidden; }}
.w5-note {{ color: var(--muted); }}
.w5-note a, .w5-foot a {{ color: var(--accent); }}
.w5-cta {{ margin: 24px 0 0; padding: 18px; border-radius: 14px; background: rgba(251, 191, 36, 0.08);
  border: 1px solid rgba(251, 191, 36, 0.3); color: #fde68a; }}
.w5-cta p {{ margin: 0 0 12px; }}
.w5-cta-links {{ display: flex; flex-wrap: wrap; gap: 10px; }}
.w5-cta-links a {{ display: inline-flex; align-items: center; min-height: 44px; padding: 0 18px; border-radius: 999px;
  text-decoration: none; font-weight: 700; font-size: 14px; }}
.w5-cta-map {{ background: linear-gradient(180deg, #5cc9fa, #23a3e6); color: #032635; }}
.w5-cta-top {{ border: 1px solid rgba(120, 170, 255, 0.3); color: var(--ink); }}
.w5-foot {{ margin-top: 24px; font-size: 12.5px; color: var(--faint); }}
</style>
{ga}
</head>
<body>
<div class="w5-wrap">
<header class="w5-top">
<a class="w5-brand" href="/">🌐 Global News Map</a>
<button id="w5Share" class="w5-btn w5-share" type="button" data-w5-share="top">↗ Share</button>
</header>
<main>
<h1>The world in 5 headlines</h1>
<p class="w5-date"><time datetime="{now.date().isoformat()}">{date_line}</time></p>
<p class="w5-lede">Five of today's top stories from local news outlets, spread across the globe. Updated every 6 hours.</p>
{body}
<section class="w5-cta">
<p><strong>Want more than five?</strong> Explore every country's local headlines on the map — tap ☆ Follow on the countries you care about to see what's new there next time. A new five here every day.</p>
<div class="w5-cta-links"><a class="w5-cta-map" href="/">Explore the map →</a><a class="w5-cta-top" href="/top">All top headlines</a></div>
</section>
</main>
<footer class="w5-foot">Headlines belong to their publishers and link out to the original articles.</footer>
</div>
<script>
(function () {{
  function ga(name, params) {{
    try {{ if (typeof window.gtag === "function") window.gtag("event", name, params || {{}}); }} catch (e) {{}}
  }}
  ga("world5_view", {{ count: {len(items)} }});
  var url = "{canonical}";
  // SMA-1076: header + end-of-list buttons share one handler; placement
  // says which one was used (same world5_share event).
  function share(btn) {{
    var placement = btn.getAttribute("data-w5-share") || "";
    var label = btn.getAttribute("data-label") || btn.textContent;
    btn.setAttribute("data-label", label);
    var done = function (method) {{ ga("world5_share", {{ method: method, placement: placement }}); }};
    if (navigator.share) {{
      navigator.share({{ title: document.title, url: url }}).then(function () {{ done("native"); }}, function () {{}});
      return;
    }}
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      navigator.clipboard.writeText(url).then(function () {{
        btn.textContent = "✓ Link copied";
        setTimeout(function () {{ btn.textContent = label; }}, 2000);
        done("copy");
      }}, function () {{ window.prompt("Copy this link:", url); }});
    }} else {{
      window.prompt("Copy this link:", url);
    }}
  }}
  Array.prototype.forEach.call(document.querySelectorAll("[data-w5-share]"), function (b) {{
    b.addEventListener("click", function () {{ share(b); }});
  }});
  document.addEventListener("click", function (e) {{
    var a = e.target && e.target.closest ? e.target.closest("a.w5-country") : null;
    if (a) ga("world5_country_click", {{ country: a.getAttribute("data-country") || "" }});
  }});
}})();
</script>
</body>
</html>"""
    return HTMLResponse(page, headers={"Cache-Control": HTML_CACHE_PUBLIC})


def _latest_fetched(items):
    """Newest fetched_at among the rendered items, as an aware UTC datetime
    (SMA-741), or None when there are no items/parseable timestamps."""
    latest = None
    for it in items:
        try:
            dt = datetime.fromisoformat(it.get("fetched_at") or "")
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if latest is None or dt > latest:
            latest = dt
    return latest.astimezone(timezone.utc).replace(microsecond=0) if latest else None


def _freshness_stamp(updated):
    """Visible, machine-readable 'Headlines updated <time>' line for country
    and region pages (SMA-741). Empty when there is no timestamp."""
    if updated is None:
        return ""
    label = updated.strftime("%B %-d, %Y, %H:%M UTC")
    return (
        f'<p class="freshness">Headlines updated '
        f'<time datetime="{updated.isoformat()}">{label}</time></p>\n'
    )


def _newsarticle_itemlist(items):
    """ItemList-of-NewsArticle dict (SMA-446) for the rendered items."""
    elements = []
    for pos, it in enumerate(items, start=1):
        item = {"@type": "NewsArticle", "headline": it.get("title") or ""}
        if it.get("url"):
            item["url"] = it["url"]
        when = it.get("published_at") or it.get("fetched_at")
        if when:
            item["datePublished"] = when
        if it.get("source"):
            item["publisher"] = {"@type": "Organization", "name": it["source"]}
        elements.append({"@type": "ListItem", "position": pos, "item": item})
    return {"@type": "ItemList", "itemListElement": elements}


def _jsonld_script(payload):
    # Escape "</" so a headline containing "</script>" can never break out of
    # the script tag (valid JSON escape); "<!--" too (SMA-1048), which would
    # otherwise switch the HTML parser into script-data-escaped state.
    data = (json.dumps(payload, ensure_ascii=False)
            .replace("</", "<\\/").replace("<!--", "\\u003c!--"))
    return '<script type="application/ld+json">\n' + data + "\n</script>"


def _newsarticle_jsonld(items, date_modified=None):
    """NewsArticle structured data for SEO (SMA-446): an ItemList of the ~15
    stories rendered on a /region/<slug> page so search engines can show
    rich results. Capped at the rendered set — no extra payload.
    date_modified (SMA-741) is the same latest-fetch time as the page's
    visible freshness stamp. (Country pages use _country_jsonld, SMA-1048.)"""
    payload = {"@context": "https://schema.org", **_newsarticle_itemlist(items)}
    if date_modified is not None:
        payload["dateModified"] = date_modified.isoformat()
    return _jsonld_script(payload)


SITE_URL = "https://globalnewsmap.net"
ANSWER_LIST_SIZE = 5


def _country_jsonld(slug, label, heading, lead, items, date_modified=None,
                    lang=i18n.DEFAULT_LANG):
    """SMA-1048: schema.org @graph for /country/<slug> — the WebPage (named
    by the answer heading, described by the extractive lead, about the
    country, part of the Global News Map WebSite) plus the SMA-446 ItemList
    of NewsArticle as its mainEntity. With no items the ItemList is omitted
    rather than shipped empty (the page is noindexed anyway, SMA-692).
    SMA-1071: a ?lang= variant names its own URL and language."""
    url = SITE_URL + _country_path(slug, lang)
    website = {"@type": "WebSite", "@id": SITE_URL + "/#website",
               "url": SITE_URL + "/", "name": "Global News Map"}
    page = {
        "@type": "WebPage",
        "@id": url + "#webpage",
        "url": url,
        "name": heading,
        "description": lead,
        "inLanguage": lang,
        "about": {"@type": "Country", "name": label},
        "isPartOf": {"@id": website["@id"]},
    }
    if date_modified is not None:
        page["dateModified"] = date_modified.isoformat()
    graph = [page, website]
    if items:
        itemlist = {"@id": url + "#headlines", **_newsarticle_itemlist(items),
                    "numberOfItems": len(items)}
        if date_modified is not None:
            itemlist["dateModified"] = date_modified.isoformat()
        page["mainEntity"] = {"@id": itemlist["@id"]}
        graph.append(itemlist)
    return _jsonld_script({"@context": "https://schema.org", "@graph": graph})


def _parse_utc(iso):
    try:
        dt = datetime.fromisoformat(iso or "")
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0)


def _plural(n, one, many):
    return f"{n} {one if n == 1 else many}"


def _country_answer(label, region_name, n_sources, items, lang=i18n.DEFAULT_LANG):
    """SMA-1048: (heading, lead) plain text for the country answer block.

    Extractive/template only — counts, outlet names and the newest headline
    all come from `items` (the stories already rendered on the page); no
    model calls. Thin data stays truthful: 0 items never says '0 stories'.
    SMA-1109: rendered in lang from the static i18n answer.* templates
    (label and region_name already in lang); English is unchanged."""
    T = lambda key, **kw: i18n.t(lang, key, **kw)
    heading = T("answer.heading", country=label)
    today = i18n.format_date(lang, datetime.now(timezone.utc))
    where = T("answer.where", country=label, region=region_name) if region_name else label
    if not items:
        outlets = i18n.t_n(lang, "answer.outlets", n_sources)
        return heading, T("answer.empty", date=today, where=where, outlets=outlets)
    publishing = len({it.get("source") for it in items if it.get("source")})
    if publishing and publishing < n_sources:
        from_outlets = T("answer.from_some", p=publishing, n=n_sources)
    elif publishing:
        from_outlets = T("answer.from_all", n=publishing,
                         outlets=i18n.t_n(lang, "answer.outlets", publishing))
    else:
        from_outlets = T("answer.from_any")
    stories = i18n.t_n(lang, "answer.stories", len(items))
    lead = i18n.t_n(lang, "answer.lead", len(items), date=today, stories=stories,
                    where=where, **{"from": from_outlets})
    top = items[0]
    if top.get("title"):
        if top.get("source"):
            lead += T("answer.latest", title=top["title"], source=top["source"])
        else:
            lead += T("answer.latest_nosrc", title=top["title"])
    return heading, lead


def _country_summary(heading, lead, items, updated=None):
    """Answer-shaped summary block for /country/<slug> (SMA-546, SMA-1048).

    Matches how people (and AI assistants) ask — "5 things happening in X
    today": an <h2> question heading, a 1–2 sentence extractive lead, and up
    to five top headlines as a numbered list, each linked to its source
    article (same link target as the story cards below) with the outlet
    named. Rendered as real markup at the top of the story panel (SMA-687)
    so crawlers, no-JS readers, and AI assistants fetching the raw HTML all
    see it; the client's first fetch replaces the panel content as before.
    Everything comes from the same `items` already rendered on the page —
    nothing invented, rendered per request. heading/lead follow the URL's
    language (?lang=, SMA-1109) — the bare URL stays English on every UI
    language, like its head tags. Class names are stable for SMA-1050."""
    top = "".join(
        '<li class="answer-item">'
        f'<a href="{html.escape(it.get("url") or "#", quote=True)}" target="_blank" '
        f'rel="noopener">{html.escape(it.get("title") or "")}</a>'
        + (f' <span class="answer-source">— {html.escape(it["source"])}</span>'
           if it.get("source") else "")
        + "</li>\n"
        for it in items[:ANSWER_LIST_SIZE]
    )
    newest = ""
    if items:
        published = _parse_utc(items[0].get("published_at"))
        # Only when it says something the update stamp doesn't (>= 30 min apart).
        if published and (updated is None or abs(updated - published) >= timedelta(minutes=30)):
            newest = (
                '<p class="freshness">Newest headline published '
                f'<time datetime="{published.isoformat()}">'
                f'{published.strftime("%B %-d, %Y, %H:%M UTC")}</time></p>\n'
            )
    return (
        '<section class="answer-summary" aria-labelledby="answer-heading">\n'
        f'<h2 class="answer-heading" id="answer-heading">{html.escape(heading)}</h2>\n'
        f'<p class="answer-lead">{html.escape(lead)}</p>\n'
        + (f'<ol class="answer-list">\n{top}</ol>\n' if top else "")
        + _freshness_stamp(updated)
        + newest
        + "</section>\n"
    )


def _region_summary(region_name, n_countries, n_sources, source_word, items, updated=None):
    """Answer-friendly summary block for /region/<slug> (SMA-684, GEO).

    Mirrors _country_summary (SMA-546): a single plain-HTML paragraph —
    story count, outlet count, country count, top 3 headlines — rendered as
    real markup at the top of the story panel (SMA-687) so crawlers, no-JS
    readers, and AI assistants fetching raw HTML get an extractable summary. AI Assistant referrals
    engage at ~100% and region pages target the broad queries ('southeast
    asia news') assistants answer, yet they were the only page type without
    the block. Everything comes from the `items` already on the page."""
    today = datetime.now(timezone.utc).strftime("%B %-d, %Y")
    story_word = "story" if len(items) == 1 else "stories"
    country_word = "country" if n_countries == 1 else "countries"
    top = "".join(
        f"<li>{html.escape(it.get('title') or '')}"
        + (f" — {html.escape(it.get('source') or '')}" if it.get("source") else "")
        + "</li>"
        for it in items[:3]
    )
    return (
        '<section class="answer-summary" aria-label="Today\'s summary">\n'
        f"<p>As of {today}, {html.escape(region_name)} has {len(items)} top {story_word} "
        f"from {n_sources} local news {source_word} across {n_countries} {country_word} "
        f"on the Global News Map.</p>\n"
        + (f"<ol>\n{top}\n</ol>\n" if top else "")
        + _freshness_stamp(updated)
        + "</section>\n"
    )


@app.get("/country/{slug}")
def country_page(slug: str, request: Request):
    """Shareable deep link per country (SMA-399): the interactive app shell
    with per-country <title>/meta/OG tags, server-rendered headlines as real
    markup inside the story panel (SMA-687 — previously a <noscript> block),
    and window.GNM_INITIAL_COUNTRY so the client boots straight into the
    country view (map zoom + story panel). The GA4 snippet (when configured)
    fires a normal page_view, so deep-link landings are measurable per URL."""
    country = _SLUG_TO_COUNTRY.get(slug)
    if country is None:
        return HTMLResponse(_country_not_found(slug), status_code=404)
    admin = country["name"]
    label = country.get("label") or admin
    n_sources = len(country.get("sources") or [])
    # SMA-1071: ?lang=<code> overrides the cookie/Accept-Language choice for
    # this request and is self-canonical; an unsupported value is ignored
    # (negotiated language, canonical = the bare URL), so it cannot mint an
    # indexable duplicate. Translation goes through the same i18n.localize
    # path (cache, bot gating, daily pacing) as cookie-language rendering.
    url_lang = _url_lang(request)
    lang = url_lang or _request_lang(request)
    canonical_lang = url_lang or i18n.DEFAULT_LANG
    # SMA-550: query-shaped title — mirrors how people search for country news
    # ("Japan News — Today's Headlines on the News Map"), not the old
    # "headlines today" phrasing nobody types. SMA-1092: a ?lang= variant
    # gets its title/description/OG tags and country name in that language
    # (static templates + CLDR names); the bare URL stays English for every
    # visitor, like its canonical.
    title, description = i18n.country_meta(canonical_lang, admin, label, n_sources)
    local_label = i18n.country_name(canonical_lang, admin, label)
    items = db.get_headlines("country", admin, 15)
    cards = "\n".join(
        _panel_card(it, "country", lang) for it in i18n.localize(items, lang, _ua(request))
    ) or (
        f"<p>No fresh headlines for {html.escape(label)} right now — its local feeds have not published recently.</p>"
    )
    # SMA-687: summary + cards are real markup inside #stories (previously
    # a <noscript> block Googlebot largely ignored).
    updated = _latest_fetched(items)
    _cont, _region = _SLUG_TO_PLACE[slug]
    region_name = _region.get("name") or _region["slug"]
    # SMA-1048: answer-shaped summary (question heading, extractive lead,
    # "5 things" list) + a WebPage/ItemList JSON-LD graph sharing the same text.
    # SMA-1109: in the URL's language, like the head tags (English keeps the
    # taxonomy region; other languages name the localized continent).
    where_name = (region_name if canonical_lang == i18n.DEFAULT_LANG
                  else i18n.t(canonical_lang, "cont." + _cont["slug"]))
    heading, lead = _country_answer(local_label, where_name, n_sources, items,
                                    lang=canonical_lang)
    stories_html = _country_summary(heading, lead, items, updated) + cards
    # SMA-505: server-rendered breadcrumb + prev/next links. Real <a> tags
    # (the client's breadcrumb is buttons, invisible to crawlers) so organic
    # landings have an onward path and crawlers can follow country pages.
    # SMA-1109: the page's <h1> names the country and today's headlines in
    # the URL's language. It sits above the nav (outside #stories, which the
    # client's first fetch replaces) so it survives JS rendering.
    page_h1 = i18n.t(canonical_lang, "answer.h1", country=local_label)
    nav = _country_nav(slug)
    # SMA-692: a country with no fresh stories is delisted — noindex the
    # page (it is also out of the sitemap) instead of presenting stale or
    # empty content as a live news page.
    head_extra = _country_jsonld(slug, local_label, heading, lead, items, updated,
                                 lang=canonical_lang)
    # SMA-1069: RSS autodiscovery for this country's feed.
    head_extra += (
        '\n<link rel="alternate" type="application/rss+xml" '
        f'title="{html.escape(label, quote=True)} news — Global News Map" '
        f'href="/country/{slug}/feed.xml">'
    )
    if not items:
        head_extra += '\n<meta name="robots" content="noindex">'
    elif config.TRANSLATION_ENABLED:
        head_extra += _hreflang_links(slug)
    return _html(
        _app_page(
            title=title,
            description=description,
            canonical_path=_country_path(slug, canonical_lang),
            initial_country=admin,
            body_prefix=nav,
            page_heading=page_h1,
            head_extra=head_extra,
            # The client re-titles the panel with the taxonomy label on boot;
            # matching it avoids a visible name flip (SMA-1092: head only).
            panel_title=label,
            panel_meta=f"{i18n.t(lang, 'stories', n=len(items))} · {region_name}",
            stories_html=stories_html,
            lang=lang,
            # The switcher shows the URL's language when ?lang= set it.
            lang_pref=url_lang or request.cookies.get(i18n.COOKIE_NAME),
        ),
        lang,
    )


def _region_nav(cont, region):
    """Server-rendered breadcrumb + prev/next pager for /region/<slug>
    (SMA-511). Mirrors _country_nav (SMA-505): real <a> tags so organic
    landings have an onward path and crawlers can follow the region pages."""
    siblings = cont.get("regions", [])
    idx = next(i for i, r in enumerate(siblings) if r["slug"] == region["slug"])
    prev_r = siblings[idx - 1] if idx > 0 else None
    next_r = siblings[idx + 1] if idx < len(siblings) - 1 else None

    def region_link(r, rel_text):
        return (
            f'<a class="crumb" href="/region/{r["slug"]}" rel="{rel_text}">'
            f"{html.escape(rel_text.title(), quote=True)} · {html.escape(r.get('name') or r['slug'])}</a>"
        )

    pager = ""
    if prev_r or next_r:
        parts = []
        if prev_r:
            parts.append(region_link(prev_r, "prev"))
        parts.append(f'<span class="crumb current">{html.escape(region.get("name") or region["slug"])}</span>')
        if next_r:
            parts.append(region_link(next_r, "next"))
        pager = (
            '<span class="pager" aria-label="More regions on this continent">'
            + '<span class="crumb-sep">|</span>'.join(parts)
            + "</span>"
        )
    return (
        '<nav class="country-nav" aria-label="Region navigation">'
        '<span class="breadcrumb">'
        '<a class="crumb" href="/">🌐 World</a>'
        '<span class="crumb-sep">›</span>'
        f'<span class="crumb current">{html.escape(cont.get("name") or cont["slug"])}</span>'
        '<span class="crumb-sep">›</span>'
        f'<span class="crumb current">{html.escape(region.get("name") or region["slug"])}</span>'
        "</span>"
        + pager
        + "</nav>"
    )


@app.get("/region/{slug}")
def region_page(slug: str, request: Request):
    """Shareable deep link per region (SMA-511): same pattern as the
    /country/<slug> pages (SMA-399) — the interactive app shell with
    per-region <title>/meta/OG tags, a <noscript> server-rendered headline
    list for crawlers and no-JS readers, and window.GNM_INITIAL_REGION so
    the client boots straight into the region view. Region-level pages target
    the broad queries people type (e.g. 'southeast asia news'); organic
    search sessions engage at 60% (6 of 10 in the 7d before launch)."""
    place = _SLUG_TO_REGION.get(slug)
    if place is None:
        return HTMLResponse(_region_not_found(slug), status_code=404)
    cont, region = place
    region_name = region.get("name") or slug
    countries = region.get("countries", [])
    n_countries = len(countries)
    n_sources = sum(len(c.get("sources") or []) for c in countries)
    source_word = "outlet" if n_sources == 1 else "outlets"
    # SMA-550: query-shaped title, mirroring the /country/<slug> pages.
    title = f"{region_name} News — Today's Headlines on the News Map"
    # SMA-866: the snippet read "…across 5 countries in Caribbean" — broken
    # grammar for region names that need "the" (Caribbean, Nordics, Levant,
    # Gulf States) and no hint of which countries are covered. Lead with
    # "<Region> news" (the query) and name the countries instead.
    names = [_country_label(c) for c in countries]
    if len(names) > 5:
        names = names[:4] + [f"{len(names) - 4} more countries"]
    where = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    description = (
        f"Today's top {region_name} news from {n_sources} local {source_word} "
        f"in {where}, updated every 6 hours by the Global News Map."
    )
    lang = _request_lang(request)
    items = db.get_headlines("region", slug, 15)
    cards = "\n".join(
        _panel_card(it, "region", lang) for it in i18n.localize(items, lang, _ua(request))
    ) or (
        f"<p>No fresh headlines for {html.escape(region_name)} right now — local feeds across the region have not published recently.</p>"
    )
    # SMA-687: summary + cards as real markup inside #stories (previously
    # a <noscript> block); the region answer-summary ships with them.
    updated = _latest_fetched(items)
    stories_html = (
        _region_summary(region_name, n_countries, n_sources, source_word, items, updated)
        + cards
        + '\n<p><a href="/">Back to the interactive world map</a></p>\n'
    )
    nav = _region_nav(cont, region)
    # SMA-692: same delisting rule as country pages.
    head_extra = _newsarticle_jsonld(items, updated)
    if not items:
        head_extra += '\n<meta name="robots" content="noindex">'
    return _html(
        _app_page(
            title=title,
            description=description,
            canonical_path="/region/" + slug,
            initial_region=(cont["slug"], region["slug"]),
            body_prefix=nav,
            head_extra=head_extra,
            panel_title=region_name,
            panel_meta=(
                f"{i18n.t(lang, 'stories', n=len(items))} · {n_countries} "
                f"{'country' if n_countries == 1 else 'countries'}"
            ),
            stories_html=stories_html,
            lang=lang,
            lang_pref=request.cookies.get(i18n.COOKIE_NAME),
        ),
        lang,
    )


def _region_not_found(slug):
    safe = html.escape(slug)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Region not found — Global News Map</title>
<meta name="robots" content="noindex">
<style>
body {{ font-family: system-ui, sans-serif; max-width: 640px; margin: 0 auto; padding: 48px 16px; color: #1a1a1a; }}
a {{ color: #0b5fff; }}
</style>
</head>
<body>
<h1>🌐 Hmm, no region page for “{safe}”</h1>
<p>That link doesn’t match any of the {REGION_COUNT} regions on the map. It may be a typo, or the page moved.</p>
<p><a href="/">Back to the world map</a> · <a href="/top">Today’s top headlines</a></p>
</body>
</html>"""


def _country_not_found(slug):
    safe = html.escape(slug)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Country not found — Global News Map</title>
<meta name="robots" content="noindex">
<style>
body {{ font-family: system-ui, sans-serif; max-width: 640px; margin: 0 auto; padding: 48px 16px; color: #1a1a1a; }}
a {{ color: #0b5fff; }}
</style>
</head>
<body>
<h1>🌐 Hmm, no country page for “{safe}”</h1>
<p>That link doesn’t match any of the {COUNTRY_COUNT} countries on the map. It may be a typo, or the page moved.</p>
<p><a href="/">Back to the world map</a> · <a href="/top">Today’s top headlines</a></p>
</body>
</html>"""


STORY_ID_RE = re.compile(r"^[0-9]{1,18}$")
DEFAULT_OG_IMAGE = "https://globalnewsmap.net/static/og-image.png"


def _truncate_words(text, limit):
    """text cut to <= limit chars at a word boundary, with an ellipsis."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.-—")
    return (cut or text[:limit]) + "…"


def _story_description(story, country_label):
    """SMA-1051: OG/meta description for /story/<id>. The summary (cut at a
    word boundary) plus "— <outlet>, <country>", so the outlet and country
    are identifiable in the preview; without a summary, a fallback naming
    them."""
    source = (story.get("source") or "").strip()
    where = ", ".join(x for x in (source, country_label) if x)
    summary = (story.get("summary") or "").strip()
    if summary:
        suffix = f" — {where}" if where else ""
        return _truncate_words(summary, max(120, 200 - len(suffix))) + suffix
    origin = " · ".join(x for x in (source, country_label) if x)
    return f"From {origin} — via Global News Map" if origin else "Via Global News Map"


def _story_image(story):
    """The stored story image when it is a usable absolute http(s) URL."""
    img = (story.get("image_url") or "").strip()
    try:
        parsed = urlparse(img)
    except ValueError:
        return None
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return img
    return None


def _story_page(story, lang):
    """SSR landing page for one shared story (SMA-1051). Standalone (not the
    map shell) so the recipient sees the story at once and it never vanishes
    behind a panel refetch. Carries story-specific OG/Twitter tags."""
    sid = story["id"]
    admin = story.get("country") or ""
    slug = country_slug(admin) if admin else ""
    cfg_country = _SLUG_TO_COUNTRY.get(slug)
    country_label = _country_label(cfg_country) if cfg_country else admin
    title = story.get("title") or ""
    source = story.get("source") or ""
    description = _story_description(story, country_label)
    canonical = f"https://globalnewsmap.net/story/{sid}"
    image = _story_image(story)
    a = lambda v: html.escape(str(v or ""), quote=True)
    if image:
        image_tags = (
            f'<meta property="og:image" content="{a(image)}">\n'
            f'<meta property="og:image:alt" content="{a(title)}">\n'
            f'<meta name="twitter:image" content="{a(image)}">\n'
        )
    else:
        image_tags = (
            f'<meta property="og:image" content="{DEFAULT_OG_IMAGE}">\n'
            '<meta property="og:image:width" content="1200">\n'
            '<meta property="og:image:height" content="630">\n'
            '<meta property="og:image:alt" content="Global News Map — today\'s headlines from '
            f'{FEED_COUNT} local news outlets across {COUNTRY_COUNT} countries">\n'
            f'<meta name="twitter:image" content="{DEFAULT_OG_IMAGE}">\n'
        )
    when_iso = story.get("published_at") or story.get("fetched_at") or ""
    when = _rel_time(when_iso, lang)
    when_html = f'<time datetime="{a(when_iso)}" title="{a(when_iso)}">{html.escape(when)}</time>' if when else ""
    country_html = (
        f'<a class="story-country" href="/country/{slug}">{html.escape(country_label)}</a>'
        if cfg_country else (f"<span>{html.escape(country_label)}</span>" if country_label else "")
    )
    source_html = f'<span class="story-source">{html.escape(source)}</span>' if source else ""
    image_html = (
        f'<img class="story-image" src="{a(image)}" alt="" loading="lazy" '
        'referrerpolicy="no-referrer" onerror="this.remove()">'
        if image else ""
    )
    summary = story.get("summary") or ""
    summary_html = f'<p class="story-summary">{html.escape(summary)}</p>' if summary else ""
    raw_url = story.get("url") or "#"
    cta = (i18n.t(lang, "read_full_at", source=html.escape(source)) if source
           else i18n.t(lang, "read_full"))
    more_html = (
        f'<a href="/country/{slug}">More headlines from {html.escape(country_label)} →</a> · '
        if cfg_country else ""
    )
    page_title = title + (f" — {source}" if source else "") + " | Global News Map"
    ga = ga4_snippet(config.GA_MEASUREMENT_ID) if config.GA_MEASUREMENT_ID else ""
    copied = json.dumps(i18n.t(lang, "copied"), ensure_ascii=False).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(page_title)}</title>
<meta name="description" content="{a(description)}">
<meta name="robots" content="noindex">
<link rel="canonical" href="{canonical}">
<meta property="og:type" content="article">
<meta property="og:site_name" content="Global News Map">
<meta property="og:title" content="{a(title)}">
<meta property="og:description" content="{a(description)}">
<meta property="og:url" content="{canonical}">
{image_tags}<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{a(title)}">
<meta name="twitter:description" content="{a(description)}">
<link rel="stylesheet" href="/static/style.css?v={_asset_version("style.css")}">
{PWA_HEAD}
{ga}
</head>
<body>
<header class="topbar">
  <a class="brand story-home" href="/"><span class="globe" aria-hidden="true">🌐</span><h1>Global News Map</h1></a>
</header>
<main class="story-page">
<article class="story story-landing" data-source="{a(source)}">
<div class="meta">{country_html}{source_html}{when_html}</div>
<h2><a href="{a(raw_url)}" target="_blank" rel="noopener">{html.escape(title)}</a></h2>
{image_html}
{summary_html}
<div class="story-cta"><a href="{a(raw_url)}" target="_blank" rel="noopener">{cta} →</a>{_share_button(story, lang)}</div>
</article>
<p class="story-more">{more_html}<a href="/">Explore today's headlines on the world news map</a></p>
</main>
<script>
(function () {{
  // SMA-1051: share again — same Web Share / clipboard flow as app.js.
  var b = document.querySelector("[data-share-id]");
  if (!b) return;
  var label = b.textContent;
  function done(method) {{
    var p = {{ level: "story", source: b.getAttribute("data-share-source") || "",
      country: b.getAttribute("data-share-country") || "", method: method }};
    try {{ if (typeof window.gtag === "function") window.gtag("event", "share_story", p); }} catch (e) {{}}
    try {{
      var sid = window.sessionStorage.getItem("gnm_session_id");
      if (sid && navigator.sendBeacon) navigator.sendBeacon("/api/events",
        JSON.stringify({{ session_id: sid, event: "share_story", props: p }}));
    }} catch (e) {{}}
  }}
  function copy(url) {{
    if (!navigator.clipboard || !navigator.clipboard.writeText) return;
    navigator.clipboard.writeText(url).then(function () {{
      done("clipboard");
      b.textContent = {copied};
      setTimeout(function () {{ b.textContent = label; }}, 1800);
    }}).catch(function () {{}});
  }}
  b.addEventListener("click", function () {{
    var url = window.location.origin + "/story/" + b.getAttribute("data-share-id");
    var text = [b.getAttribute("data-share-source"), b.getAttribute("data-share-country")]
      .filter(Boolean).join(" · ");
    try {{
      if (navigator.share) {{
        navigator.share({{ title: b.getAttribute("data-share-title") || "", text: text, url: url }})
          .then(function () {{ done("web_share"); }})
          .catch(function (err) {{ if (!err || err.name !== "AbortError") copy(url); }});
        return;
      }}
      copy(url);
    }} catch (e) {{}}
  }});
}})();
</script>
</body>
</html>"""


def _story_not_found():
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Story not found — Global News Map</title>
<meta name="robots" content="noindex">
<style>
body { font-family: system-ui, sans-serif; max-width: 640px; margin: 0 auto; padding: 48px 16px; color: #1a1a1a; }
a { color: #0b5fff; }
</style>
</head>
<body>
<h1>🌐 This story is no longer on the map</h1>
<p>Headlines rotate as feeds publish, so older stories drop off. The link may also be mistyped.</p>
<p><a href="/">Back to the world map</a> · <a href="/top">Today’s top headlines</a></p>
</body>
</html>"""


@app.get("/story/{story_id}")
def story_page(story_id: str, request: Request):
    """Shareable per-story landing page (SMA-1051): what a shared story link
    opens, with that story's title/outlet/country/image in its OG and
    Twitter tags so Messenger/social previews show the story. Unknown,
    pruned or malformed ids get a friendly noindex 404."""
    story = db.get_headline_by_id(int(story_id)) if STORY_ID_RE.match(story_id) else None
    if story is None:
        return HTMLResponse(_story_not_found(), status_code=404)
    lang = _request_lang(request)
    return _html(_story_page(story, lang), lang)


@app.get("/api/hierarchy")
def get_hierarchy(lang: str = Query(None)):
    """Continent > region > country taxonomy with map positions and story counts.
    SMA-829: ?lang= localizes continent names (translation on only)."""
    lang = _api_lang(lang)
    counts = db.get_country_counts()
    continents = []
    for cont in config.CONTINENTS:
        regions = []
        for region in cont.get("regions", []):
            rpos = config.region_pos(region.get("countries", []))
            countries = []
            for country in region.get("countries", []):
                name = country["name"]
                cpos = config.country_pos(name)
                countries.append(
                    {
                        "name": name,
                        "label": country.get("label") or name,
                        "lat": cpos[1] if cpos else None,
                        "lon": cpos[0] if cpos else None,
                        "stories": counts.get(name, 0),
                        "sources": [s["name"] for s in country.get("sources", []) or []],
                    }
                )
            regions.append(
                {
                    "slug": region["slug"],
                    "name": region["name"],
                    "lat": rpos[1] if rpos else None,
                    "lon": rpos[0] if rpos else None,
                    "countries": countries,
                }
            )
        continents.append(
            {
                "slug": cont["slug"],
                "name": (
                    i18n.STRINGS.get(lang, {}).get("cont." + cont["slug"], cont["name"])
                    if lang else cont["name"]
                ),
                "lat": cont["lat"],
                "lon": cont["lon"],
                "regions": regions,
            }
        )
    return {"continents": continents}


@app.get("/api/headlines")
def get_headlines(
    continent: str = Query(None),
    region: str = Query(None),
    country: str = Query(None),
    limit: int = Query(12, ge=1, le=50),
    lang: str = Query(None),
    request: Request = None,
):
    """Headlines at any taxonomy level. `region` also accepts a continent slug
    (backwards compatibility with pre-SMA-360 clients). SMA-829: ?lang= adds
    title_translated/title_lang (translation on only; `title` stays original)."""
    items = _headlines_for(continent, region, country, limit)
    lang = _api_lang(lang)
    return i18n.localize(items, lang, _ua(request)) if lang else items


def _headlines_for(continent, region, country, limit):
    if country:
        return db.get_headlines("country", country, limit)
    if region:
        if region in CONTINENT_SLUGS:
            return db.get_headlines("continent", region, limit)
        return db.get_headlines("region", region, limit)
    if continent:
        if continent not in CONTINENT_SLUGS:
            raise HTTPException(status_code=404, detail="unknown continent")
        return db.get_headlines("continent", continent, limit)
    raise HTTPException(status_code=400, detail="pass continent, region or country")


@app.get("/api/top-headlines")
def get_top_headlines(limit: int = Query(15, ge=1, le=50), lang: str = Query(None),
                      request: Request = None):
    """Most recent headlines across all continents (world view)."""
    items = db.get_top_headlines(limit)
    lang = _api_lang(lang)
    return i18n.localize(items, lang, _ua(request)) if lang else items


def is_url_like(q: str) -> bool:
    """SMA-795: True when the query is a pasted URL, not a search term.

    A visitor pasting https://holdonangola.com/ into the search box can
    never match a headline, and logging it pollutes the failed-search
    aggregate (SMA-714) with non-queries. Matches an explicit scheme, or
    a bare domain with an optional path (www. prefix optional).
    """
    q = q.strip().lower()
    if "://" in q:
        return True
    return re.match(r"^(www\.)?[a-z0-9-]+(\.[a-z0-9-]+)+(/\S*)?$", q) is not None


@app.get("/api/search")
def search(q: str = Query("", max_length=80), limit: int = Query(8, ge=1, le=20),
           lang: str = Query(None), request: Request = None):
    """SMA-691: headline topic search behind the search box's Stories
    group. Short/blank queries return nothing (place search is
    client-side)."""
    q = q.strip()
    if len(q) < 2:
        return []
    results = db.search_headlines(q, limit)
    is_head = request is not None and request.scope.get(HEAD_SCOPE_KEY)
    if not results and not is_url_like(q) and not is_head:
        # SMA-714: record the dead-end term for the daily-loop readout
        # (GA's search_no_results carries no readable query text).
        # SMA-795: URL-like queries are excluded — they are pastes, not
        # failed terms, and would pollute the aggregate.
        # SMA-956: only zero-result searches count; near-match fallbacks
        # (SMA-893/917) return stories, so they are no longer dead ends.
        # SMA-1036: a HEAD probe is not a visitor's search — not recorded.
        db.record_failed_search(q)
    lang = _api_lang(lang)
    return i18n.localize(results, lang, _ua(request)) if lang else results


@app.get("/api/status")
def get_status():
    st = db.get_status()
    health = db.get_feed_health()
    cadences = _feed_cadences()
    extra = {}
    if config.TRANSLATION_ENABLED:
        # SMA-829: month-to-date provider characters vs the spend ceiling.
        extra["translation"] = i18n.usage()
    return {
        "continents": st["continents"],
        "total_count": st["total_count"],
        "last_fetched": st["last_fetched"],
        "crawl": "every-6-hours-staggered",
        "server_time": datetime.now(timezone.utc).isoformat(),
        # SMA-714: top failed story-search terms (first-party aggregate;
        # GA's search_no_results carries no readable query text).
        "failed_searches": db.get_failed_searches(),
        # SMA-692: per-feed health (last success, item count, newest entry)
        # so dead or stale feeds are visible instead of silently leaving
        # countries serving years-old stories.
        # SMA-713: `ok` means the LAST attempt succeeded (the old
        # ever-succeeded count overstated health), and `stale` counts
        # feeds fetching fine but frozen (newest entry older than the
        # 7-day fallback window; undated feeds are not counted stale).
        # SMA-1042: a cadence-annotated feed (e.g. a weekly) within its
        # grace window is expected quiet, not stale.
        "feed_health": {
            "total": len(health),
            "ok": sum(
                1 for h in health
                if h.get("last_error") is None
                and h.get("last_success")
                and h.get("last_success") == h.get("last_attempt")
            ),
            "stale": sum(
                1 for h in health
                if h.get("last_error") is None
                and h.get("newest_entry_at")
                and h["newest_entry_at"]
                < (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
                and not _within_cadence_grace(h, cadences)
            ),
            "feeds": health,
            "content_age": _content_age(health, cadences=cadences),
        },
        **extra,
    }


CONTENT_AGE_HOURS = 48
# SMA-1042: how long a cadence-annotated feed may go quiet before it counts
# as old/stale. A weekly that misses one issue is ~14d quiet; 10d flags that
# with margin while covering the normal gap between issues.
CADENCE_GRACE_HOURS = {"weekly": 240}


def _feed_cadences():
    """SMA-1042: feed URL -> declared sources.yaml cadence."""
    return {f["url"]: f["cadence"] for f in config.iter_feeds() if f.get("cadence")}


def _age_h(iso, now):
    try:
        dt = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return round((now - dt).total_seconds() / 3600)


def _within_cadence_grace(h, cadences, now=None):
    """SMA-1042: True when the health row's feed declares a cadence and its
    newest item is still inside that cadence's grace window."""
    grace = CADENCE_GRACE_HOURS.get((cadences or {}).get(h.get("url")))
    if grace is None:
        return False
    age = _age_h(h.get("newest_entry_at"), now or datetime.now(timezone.utc))
    return age is not None and age <= grace


def _content_age(health, now=None, cadences=None):
    """SMA-1007: content freshness, separate from fetch success. Among
    feeds whose last fetch succeeded: `old` lists feeds whose newest dated
    item is older than 48h; `undated` lists feeds whose items are mostly
    undated (no usable pubDate, or no dated item at all), so a stuck
    newest_entry_at there means missing dates, not a frozen feed. A feed
    is in at most one list; failing feeds belong to ok/last_error.
    SMA-1042: `cadences` maps feed URL -> declared cadence (see
    _feed_cadences). A weekly older than 48h but inside its grace window
    goes to `expected_quiet` instead of `old`; past the grace it is in
    `old` with its cadence noted. Feeds without a cadence are unaffected."""
    now = now or datetime.now(timezone.utc)
    cadences = cadences or {}

    def age_h(iso):
        return _age_h(iso, now)

    old, undated, expected_quiet = [], [], []
    for h in health:
        if h.get("last_error") is not None or not h.get("last_success"):
            continue
        items = h.get("last_item_count") or 0
        n_undated = h.get("undated_item_count")
        newest = age_h(h.get("newest_entry_at"))
        if newest is None or (n_undated is not None and n_undated * 2 > items):
            undated.append({"name": h.get("name"), "undated": n_undated,
                            "items": items, "newest_age_h": newest})
        elif newest > CONTENT_AGE_HOURS:
            cadence = cadences.get(h.get("url"))
            entry = {"name": h.get("name"), "age_h": newest}
            if cadence:
                entry["cadence"] = cadence
            if _within_cadence_grace(h, cadences, now):
                expected_quiet.append(entry)
            else:
                old.append(entry)
    old.sort(key=lambda f: -f["age_h"])
    expected_quiet.sort(key=lambda f: -f["age_h"])
    return {
        "threshold_hours": CONTENT_AGE_HOURS,
        "old_count": len(old),
        "old": old,
        "undated_count": len(undated),
        "undated": undated,
        "expected_quiet_count": len(expected_quiet),
        "expected_quiet": expected_quiet,
    }


@app.post("/api/events", status_code=204)
async def post_event(request: Request):
    """SMA-816: anonymous per-session event beacon (see app/sessions.py).
    Always 204 — analytics must never surface an error to the visitor;
    invalid or non-allow-listed events are dropped silently."""
    body = await request.body()
    if len(body) <= sessions.MAX_BODY_BYTES:
        try:
            parsed = sessions.parse_event(json.loads(body))
        except (ValueError, UnicodeDecodeError):
            parsed = None
        if parsed:
            await run_in_threadpool(sessions.record_event, *parsed)
    return Response(status_code=204)


@app.get("/api/analytics/sessions")
def get_analytics_sessions(limit: int = Query(25, ge=1, le=100),
                           human: bool = Query(False)):
    """SMA-816: last N sessions as ordered event sequences + stage reach.
    Read by analytics/sessions_report.py. SMA-918: every session carries a
    bot_like flag; ?human=1 returns the last N human-like sessions instead
    (default shape and selection unchanged)."""
    return JSONResponse(
        sessions.get_sessions(limit, human_only=human),
        headers={"Cache-Control": "no-store"},
    )


# Rate limit for POST /api/refresh (SMA-392): a full crawl is the most
# expensive operation on the box and the likeliest path to getting the egress
# IP blocked by source sites (cf. the SMA-369 Saudi Arabia block). Caddy
# proxies all traffic, so per-IP keying is meaningless — use a global cooldown.
_refresh_cooldown_s = 600
_refresh_lock = threading.Lock()
_last_refresh_trigger = 0.0


@app.post("/api/refresh")
def trigger_refresh(background_tasks: BackgroundTasks):
    global _last_refresh_trigger
    with _refresh_lock:
        now = time.monotonic()
        if now - _last_refresh_trigger < _refresh_cooldown_s:
            retry_after = int(_refresh_cooldown_s - (now - _last_refresh_trigger))
            return JSONResponse(
                {"detail": "a refresh was triggered recently; try again later"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        _last_refresh_trigger = now
    background_tasks.add_task(run_crawl)
    return {"status": "refresh started"}
