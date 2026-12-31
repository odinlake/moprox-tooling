#!/usr/bin/env python3
"""bookscout: books reviewed in The Economist's Culture section and the Guardian's book reviews,
checked against Audible and the operator's own library; the good ones suggested on Telegram by
bard, conservatively.

Asked for 2026-10-06: review new Culture articles, identify book recommendations, check Audible
availability, tag topics, note the review's sentiment, cross-reference the Audible library for
particular interest, and suggest only the good ones.

    bookscout run [--dry] [--days N]   one pass over the Culture feed (the timer runs this)
    bookscout audible "<keywords>" [--title T] [--author A]   Audible UK catalogue search, JSON
    bookscout library "<regex>"        matching titles in the operator's Audible library, JSON
    bookscout profile                  the library's taste profile (genres, authors, recent finishes)
    bookscout recent [N]               the last N reviewed books, with verdicts
    bookscout table [--subject S] [--min-interest high|medium] [--audible] [--days N] [--json]
                                       every recorded book as a table (latest verdict per book)
    bookscout run --backfill N         judge Culture articles from the last N days of the index

HOW ONE ARTICLE IS HANDLED
  1. Culture RSS via webscout's `feed` (one request a day; feeds are allowed traffic, see below).
  2. The review TEXT via webscout `read`, at most one attempt per run and none for 24 h after a
     block. economist.com has been behind a DataDome block on the house IP since 2026-09-28, so
     most reviews are judged on title + abstract only, and say so (`text: false`).
  3. bard in `bard-books` mode (run.py) identifies the book(s), searches Audible with
     `bookscout audible`, tags topics, reads the review's sentiment and weighs the operator's
     library (`bookscout profile` / `library`). It returns JSON; this file never trusts its prose.
  4. Every verdict is appended to private-data/books/economist-culture.jsonl (the record).
  5. Telegram, as #bard, ONLY for books that are on Audible with a confident match, reviewed
     positively, of high interest, and not already owned. At most MAX_SUGGEST per run and
     MAX_WEEK per 7 days; nothing at all on a quiet week. A book judged on the abstract alone
     must be named in it to qualify.

WHY THERE ARE TWO SOURCES AND TWO TIERS (2026-12-14)
  The lane ran 68 days and suggested nothing. The Economist's review text has been unreadable
  since 2026-09-28 (202 of 202 articles judged on the abstract), an abstract almost never states a
  verdict (sentiment "unclear" on 49 of 68 book entries), and the gate demanded a positive verdict.
  So: (a) the Guardian's book reviews are a second source whose full text is open, and (b) a book
  whose review verdict could not be read may still qualify when the article names it, the interest
  is high and Audible's own listeners rate it well (listener_backed), and the message says so.
  A suggestion that does not fit under the caps waits in state["pending"] instead of being lost,
  and canary() raises an err when the lane judges books for CANARY_DAYS and suggests none.

ECONOMIST TRAFFIC RULES (operator): automatic traffic is feeds and abstracts; full articles only
when asked. This service IS the ask for Culture reviews, so it reads them, but one at a time and
backing off on a block (see economist-datadome-block in shared memory).
"""
import argparse, collections, datetime, json, os, re, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1] / "lib"))
sys.path.insert(0, str(HERE.parents[1] / "forward"))
sys.path.insert(0, str(HERE.parents[1] / "agents"))
import errlog  # noqa: E402
import recs    # noqa: E402  the recommendations page (mo.lan/books)

