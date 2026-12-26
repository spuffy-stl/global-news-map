"""Cross-source corroboration (SMA-1054 PR C).

A story that two or more distinct outlets in the same country are running
is more likely to be the national story of the moment than one outlet's
scoop, so it gets a boost through ranking.rank's `extra` hook. The same
clustering also merges near-duplicates: the panel shows one representative
per cluster instead of the same story three times from three feeds.

Title similarity (titles are folded with ranking.fold, so accent/case/
punctuation-insensitive):

  - tokens are words and whole numbers ("5.8", "2027", "9,600" stay one
    token, "2-1" is two); es/en/fr/pt stopwords, generic headline filler
    ("dice", "says", "tras") and the country's own name are dropped, and a
    trailing plural "s" is stripped from words of 4+ letters;
  - two titles match when they share >= MIN_SHARED tokens AND the overlap
    coefficient |A&B| / min(|A|,|B|) >= MIN_OVERLAP AND Jaccard
    |A&B| / |A or B| >= MIN_JACCARD. Rewrites of one wire story ("Asamblea
    aprueba presupuesto 2027 de $9,600 millones" / "Asamblea Legislativa
    aprueba presupuesto 2027 por ...") score overlap ~1.0, Jaccard ~0.8;
    looser paraphrases ("Sismo de magnitud 5.8 sacude la costa" / "Sismo de
    5.8 sacude costa salvadorena") overlap 0.8, Jaccard 0.67. Distinct
    stories sharing a place name or a team ("Incendio en San Salvador..." /
    "Tiroteo en San Salvador...") share 1-2 tokens once the country name and
    filler are gone. The bar is deliberately conservative: a paraphrase that
    shares only two content tokens ("Fuerte sismo de 5.8 se siente") stays
    separate, because a missed merge costs a duplicate line while a false
    merge hides a story;
  - number veto: if each title has a number the other lacks they are
    different events (scores 2-1 vs 0-1, death tolls, different years).

Translated titles of the same story only match when enough proper nouns
and numbers carry over ("Bukele y Petro firman acuerdo en Bogota" / "Bukele
and Petro sign deal in Bogota"); otherwise they stay separate stories.
That is the graceful failure: no merge, no boost, same as before.

Clustering is leader-based, in base-score order and per country: each row
joins the first cluster whose leader (its best-scored member) it matches,
else starts a new one. Comparing only with leaders prevents chaining
(A~B, B~C does not pull unrelated A and C together). The leader is the
representative, so the most prominent / best-scored version is shown.
Opinion rows never cluster (an op-ed about a story is not corroboration,
and PR B's opinion deferral keeps handling them).

Boost, in the same half-life units as ranking.score (1.0 == 18h younger):
2 sources +0.75 (13.5h), 3 sources +1.0 (18h), 4+ sources +1.25 (22.5h,
cap). Distinct sources are counted; one feed reposting a story merges
but earns nothing.

Pools are small (one panel's recent rows, <= a few hundred), so the
per-country O(n * clusters) pass is cheap; MAX_CLUSTER_ROWS bounds the
work if a caller ever hands in a much larger pool (the overflow is passed
through unclustered).
"""
import re

from . import ranking

MIN_SHARED = 3
MIN_OVERLAP = 0.6
MIN_JACCARD = 0.3

BOOST_BY_SOURCES = {2: 0.75, 3: 1.0}
BOOST_CAP = 1.25

MAX_CLUSTER_ROWS = 400

STOPWORDS = set("""
a al algo ante antes aqui asi aun bajo cada como con contra cual cuando de del
desde donde dos durante e el ella ellas ellos en entre era es esa ese eso esta
estan este esto fue fueron ha han hasta hay la las le les lo los mas me mi muy
ni no nos o otra otro para pero por porque que quien se ser si sin sobre son
su sus tambien tan te todo todos tras un una unas uno unos y ya
about after against all also an and are as at be been before but by can could
did do does for from had has have he her his how if in into is it its more new
not now of off on or our out over says said she so than that the their them
then there they this to up us was we were what when where which who why will
with would you
au aux avec ce ces cette dans des du elle en est et il ils je leur les mais me
ne nous ou par pas plus pour qu qui sa se ses son sont sur un une vers vous
ao aos as com da das depois do dos ele eles em entre essa esse esta este foi
isso mais mas na nas nem no nos num numa os ou pela pelas pelo pelos sem seu
sua suas seus tem um uma
dice dicen segun asegura afirma deja revela anuncia report reports news
video foto fotos live en vivo ultima hora breaking
""".split())

_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)*|[^\W\d_]+")


def _stem(tok):
    if not tok[0].isdigit() and len(tok) >= 4 and tok.endswith("s"):
        return tok[:-1]
    return tok


def title_tokens(title, country=None):
    """Title -> set of comparison tokens (see module docstring)."""
    drop = set(_TOKEN_RE.findall(ranking.fold(country))) if country else set()
    out = set()
    for tok in _TOKEN_RE.findall(ranking.fold(title)):
        if tok in STOPWORDS or tok in drop:
            continue
        if len(tok) < 2 and not tok.isdigit():
            continue
        out.add(_stem(tok))
    return out


def _numbers(tokens):
    return {t for t in tokens if t[0].isdigit()}


def similar(a, b):
    """True when two token sets (title_tokens) describe the same story."""
    shared = len(a & b)
    if shared < MIN_SHARED:
        return False
    na, nb = _numbers(a), _numbers(b)
    if na - nb and nb - na:
        return False  # number veto: each side has a figure the other lacks
    if shared / min(len(a), len(b)) < MIN_OVERLAP:
        return False
    return shared / len(a | b) >= MIN_JACCARD


def boost_for(n_sources):
    if n_sources < 2:
        return 0.0
    return BOOST_BY_SOURCES.get(n_sources, BOOST_CAP)


def cluster(rows, now=None):
    """Rows -> list of clusters (lists of rows), each led by its best-scored
    member. Clusters are per country and come out in base-score order."""
    ordered = ranking.rank(rows, now)
    head, overflow = ordered[:MAX_CLUSTER_ROWS], ordered[MAX_CLUSTER_ROWS:]
    clusters = []
    leaders = {}  # country -> [(tokens, cluster)]
    for row in head:
        toks = set()
        if not ranking.is_opinion(row):
            toks = title_tokens(row.get("title") or "", row.get("country"))
        if len(toks) >= MIN_SHARED:
            for leader_toks, members in leaders.get(row.get("country"), ()):
                if similar(leader_toks, toks):
                    members.append(row)
                    break
            else:
                members = [row]
                clusters.append(members)
                leaders.setdefault(row.get("country"), []).append((toks, members))
        else:
            clusters.append([row])
    clusters.extend([row] for row in overflow)
    return clusters


def corroborate(rows, now=None):
    """Rows -> one representative per story cluster, ranked by
    ranking.score plus the corroboration boost. Duplicates are dropped."""
    reps, boosts = [], {}
    for members in cluster(rows, now):
        rep = members[0]
        reps.append(rep)
        boosts[id(rep)] = boost_for(len({m.get("source") for m in members}))
    return ranking.rank(reps, now, extra=lambda r: boosts[id(r)])
