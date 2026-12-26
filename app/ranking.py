"""Headline scoring (SMA-1054): recency decay + feed-category adjustments.

Before SMA-1054 panels were a pure recency sort, so a 1h-old opinion column
or a minor incident outranked a 6h-old front-page national story. Feeds
already say which section a story belongs to (RSS/Atom <category>); the
crawler now stores those tags and this module turns them into a score.

Score, in half-lives (higher = better):

    score = -age_hours / HALF_LIFE_HOURS        # recency decay
            + prominence + section              # category adjustments
            + extra                             # pluggable terms

i.e. log2 of an exponential decay with an 18h half-life, so every
adjustment reads as "this story counts as N x 18h younger/older". With no
categories the score is monotone in age, so uncategorized feeds keep their
old recency order exactly. `extra` is where future terms plug in (the
cross-source corroboration bonus, SMA-1054 PR C).

Opinion pieces are not just penalized: `is_opinion` rows are held out of a
panel's main selection and only backfill when the pool runs short, so they
never take a top slot but a thin country still shows something.

Matching is accent-insensitive (NFKD fold, lowercase) and token based:
each category is split into alphanumeric tokens; a vocabulary entry
matches when its token sequence appears in the category's tokens (so "une"
matches "À la une" but not "Tribune"). WHOLE_ONLY entries are generic
words that only count when they are the entire category.
"""
import math
import re
import unicodedata
from datetime import datetime, timezone

HALF_LIFE_HOURS = 18.0

# Adjustments in half-lives (1.0 == 18 hours of recency).
OPINION_PENALTY = -3.0
PROMINENCE_BOOST = 1.0
SECTION_WEIGHTS = {
    "national": 0.5,    # national news, politics, economy
    "incident": -0.3,   # police blotter / sucesos
    "sport": -1.0,
    "entertainment": -1.0,
}

MAX_CATEGORIES = 10
MAX_CATEGORY_LEN = 60

# --- Vocabulary (accent-folded, lowercase) ---------------------------------
OPINION_TERMS = {
    "opinion", "opiniones", "opinion pieces", "opiniao", "opinioes",
    "editorial", "editoriales", "editoriais", "editoriaux", "editorials",
    "articulos", "articulo de opinion", "articulistas",
    "columna", "columnas", "columnistas", "columnista",
    "column", "columns", "columnist", "columnists", "colunas", "colunistas",
    "chronique", "chroniques", "tribune", "tribunes",
    "op ed", "oped", "commentary", "comment is free",
    "cartas al director", "letters to the editor", "punto de vista",
    "blog", "blogs",
}
PROMINENCE_TERMS = {
    "portada", "titular principal", "titulares", "front page", "frontpage",
    "top stories", "top story", "top news", "destaque", "destaques",
    "manchete", "manchetes", "a la une", "noticias principales",
    "lo mas importante", "headlines",
}
PROMINENCE_WHOLE_ONLY = {"une", "principal", "principales", "headline",
                         "destacado", "destacadas", "destacados", "featured"}
SECTION_TERMS = {
    "national": {
        "nacional", "nacionales", "national", "nacion", "pais", "nation",
        "politica", "politicas", "politics", "political", "politique",
        "economia", "economy", "economie", "economics", "finanzas",
        "gobierno", "government", "elecciones", "elections", "congreso",
        "parlamento", "parliament",
    },
    "incident": {
        "sucesos", "suceso", "policiales", "policial", "judiciales",
        "nota roja", "faits divers", "crime", "crimes", "policia", "seguridad",
        "accidentes", "transito", "violencia",
    },
    "sport": {
        "deportes", "deporte", "deportivo", "sport", "sports", "esporte",
        "esportes", "futbol", "futebol", "football", "soccer", "beisbol",
        "baseball", "basketball", "baloncesto",
    },
    "entertainment": {
        "entretenimiento", "entertainment", "espectaculos", "espetaculos",
        "farandula", "celebridades", "celebrities", "celebrity", "showbiz",
        "cine", "musica", "tv", "television", "gente", "people",
        "estilo de vida", "lifestyle", "divertissement", "cultura leve",
        "variedades", "horoscopo",
    },
}