# Each source: its feed, which links in it are book pieces, and the webscout tool that reads the
# article body. The Economist needs the logged-in `read`; the Guardian is open, so plain `fetch`.
SOURCES = [
    {"name": "economist", "label": "The Economist", "tool": "read",
     "feed": "https://www.economist.com/culture/rss.xml",
     "keep": lambda it: "/culture/" in it["link"]},
    {"name": "guardian", "label": "The Guardian", "tool": "fetch",
     "feed": "https://www.theguardian.com/books/books+tone/reviews/rss",
     # The reviews feed carries film and stage too; year-end lists are not reviews of a book.
     "keep": lambda it: "/books/" in it["link"] and "review" in it["title"].lower()},
]
LABEL = {s["name"]: s["label"] for s in SOURCES}
TOOL = {s["name"]: s["tool"] for s in SOURCES}
LIBRARY = Path.home() / "projects/private-data/audible/library.json"
RECORD = Path.home() / "projects/private-data/books/economist-culture.jsonl"
STATE = Path.home() / ".local/state/bookscout/state.json"
AUTH = Path.home() / ".config/claude-dev/audible/auth.json"
MAX_SUGGEST = 2                  # per run
MAX_WEEK = 4                     # per rolling 7 days: he asked for the good ones, not a feed
MAX_ARTICLES = 12                # judged per run; the rest stay unseen and are taken tomorrow
PENDING_DAYS = 21                # a worthy book that did not fit under the caps waits this long
CANARY_DAYS = 30                 # no suggestion for this long ...
CANARY_MIN_BOOKS = 10            # ... while at least this many book entries were judged: say so
LISTENER_MIN_RATING = 4.5        # the abstract-only tier: Audible listeners stand in for the
LISTENER_MIN_COUNT = 15          # verdict the review would not show
# What the operator said they want (2026-10-06): "all kinds of history, biographies and the best
# polemics". Polemics only when the review is strong. Shown to the judge and in `profile`.
STATED = ("all kinds of history (any period, any region), biographies and memoirs of consequential "
          "people, and the BEST polemics (only when the review is strongly positive)")
SUBJECTS = ["history", "biography", "memoir", "polemic", "politics", "economics", "science",
            "technology", "nature", "health", "philosophy", "religion", "society", "arts", "music",
            "food", "travel", "sport", "business", "war", "literary fiction", "genre fiction",
            "poetry", "true crime"]
BLOCK_BACKOFF_S = 24 * 3600     # economist only
AUDIBLE_PD = "https://www.audible.co.uk/pd/%s"


# --- Audible ------------------------------------------------------------------------------------

def _client():
    import audible
    from tokenlock import token_lock
    with token_lock(AUTH):                       # rotating-token rule: refresh only under the lock
        auth = audible.Authenticator.from_file(AUTH)
        if auth.access_token_expired:
            auth.refresh_access_token()
            auth.to_file(AUTH, encryption=False)
    return audible.Client(auth=auth, timeout=60)


def library():
    return json.loads(LIBRARY.read_text())["titles"]


def owned_asins():
    """The asins already in the library, or None if the library could not be read.

    worthy() uses this instead of trusting the judge's `interest: "owned"` string. None means
    "cannot certify", and worthy() then admits nothing: an unreadable library must not quietly
    reinstate the possibility of suggesting the operator a book off their own shelf."""
    try:
        return {t["asin"] for t in library()}
    except Exception as exc:
        errlog.err("bookscout: cannot read the Audible library at %s, so no suggestion can be "
                   "certified unowned — none will be made this pass" % LIBRARY, exc)
        return None


def audible_search(keywords="", title="", author="", n=5):
    owned = {t["asin"] for t in library()}
    q = {k: v for k, v in (("keywords", keywords), ("title", title), ("author", author)) if v}
    with _client() as c:
        r = c.get("1.0/catalog/products", num_results=n, products_sort_by="Relevance",
                  response_groups="contributors,product_attrs,product_desc,rating,category_ladders,"
                                  "product_extended_attrs", **q)
    out = []
    for p in r.get("products") or []:
        rating = ((p.get("rating") or {}).get("overall_distribution") or {})
        out.append({"asin": p.get("asin"), "title": p.get("title"), "subtitle": p.get("subtitle"),
                    "authors": [a["name"] for a in p.get("authors") or []],
                    "narrators": [a["name"] for a in p.get("narrators") or []],
                    "released": p.get("release_date"), "runtime_min": p.get("runtime_length_min"),
                    "language": p.get("language"), "rating": rating.get("display_average_rating"),
                    "ratings": rating.get("num_ratings"), "owned": p.get("asin") in owned,
                    "url": AUDIBLE_PD % p.get("asin"),
                    "summary": re.sub(r"<[^>]+>", " ", p.get("merchandising_summary") or "")[:300]})
    return out


def listener_rating(asin):
    """(average, count) of Audible listener ratings for one asin, read from the catalogue now.

    Code-side on purpose: the judge's `rating` in the record is model output, and this number
    decides whether an unread review may still lead to a suggestion."""
    with _client() as c:
        r = c.get("1.0/catalog/products/%s" % asin, response_groups="rating")
    d = (((r.get("product") or {}).get("rating") or {}).get("overall_distribution") or {})
    return float(d.get("display_average_rating") or 0), int(d.get("num_ratings") or 0)


def listener_backed(asin, lookup=None):
    """True when Audible's listeners rate the book well enough to stand in for an unread verdict."""
    try:
        avg, n = (lookup or listener_rating)(asin)
    except Exception as exc:
        errlog.warn("bookscout: could not read Audible listener ratings for %s, so it is not "
                    "suggested on that basis" % asin, exc)
        return False
    return avg >= LISTENER_MIN_RATING and n >= LISTENER_MIN_COUNT


def profile():
    t = library()
    g = collections.Counter(x for r in t for x in r.get("genres") or [])
    a = collections.Counter(x for r in t for x in r.get("authors") or [])
    fin = sorted((r for r in t if r.get("finished")), key=lambda r: r.get("purchased") or "", reverse=True)
    return {"stated_interests": STATED, "titles": len(t), "finished": len(fin), "top_genres": g.most_common(25),
            "top_authors": a.most_common(30),
            "recent_finished": ["%s — %s" % (r["title"], ", ".join(r.get("authors") or [])) for r in fin[:40]],
            "recent_purchases": ["%s — %s" % (r["title"], ", ".join(r.get("authors") or [])) for r in t[:25]]}


def library_grep(rx):
    p = re.compile(rx, re.I)
    return [{k: r.get(k) for k in ("asin", "title", "authors", "genres", "finished", "percent_complete")}
            for r in library() if p.search(r["title"] + " " + " ".join(r.get("authors") or []))][:30]


# --- Economist ----------------------------------------------------------------------------------

def load_state():
    try:
        return json.loads(STATE.read_text())
    except FileNotFoundError:
        return {"seen": {}, "suggested": [], "blocked_until": 0}


def _now():
    return time.time()


def save_state(s):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1, ensure_ascii=False))
    tmp.replace(STATE)


def _feed_date(s, fallback):
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z"):
        try:
            d = datetime.datetime.strptime(s, fmt)
            return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)
        except (TypeError, ValueError):
            pass
    return fallback


def feed_items(days, fetch=None):
    """New review articles from every source, oldest first. A source whose feed fails is reported
    at err and skipped, so one dead feed does not silence the other."""
    if fetch is None:
        import webscout
        fetch = lambda url: json.loads(webscout.call("feed", {"url": url, "limit": 40}, timeout=120))
    cut = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    out = []
    for src in SOURCES:
        try:
            items = fetch(src["feed"])
        except Exception as exc:
            errlog.err("bookscout: the %s feed could not be read, so its reviews are not judged "
                       "this run" % src["label"], exc)
            continue
        for it in items:
            d = _feed_date(it.get("date"), cut)
            if d >= cut and src["keep"](it):
                out.append({"url": it["link"], "title": it["title"],
                            "abstract": (it.get("summary") or "").replace("Continue reading...", "").strip(),
                            "date": d.date().isoformat(), "source": src["name"]})
    return sorted(out, key=lambda a: a["date"])