def fold(text):
    """Lowercase, strip accents, collapse whitespace."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.lower().split())


def _tokens(text):
    return re.findall(r"[a-z0-9]+", fold(text))


def _phrase_tokens(vocab):
    return [tuple(_tokens(t)) for t in vocab]


_OPINION = _phrase_tokens(OPINION_TERMS)
_PROMINENCE = _phrase_tokens(PROMINENCE_TERMS)
_SECTIONS = {k: _phrase_tokens(v) for k, v in SECTION_TERMS.items()}


def _has_phrase(tokens, phrases):
    n = len(tokens)
    for p in phrases:
        k = len(p)
        if k and any(tuple(tokens[i:i + k]) == p for i in range(n - k + 1)):
            return True
    return False


# --- Storage format ---------------------------------------------------------
def normalize_categories(raw):
    """Feed tag strings -> stored form: lowercased, whitespace-collapsed,
    deduped (first wins), '|' removed, pipe-joined. Accents are kept (they
    are folded at match time). Returns None when there are no usable tags,
    so the column stays NULL exactly like pre-SMA-1054 rows."""
    out, seen = [], set()
    for c in raw or ():
        if not isinstance(c, str):
            continue
        c = " ".join(c.replace("|", " ").lower().split())[:MAX_CATEGORY_LEN].strip()
        if c and c not in seen:
            seen.add(c)
            out.append(c)
        if len(out) >= MAX_CATEGORIES:
            break
    return "|".join(out) or None


def entry_categories(entry):
    """feedparser entry -> normalized category string (or None). feedparser
    maps RSS <category> and Atom <category term label> into entry.tags;
    the label is kept alongside the term when they differ (Atom terms are
    often slugs like 'nacionales', labels the display name)."""
    raw = []
    for tag in entry.get("tags") or ():
        try:
            term, label = tag.get("term"), tag.get("label")
        except AttributeError:
            continue
        for v in (term, label):
            if isinstance(v, str) and v.strip():
                raw.append(v)
    return normalize_categories(raw)


def split_categories(stored):
    return [c for c in (stored or "").split("|") if c]


# --- Classification ---------------------------------------------------------
def classify(stored):
    """Stored categories -> {'opinion': bool, 'prominent': bool,
    'sections': set of SECTION_WEIGHTS keys}."""
    opinion = prominent = False
    sections = set()
    for cat in split_categories(stored):
        toks = _tokens(cat)
        if not toks:
            continue
        if _has_phrase(toks, _OPINION):
            opinion = True
        if _has_phrase(toks, _PROMINENCE) or " ".join(toks) in PROMINENCE_WHOLE_ONLY:
            prominent = True
        for name, phrases in _SECTIONS.items():
            if _has_phrase(toks, phrases):
                sections.add(name)
    return {"opinion": opinion, "prominent": prominent, "sections": sections}


def is_opinion(row):
    return classify(row.get("categories"))["opinion"]


def category_adjustment(stored):
    """Sum of category terms in half-lives. Distinct section groups add up
    (e.g. 'Deportes|Nacional' = national sport = -0.5)."""
    c = classify(stored)
    adj = sum(SECTION_WEIGHTS[s] for s in c["sections"])
    if c["prominent"]:
        adj += PROMINENCE_BOOST
    if c["opinion"]:
        adj += OPINION_PENALTY
    return adj


def _parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def age_hours(row, now):
    dt = _parse_iso(row.get("published_at")) or _parse_iso(row.get("fetched_at"))
    if dt is None:
        return math.inf
    return max(0.0, (now - dt).total_seconds() / 3600.0)


def score(row, now=None, extra=0.0):
    """Headline score in half-lives (see module docstring). `extra` is the
    hook for additional terms such as corroboration."""
    now = now or datetime.now(timezone.utc)
    age = age_hours(row, now)
    if age == math.inf:
        return -math.inf
    return -age / HALF_LIFE_HOURS + category_adjustment(row.get("categories")) + extra


def rank(rows, now=None, extra=None):
    """Stable sort by score, best first. Ties keep the incoming (recency)
    order. `extra` is an optional row -> float term function."""
    now = now or datetime.now(timezone.utc)
    return sorted(
        rows,
        key=lambda r: -score(r, now, extra(r) if extra else 0.0),
    )