def index_items(days):
    """Culture articles from the local Economist index (webscout search_articles), for backfill. The
    index matches words in title/abstract only, so a few broad terms are unioned."""
    import webscout
    cut = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    seen, out = set(), []
    for q in ("book", "books", "novel", "novels", "memoir", "biography", "history", "author",
              "writer", "historian", "argues", "polemic", "read"):
        r = json.loads(webscout.call("search_articles", {"query": q, "limit": 100}, timeout=120))
        for h in r.get("hits") or []:
            if h.get("section") == "culture" and h["date"] >= cut and h["url"] not in seen:
                seen.add(h["url"])
                out.append({"url": h["url"], "title": h["title"], "abstract": h.get("abstract") or "",
                            "date": h["date"], "source": "economist"})
    return sorted(out, key=lambda a: a["date"])


def review_text(art, st, call=None):
    """The article body, or None. One try. For The Economist none at all inside the block back-off.

    Every way of coming back empty says so: until 2026-12-14 a short or bot-check-bodied response
    returned None with no line and no back-off, and until 2026-12-31 the back-off arm itself
    returned None in silence, so "no text" and "never tried" looked the same."""
    eco = art.get("source", "economist") == "economist"
    if eco and _now() < st.get("blocked_until", 0):
        # Name the article this cost. blocked() speaks once, when the block is DETECTED; every
        # later article in that window -- and every article of a run that began inside a window
        # armed by an earlier run -- reached judge() with text=false and nothing anywhere said the
        # body was never requested. Measured on bookscout.service 2026-12-17..12-31: 15 economist
        # articles judged without text against 5 block lines, and on 2 of the 7 runs (12-18 x3,
        # 12-24 x1) the journal carried no block line at all.
        print("economist text not fetched for %s: %.1f h of DataDome back-off left"
              % (art["url"], (st["blocked_until"] - _now()) / 3600.0), flush=True)
        return None
    if call is None:
        import webscout
        call = webscout.call
    def blocked():
        st["blocked_until"] = _now() + BLOCK_BACKOFF_S
        print("economist still behind DataDome; no text fetches for 24 h", flush=True)
    try:
        t = call(TOOL[art.get("source", "economist")], {"url": art["url"]}, timeout=200)
    except Exception as e:
        if eco and ("DataDome" in str(e) or "bot check" in str(e)):
            blocked()
        else:
            errlog.warn("bookscout: read failed for %s: %s" % (art["url"], e))
        return None
    if eco and t and "DataDome" in t:
        blocked()
        return None
    if not t or len(t) < 1500:
        errlog.warn("bookscout: only %d characters came back for %s, so it is judged on the "
                    "abstract alone" % (len(t or ""), art["url"]))
        return None
    return t[:20000]


PROMPT = """BOOK SCOUT (see "The operator's own entertainment" in your CLAUDE.md). Judge one review
article from {source_label}. You may run `bookscout audible`, `bookscout library` and `bookscout profile`.

Article: {title}
Date: {date}   URL: {url}
Abstract: {abstract}
Full text available: {has_text}
{body}

Do this:
1. Decide whether it reviews or recommends specific BOOKS. Film/TV/food/music pieces with no book:
   return {{"books": []}}. A round-up ("eight best novels") can have several.
2. For each book: exact title and author. If you only have the abstract and it does not NAME the
   book, you may identify it through `bookscout audible` (a new book on that subject released within
   ~4 months of the article date), but then name_source must be "inferred" and match "likely" at
   best. Never guess silently.
3. Search Audible for it (`bookscout audible "<title> <author>" --title "<title>" --author "<author>"`).
   match = "exact" only if title AND author agree; "likely"; or "none" (not on Audible UK).
4. Sentiment of the REVIEW toward the book: rave | positive | mixed | negative | unclear, with a
   <=20-word note in your own words. On abstract alone be careful: "less of Agrippa than previous
   works" is mixed, and most abstracts only support "unclear".
5. Tags, two kinds:
   - subjects: 1-3 from EXACTLY this list: {subjects}
     A book arguing a case against something is "polemic" as well as its field.
   - topics: 3-6 free lowercase tags, specific (e.g. "roman republic", "soviet gulag", "soil ecology").
   - period and place when it is history or biography (e.g. "1st century BC", "Rome"); else null.
6. Interest for THIS listener. Their stated interests: {stated}. Then their library, from `bookscout
   profile` (and `library` for the author/series): high | medium | low with a <=20-word reason that
   cites the stated interest or the library (an author they own, a genre they finish). Interest is
   about the BOOK'S SUBJECT and this listener, nothing else: do not lower it because the review's
   verdict is unknown, because only the abstract was available or because the Audible match is
   uncertain. Those have their own fields. A substantial history or biography on a subject of
   consequence is "high"; a niche or slight one is "medium". A polemic is "high" only with a
   rave. Already owned => interest "owned".

Reply with ONLY minified JSON:
{{"books":[{{"title":"","author":"","name_source":"text|abstract|title|inferred","asin":null,
"audible_title":null,"runtime_min":null,"rating":null,"match":"exact|likely|none","sentiment":"",
"sentiment_note":"","subjects":[],"topics":[],"period":null,"place":null,
"interest":"high|medium|low|owned","interest_reason":""}}]}}"""


def judge(art, text):
    import run
    body = ("Review text:\n" + text) if text else "(no review text: judge from title and abstract only)"
    fields = {k: art[k] for k in ("title", "date", "url", "abstract")}
    out = run.run_agent("bard-books", PROMPT.format(
        has_text=bool(text), body=body, stated=STATED, subjects=", ".join(SUBJECTS),
        source_label=LABEL.get(art.get("source", "economist"), "The Economist"), **fields), timeout=900)
    i, j = out.find("{"), out.rfind("}")
    if i < 0:
        raise ValueError("no JSON in bard's answer: %r" % out[:200])
    return json.loads(out[i:j + 1]).get("books") or []


def _norm(s):
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", (s or "").lower().replace("’", "'")).split())


def named_in(art, b):
    """Does the ARTICLE name this book? Returns "title", "abstract" or None.

    Provenance computed from the article instead of asked of the judge. The Economist puts a book
    title in typographic quotes, so the question is decidable: the main title (everything before a
    ':') appearing as a quoted span in the article's own title or abstract.

    This replaces `name_source` in the gate below. Measured over the 56 book entries of the
    2026-10-09 record -- where `text` is false on all 128 articles, so the provenance conjunct is
    the only thing standing between an abstract-only verdict and Telegram -- it reproduces the
    judge's `title` (3/3, each quoted in the article title and in no abstract) and `abstract`
    (10/10) labels exactly, including WHICH of the two, and returns None on 38 of the 40
    `inferred`. It disagrees on 5: 3 labelled `text`, a provenance the judge cannot have had, and
    2 labelled `inferred` -- and in all 5 the abstract does quote the title. None of the 5 flips
    this gate today (no entry in the record passes all four non-provenance conjuncts), so this is
    the same verdicts from a field that cannot contradict its own input.
    See moprox-memory/bookscout-provenance-is-computable.
    """
    main = _norm((b.get("title") or "").split(":")[0])
    if not main:
        return None
    for field in ("title", "abstract"):
        if main in [_norm(q) for q in re.findall(r'[“"]([^“”"]+)[”"]', art.get(field) or "")]:
            return field
    return None


def worthy(b, art, has_text, owned, backed=None):
    """-> "review", "listeners" or None. `owned` is owned_asins(): a set, or None for unreadable.

    Common to both tiers: on Audible with an exact match, not owned (checked here against the
    library, never left to the judge's `interest: "owned"` string), interest high, and either the
    review text was read or the article itself names the book (`named_in`, computed, not the
    judge's `name_source`).

    "review"     the review is positive or a rave. The original gate.
    "listeners"  the review's verdict could not be read (sentiment "unclear", which is what an
                 abstract supports) and Audible's own listeners rate the book highly. `backed` is
                 listener_backed, injected so the gate stays testable without the catalogue.
                 Added 2026-12-14: with the Economist's text blocked the original gate admitted
                 0 of 68 entries in 68 days. A mixed or negative review never qualifies."""
    if not (b.get("asin") and owned is not None and b["asin"] not in owned
            and b.get("match") == "exact" and b.get("interest") == "high"
            and (has_text or named_in(art, b) is not None)):
        return None
    if b.get("sentiment") in ("rave", "positive"):
        return "review"
    if b.get("sentiment") == "unclear" and (backed or listener_backed)(b["asin"]):
        return "listeners"
    return None


def suggestion(b, art, tier="review"):
    hrs = "%d h %02d m" % divmod(b["runtime_min"], 60) if b.get("runtime_min") else ""
    meta = ", ".join(x for x in (hrs, ("★%s" % b["rating"]) if b.get("rating") else "") if x)
    src = LABEL.get(art.get("source", "economist"), "The Economist")
    note = b.get("sentiment_note") or ""
    if tier == "listeners":
        note = "the review's verdict could not be read, but Audible listeners rate it highly"
    return ("📚 *%s* by %s%s\n_%s_: %s\nWhy you: %s\n[Audible](%s) · [%s review](%s)"
            % (b.get("audible_title") or b["title"], b["author"], " (%s)" % meta if meta else "",
               art["title"], note, b["interest_reason"], AUDIBLE_PD % b["asin"], src, art["url"]))


def _rank(p):
    b = p["book"]
    return ({"rave": 0, "positive": 1}.get(b.get("sentiment"), 2), 0 if p["tier"] == "review" else 1,
            -float(b.get("rating") or 0), p["ts"])


def take_picks(st, now):
    """Move what may be sent NOW out of state["pending"] and return it, best first.

    Bounded by MAX_SUGGEST a run and MAX_WEEK a rolling 7 days (state["sent"] holds the send
    times). What does not fit stays pending for PENDING_DAYS, then is dropped with a line: until
    2026-12-14 the run cap was a slice, and the third worthy book of a run was lost for good."""
    keep, dropped = [], 0
    for p in st.get("pending") or []:
        if p["book"]["asin"] in st["suggested"]:
            continue
        if now - p["ts"] > PENDING_DAYS * 86400:
            dropped += 1
            continue
        keep.append(p)
    if dropped:
        print("bookscout: %d pending suggestion(s) expired unsent after %d days under the caps"
              % (dropped, PENDING_DAYS), flush=True)
    keep.sort(key=_rank)
    st["sent"] = [t for t in st.get("sent") or [] if now - t < 7 * 86400]
    room = max(0, min(MAX_SUGGEST, MAX_WEEK - len(st["sent"])))
    st["pending"] = keep[room:]
    return keep[:room]


def canary(st, now, records=None):
    """Raise an err when the lane has judged books for CANARY_DAYS and suggested none.

    The lane was green on every operational signal for 68 days (68 of 68 runs, no failed unit, no
    stale lane) while delivering nothing. Zero can be right for a week; it is not right for a month
    with books going through. Re-raised at most weekly. Returns the message, or None."""
    since = st.setdefault("canary_since", now)          # last suggestion, or when the watch began
    if now - since < CANARY_DAYS * 86400 or now - st.get("canary_said", 0) < 7 * 86400:
        return None
    if records is None:
        records = [json.loads(ln) for ln in RECORD.read_text().splitlines()] if RECORD.exists() else []
    cut = datetime.datetime.fromtimestamp(since).isoformat(timespec="seconds")
    arts = [r for r in records if r.get("ts", "") >= cut]
    books = sum(len(r.get("books") or []) for r in arts)
    if books < CANARY_MIN_BOOKS:
        return None
    msg = ("bookscout: no book suggested in %d days, over %d articles and %d book entries judged "
           "(%d of the articles with review text). The gate or the sources need a look."
           % ((now - since) // 86400, len(arts), books, sum(1 for r in arts if r.get("text"))))
    errlog.err(msg, RuntimeError("bookscout canary"))
    st["canary_said"] = now
    return msg


def send(text):
    """Through tg.py as #bard. tg needs telegramify-markdown, which lives in the system python's user
    site and not in the audible venv this runs under, so it goes via a subprocess."""
    code = ("import sys; sys.path.insert(0, %r); import tg; tg.send(sys.stdin.read(), agent='bard')"
            % str(HERE.parents[1] / "forward"))
    subprocess.run(["/usr/bin/python3", "-c", code], input=text, text=True, check=True, timeout=60)


def run_pass(days, dry, backfill=0):
    st = load_state()
    owned = owned_asins()                        # once per pass, not once per book
    src = index_items(backfill) if backfill else feed_items(days)
    new = [a for a in src if a["url"] not in st["seen"]]
    arts = new if backfill else new[:MAX_ARTICLES]
    if len(new) > len(arts):
        print("bookscout: %d new article(s), judging the oldest %d now and the rest on later runs"
              % (len(new), len(arts)), flush=True)
    quiet = bool(backfill)                       # a backfill fills the record; it never pings Telegram
    n_books = 0
    st.setdefault("pending", [])                 # a dry run fills this too, and never saves it
    for art in arts:
        # A dry run stays off economist.com (the block counts every request) but reads open sources.
        text = review_text(art, st) if not (dry and art.get("source") == "economist") else None
        try:
            books = judge(art, text)
        except Exception as e:
            errlog.err("bookscout: judging %r failed" % art["title"], e)
            continue                             # unseen, so retried next run
        n_books += len(books)
        rec = {"ts": datetime.datetime.now().isoformat(timespec="seconds"), **art, "text": bool(text),
               "books": books}
        print(json.dumps({"article": art["title"], "source": art.get("source"), "text": bool(text),
                          "books": [(b.get("title"), b.get("match"), b.get("sentiment"),
                                     b.get("interest")) for b in books]}, ensure_ascii=False), flush=True)
        for b in books:
            tier = None if quiet else worthy(b, art, bool(text), owned)
            if tier and b["asin"] not in st["suggested"] \
                    and b["asin"] not in [p["book"]["asin"] for p in st["pending"]]:
                st["pending"].append({"book": b, "art": art, "tier": tier, "ts": _now()})
        if dry:
            continue
        RECORD.parent.mkdir(parents=True, exist_ok=True)
        with open(RECORD, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        st["seen"][art["url"]] = {"ts": rec["ts"], "text": bool(text), "books": len(books)}
        save_state(st)
    picks = [] if quiet else take_picks(st, _now())
    if picks and dry:
        print("would send:\n" + "\n\n".join(suggestion(p["book"], p["art"], p["tier"]) for p in picks), flush=True)
    if picks and not dry:
        send("Reviewed lately and worth a listen:\n\n" +
             "\n\n".join(suggestion(p["book"], p["art"], p["tier"]) for p in picks))
        for p in picks:
            # The page at mo.lan/books. After the send, and never fatal to it: the Telegram post
            # went out, so a failure here must not leave the book unrecorded as suggested.
            try:
                recs.add(**recs.from_pick(p["book"], p["art"], p["tier"],
                                          LABEL.get(p["art"].get("source", "economist"), "The Economist")))
            except Exception as e:
                errlog.err("bookscout: could not add %r to the recommendations page"
                           % p["book"].get("title"), e)
        st["suggested"] += [p["book"]["asin"] for p in picks]
        st["sent"] = (st.get("sent") or []) + [_now()] * len(picks)
        st["canary_since"] = _now()
    if not dry:
        if not quiet:
            canary(st, _now())
        save_state(st)
    print("bookscout: %d new article(s), %d book(s), %d suggested, %d waiting%s"
          % (len(arts), n_books, len(picks), len(st.get("pending") or []), " (dry run)" if dry else ""),
          flush=True)


RANK = {"high": 0, "owned": 1, "medium": 2, "low": 3}


def rows():
    """Latest verdict per (book, author): a re-judged article supersedes its earlier record."""
    if not RECORD.exists():
        return []
    best = {}
    for ln in RECORD.read_text().splitlines():
        r = json.loads(ln)
        for b in r.get("books") or []:
            k = ((b.get("title") or "").lower(), (b.get("author") or "").lower())
            best[k] = {**b, "date": r["date"], "article": r["title"], "url": r["url"], "text": r["text"]}
    return list(best.values())


def table(subject=None, min_interest=None, audible=False, days=None, as_json=False):
    rs = rows()
    if subject:
        rs = [b for b in rs if subject.lower() in [x.lower() for x in (b.get("subjects") or []) + (b.get("topics") or [])]]
    if min_interest:
        rs = [b for b in rs if RANK.get(b.get("interest"), 9) <= RANK[min_interest]]
    if audible:
        rs = [b for b in rs if b.get("asin") and b.get("match") in ("exact", "likely")]
    if days:
        cut = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
        rs = [b for b in rs if b["date"] >= cut]
    rs.sort(key=lambda b: (RANK.get(b.get("interest"), 9), b["date"]), reverse=False)
    if as_json:
        return json.dumps(rs, ensure_ascii=False, indent=1)
    if not rs:
        return "No recorded books match."
    def aud(b):
        if not b.get("asin") or b.get("match") == "none":
            return "-"
        h = "%dh%02d" % divmod(b["runtime_min"], 60) if b.get("runtime_min") else ""
        return " ".join(x for x in (h, ("★%s" % b["rating"]) if b.get("rating") else "",
                                    "?" if b.get("match") == "likely" else "") if x) or "yes"
    head = "| Book | Author | Subjects | Topics | Review | Interest | Audible | Reviewed |\n|---|---|---|---|---|---|---|---|"
    lines = ["| %s | %s | %s | %s | %s%s | %s | %s | %s |" % (
        b.get("audible_title") or b.get("title"), b.get("author"), ", ".join(b.get("subjects") or []),
        ", ".join((b.get("topics") or [])[:3]), b.get("sentiment"), "" if b.get("text") else "*",
        b.get("interest"), aud(b), b["date"]) for b in rs]
    return head + "\n" + "\n".join(lines) + "\n\n* judged on the abstract only. Audible ? = likely match."


def main():
    ap = argparse.ArgumentParser(prog="bookscout")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run"); r.add_argument("--dry", action="store_true"); r.add_argument("--days", type=int, default=10)
    r.add_argument("--backfill", type=int, default=0)
    t = sub.add_parser("table"); t.add_argument("--subject"); t.add_argument("--min-interest", choices=["high", "medium"])
    t.add_argument("--audible", action="store_true"); t.add_argument("--days", type=int); t.add_argument("--json", action="store_true")
    a = sub.add_parser("audible"); a.add_argument("keywords", nargs="?", default="")
    a.add_argument("--title", default=""); a.add_argument("--author", default="")
    l = sub.add_parser("library"); l.add_argument("rx")
    sub.add_parser("profile")
    rc = sub.add_parser("recent"); rc.add_argument("n", nargs="?", type=int, default=15)
    rm = sub.add_parser("recommend", help="put a book on the recommendations page (mo.lan/books)")
    rm.add_argument("title"); rm.add_argument("author"); rm.add_argument("--asin")
    rm.add_argument("--why", default=""); rm.add_argument("--by", default="hand")
    x = ap.parse_args()
    if x.cmd == "recommend":
        rid = recs.add(x.title, x.author, asin=x.asin, why=x.why, by=x.by)
        return print("added %s" % rid if rid else "already recommended (or rejected) before")
    if x.cmd == "run":
        return run_pass(x.days, x.dry, x.backfill)
    if x.cmd == "table":
        return print(table(x.subject, x.min_interest, x.audible, x.days, x.json))
    if x.cmd == "audible":
        out = audible_search(x.keywords, x.title, x.author)
    elif x.cmd == "library":
        out = library_grep(x.rx)
    elif x.cmd == "profile":
        out = profile()
    else:
        rows = [json.loads(l) for l in RECORD.read_text().splitlines()] if RECORD.exists() else []
        out = [{"date": r["date"], "article": r["title"], "text": r["text"], "books": r["books"]}
               for r in rows[-x.n:]]
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
