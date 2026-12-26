#!/usr/bin/env python3
"""research-watch: one research-rooted proposal a week for improving the estate, on Telegram.

Operator, 2026-12-14: "I'd like to have recent research about ai systems reviewed for ideas that
would help us improve the estate ... at least one research rooted proposal a week to think about -
posted on telegram." And of the filter: "make sure the keyword filter can be adapted as needed by
agents or as the public vocabulary changes with or without my input".

THE SHAPE (the one the published tools share: ArxivDigest, paperweight, Sci-Surf)
  fetch    twice a day, no model. New arXiv listings in the categories of research.json, appended to
           ~/.local/share/moprox/research/candidates.jsonl.
  weekly   Monday. (1) Score the week's papers against the keyword list. (2) The top TOP_N, plus
           EXPLORE papers drawn at random from those NO keyword matched, go to the `scout` agent
           with the interest profile; it picks three and may change the keyword list. (3) The full
           text of the three is downloaded here, so "it read the paper" is a fact about a file and
           not a claim. (4) scout reads them and the estate's own docs and writes ONE proposal.
           (5) It is filed under private-data/research/proposals/ and posted as #research.
  feedback the operator's answer. "yes" files the proposal on the planner's queue; either answer
           is shown to scout the following weeks.
  kw       show or change the keyword list by hand.

HOW THE KEYWORD FILTER STAYS CURRENT, with or without the operator
  It is data, not code: private-data/research/keywords.json, {term: weight}. Three writers.
  - Any agent or person: edit the file, or `research-watch kw add|rm`. Nothing else to do.
  - scout, every week: its ranking answer may add and remove terms. Applied here, bounded (ADD_MAX
    and RM_MAX a week, never below MIN_TERMS), each change logged with its reason.
  - Drift it cannot see through the filter is what the EXPLORE sample is for. A keyword filter only
    ever shows papers in yesterday's vocabulary; the random unmatched papers are how a term nobody
    listed gets seen at all. When scout picks or likes one, it names the missing term.
  Every term's weekly hit count is kept (keywords-stats.json) and shown to scout, so a term that
  has matched nothing for weeks is visible as dead and not just unlucky.
  Every change, by anyone, is one line in keywords-log.jsonl.

    research_watch.py fetch [--days N]
    research_watch.py weekly [--dry]          # --dry: runs the agents, prints, files and posts nothing
    research_watch.py feedback <week> yes|no [note...]
    research_watch.py kw [list | add "<term>" [weight] [why...] | rm "<term>" [why...]]
"""
import html, json, random, re, sys, time, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "forward"))
import errlog

HOME = Path.home()
HERE = Path(__file__).resolve().parent
CONF = json.loads((HERE / "research.json").read_text())
STORE = HOME / ".local/share/moprox/research"          # fetched listings and paper texts: not git
CAND = STORE / "candidates.jsonl"
GAP = STORE / "fetch-gap.json"                         # a refused page's uncovered floor: see fetch()
PAPERS = STORE / "papers"
DATA = HOME / "projects/private-data/research"         # what people and agents read and edit
PROFILE = DATA / "profile.md"
KEYWORDS = DATA / "keywords.json"
KW_LOG = DATA / "keywords-log.jsonl"
KW_STATS = DATA / "keywords-stats.json"
PROPOSALS = DATA / "proposals"
PROPOSED = DATA / "proposed.jsonl"
FEEDBACK = DATA / "feedback.jsonl"
ISSUES_API = "http://logview.lan:8016/api/issues"
ARXIV = "https://export.arxiv.org/api/query"
ATOM = {"a": "http://www.w3.org/2005/Atom"}
OPENSEARCH = {"o": "http://a9.com/-/spec/opensearch/1.1/"}
UA = {"User-Agent": "research-watch/1.0 (personal weekly digest)"}

TOP_N, EXPLORE = 40, 15       # papers shown to scout: best by keyword, and random unmatched
ADD_MAX, RM_MAX, MIN_TERMS = 8, 4, 20
WEEK_DAYS = 8                 # the weekly run reads this many days; a fetch gap older is never read
TEXT_MAX = 150_000            # characters of a paper's text kept for scout to read
TG_MAX = 1500                 # characters of the Telegram post


# --- fetch ------------------------------------------------------------------------------------
RETRY_WAITS = (10, 30, 90, 300)   # seconds before attempts 2 to 5; then the last error is raised
PAPER_WAITS = (10, 30, 90)        # one paper's text: the weekly run should not wait 300 s for it
RETRY_CODES = {429, 500, 502, 503, 504}
RETRY_AFTER_MAX = 300
GAP_ALERT_H = 36                  # refused for this long: the fetch fails instead of warning


def _get(url, timeout=60, waits=RETRY_WAITS):
    """GET a page, retrying what arXiv refuses transiently: 429/5xx, connection errors, timeouts.

    12-17 and 12-18 the daily fetch died on its FIRST request (a 60 s read timeout, then a 429),
    so one refusal must not kill the run. Retry-After can lengthen a wait but never shorten it:
    arXiv sends 0 with a 503, and on 12-24 the instant retry was refused at once."""
    for attempt in range(len(waits) + 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRY_CODES or attempt == len(waits):
                raise
            wait, ra = waits[attempt], (exc.headers or {}).get("Retry-After", "")
            if ra.strip().isdigit():
                wait = min(max(int(ra.strip()), wait), RETRY_AFTER_MAX)
            last = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:  # socket.timeout is TimeoutError
            if attempt == len(waits):
                raise
            wait, last = waits[attempt], exc
        errlog.warn(f"research-watch: GET {url[:120]} failed (attempt {attempt + 1}), retrying in {wait} s", last)
        time.sleep(wait)


def feed_total(xml_text):
    """arXiv's own `opensearch:totalResults` for the query, or None if the feed carries none.

    It is the only thing in an entry-less feed that tells "you have paged past the last result"
    from "arXiv answered the query with nothing", and arXiv really does both, with HTTP 200 and
    the same empty <feed> otherwise. Measured against the live API 2026-12-26T08:35Z:
      start=200 of a 36-result query -> 200, totalResults 36, startIndex 200, no entries
      a query matching nothing        -> 200, totalResults 0,  startIndex 0,   no entries
    So the number is trustworthy in the first shape and is the whole fault in the second, which is
    why fetch() checks it against the run's own first page and not only against `start`."""
    try:
        return int((ET.fromstring(xml_text).findtext("o:totalResults", "", OPENSEARCH) or "").strip())
    except (ET.ParseError, ValueError):
        return None


def parse_feed(xml_text):
    out = []
    for e in ET.fromstring(xml_text).findall("a:entry", ATOM):
        raw = (e.findtext("a:id", "", ATOM) or "").rsplit("/abs/", 1)[-1]
        pid = re.sub(r"v\d+$", "", raw)
        if not re.fullmatch(r"\d{4}\.\d{4,5}", pid):
            continue                                   # old-style ids predate anything "recent"
        out.append({"id": pid,
                    "title": " ".join((e.findtext("a:title", "", ATOM) or "").split()),
                    "abstract": " ".join((e.findtext("a:summary", "", ATOM) or "").split()),
                    "cats": [c.get("term") for c in e.findall("a:category", ATOM)],
                    "published": e.findtext("a:published", "", ATOM)})
    return out


def load_candidates():
    rows = {}
    if CAND.exists():
        skips = errlog.Skips("research-watch: parsing candidates.jsonl")
        lines = CAND.read_text().splitlines()
        for ln in lines:
            try:
                r = json.loads(ln); rows[r["id"]] = r
            except Exception as exc:
                skips.add(exc)
        skips.report(total=len(lines))
    return rows


def fetch(days):
    """Append listings newer than `days` that are not stored yet. Returns how many were new.

    Each page is stored as it arrives, so a refusal on a late page loses none of the earlier ones
    (12-25: 337 listings lost at start=800). The pages BEHIND the refused one are a different
    matter: the loop pages newest-first and stops on age, so they are not read at all, and `cut`
    moves 24 h forward every day -- a day later the same listings are older than the new cut and
    the loop counts them `old`. So a refusal records its own cut as a gap and the next run fetches
    back to it, but no further than WEEK_DAYS: no later weekly run can read an older listing, and
    a deeper gap can outgrow fetch_max and then never be covered.

    A refusal therefore loses nothing, and until refusals have lasted GAP_ALERT_H it is a warning
    and a normal return. After that, or on any error that is not arXiv refusing, it raises."""
    STORE.mkdir(parents=True, exist_ok=True)
    have = load_candidates()
    cut = time.time() - days * 86400
    since = None                                       # first refused run of the current streak
    if GAP.exists():
        try:
            marker = json.loads(GAP.read_text())
            gap = float(marker["cut"])
            since = marker.get("since")
            cut = min(cut, max(gap, time.time() - WEEK_DAYS * 86400))
        except Exception as exc:
            # Reported, not raised: an unreadable marker is no reason to skip the day's listings.
            errlog.err(f"research-watch fetch: {GAP} is unreadable, so the pages a previous run "
                       "was refused are NOT re-covered; fetching the plain --days window", exc)
    q = " OR ".join(f"cat:{c}" for c in CONF["categories"])
    new, start, page, covered = [], 0, 200, False
    first_total = None                                 # totalResults the run's first page reported
    while start < CONF["fetch_max"]:
        url = ARXIV + "?" + urllib.parse.urlencode({
            "search_query": q, "sortBy": "submittedDate", "sortOrder": "descending",
            "start": start, "max_results": page})
        try:
            xml = _get(url)
            rows = parse_feed(xml)
        except Exception as exc:
            # _get warns at level 4 on every refusal it SURVIVES and then re-raises bare, so the
            # one that ends the run was the only one saying nothing: the traceback lands on stderr
            # at PRIORITY=6 and the sole err-level record is systemd's cause-free "Failed to start
            # research-fetch.service" (claude-dev, 2026-12-17 and 2026-12-18T04:50:01Z, HTTP 429).
            # paper_text() handles its own refusals, which is why this belongs here and not in _get.
            now = time.time()
            since = since or now
            GAP.write_text(json.dumps({"cut": cut, "start": start, "since": since}))
            iso = lambda ts: f"{datetime.fromtimestamp(ts, timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
            kept = (f"the {len(new)} new listing(s) from earlier pages are stored, and the listings "
                    f"behind start={start} are recorded in {GAP.name} as a gap back to {iso(cut)}, "
                    "which the next run fetches back to instead of its own --days cut")
            # Only what _get retries is arXiv refusing; a feed that does not parse or a 400 will
            # not heal by the next run and fails at once.
            refused = isinstance(exc, OSError) and getattr(exc, "code", 429) in RETRY_CODES
            if refused and now - since < GAP_ALERT_H * 3600:
                errlog.warn(f"research-watch fetch: arXiv refused the listing at start={start}; {kept}. "
                            f"Fails the unit once this has lasted {GAP_ALERT_H} h (since {iso(since)})", exc)
                return len(new)                        # the marker stays: the gap is still owed
            errlog.err(f"research-watch fetch: giving up on the arXiv listing at start={start}; {kept}. "
                       f"No run has read the listing to its end since {iso(since)}", exc)
            raise
        total = feed_total(xml)
        if start == 0:                                 # page 0, and only page 0, sets the yardstick:
            first_total = total                        # None if it carried no count, and then the
                                                       # run has nothing to measure a later page by
        if not rows:
            # A page with no listings is NOT evidence that the window is read back to `cut`, and
            # `covered` would unlink GAP -- the only record of the pages an earlier run was refused,
            # which nothing else can reconstruct. Paging therefore stops only when arXiv's own count
            # says there was a result set and `start` is past its end, and that count must not have
            # SHRUNK since PAGE 0 -- not since whichever page first happened to carry a count. This
            # query covers whole categories (cat:cs.AI alone answered totalResults 221980 on
            # 2026-12-26T11:4xZ), so a later page claiming a figure small enough for `start` to be
            # past it contradicts the same run's first page and is arXiv answering with nothing,
            # which `start >= total` alone reads as the end of the listing. `first_total` must
            # therefore exist: a page 0 that carried no count leaves the run with no yardstick at
            # all, and an unmeasurable entry-less page is recorded, not believed. Anything that
            # fails any bar is recorded exactly as a refusal is, because that is what it is. It does
            # not re-raise: the earlier pages are already stored, the err is the report, and raising
            # would skip the 35-day trim and the empty-store check below.
            if total and first_total and start >= total and total >= first_total:
                covered = True
            else:
                # `since` dates the DEBT, not the run that noticed it, and GAP_ALERT_H is read off
                # the marker by the refusal arm above. So this arm must carry an existing `since`
                # forward: a marker written here on top of a refusal streak's would otherwise drop
                # it, the next refusal would stamp `since` with its own `now`, and a gap owed for
                # days would never fail the unit as long as one entry-less page kept landing
                # between the refusals that date it. An undated gap is stamped here for the same
                # reason the refusal arm stamps one: this arm's gap is owed just as long.
                GAP.write_text(json.dumps({"cut": cut, "start": start,
                                           "since": since or time.time()}))
                why = (f"its own totalResults says {total}, and page 0 of this run said "
                       f"{first_total}" if first_total else
                       f"page 0 of this run carried no totalResults, so there is nothing to measure "
                       f"this page's {total} against")
                errlog.err(f"research-watch fetch: arXiv returned a page with no listings at "
                           f"start={start} while {why}, so the window is NOT read back to "
                           f"{datetime.fromtimestamp(cut, timezone.utc):%Y-%m-%dT%H:%M:%SZ}; "
                           f"recorded in {GAP.name} as a gap, which the next run fetches back to")
            break
        old, fresh = 0, []
        for r in rows:
            ts = datetime.fromisoformat(r["published"].replace("Z", "+00:00")).timestamp()
            if ts < cut:
                old += 1
            elif r["id"] not in have:
                r["ts"] = int(ts); have[r["id"]] = r; fresh.append(r)
        with open(CAND, "a") as fh:
            fh.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in fresh)
        new += fresh
        if old == len(rows):
            covered = True
            break
        start += page
        time.sleep(3)                                  # arXiv asks for 3 s between API calls
    if covered:
        GAP.unlink(missing_ok=True)                    # read back to `cut`: nothing is owed
    elif start >= CONF["fetch_max"]:                   # fell out of the loop, which is now the only
        # way to be uncovered without the entry-less arm above having reported its own reason.
        # Budget ran out with the last page still newer than `cut`, so the listings between it and
        # `cut` were read by nobody and no later run reads them (the loop pages newest-first and
        # `cut` moves 24 h forward every day). SAID, NOT RECORDED as a gap: GAP is the next run's
        # floor, not a report, and `cut` above only ever moves OLDER (min()), so writing it here
        # widens tomorrow's window -- which needs more pages than the budget that just ran out --
        # and the window ratchets to the WEEK_DAYS clamp, where only a `covered` exit can clear it
        # and a wider window makes one less likely. A refused page is transient and worth
        # re-fetching; an exhausted budget is a setting that no longer fits the window.
        errlog.err(f"research-watch fetch: read the whole fetch_max of {CONF['fetch_max']} listings "
                   f"({start // page} page(s)) and the oldest was still newer than the {days}-day "
                   f"cut {datetime.fromtimestamp(cut, timezone.utc):%Y-%m-%dT%H:%M:%SZ}, so the "
                   "listings between them were never read and no later run reads them; this is not "
                   "recorded as a gap because re-fetching cannot fix a budget: raise fetch_max in "
                   "services/research/research.json or narrow --days")
    # Keep the store to five weeks: the weekly run reads one, feedback may refer back a few.
    keep = [r for r in have.values() if r.get("ts", 0) > time.time() - 35 * 86400]
    if len(keep) < len(have):
        CAND.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep))
    print(f"research-watch fetch: {len(new)} new listings, {len(keep)} held")
    if not new and not have:
        errlog.die("research-watch fetch: arXiv returned no listings at all, so the weekly "
                   "proposal will have nothing to choose from")
    return len(new)


# --- keywords ---------------------------------------------------------------------------------
def load_keywords():
    d = json.loads(KEYWORDS.read_text())
    terms = {str(k).lower().strip(): float(v) for k, v in (d.get("terms") or {}).items()
             if str(k).strip()}
    if not terms:
        errlog.die(f"research-watch: {KEYWORDS} holds no terms, so nothing can be ranked")
    return d, terms


def kw_change(action, term, weight, why, by):
    """One change to the keyword file, logged. Returns True if the file changed."""
    d, terms = load_keywords()
    term = " ".join(str(term).lower().split())
    if not term or len(term) > 60:
        raise ValueError(f"not a usable term: {term!r}")
    if action == "add":
        if terms.get(term) == weight:
            return False
        d["terms"][term] = weight
    elif action == "rm":
        hit = [k for k in d["terms"] if k.lower().strip() == term]
        if not hit:
            return False
        if len(terms) <= MIN_TERMS:
            raise ValueError(f"the list is at its floor of {MIN_TERMS} terms; add before removing")
        for k in hit:
            del d["terms"][k]
    else:
        raise ValueError(f"unknown keyword action {action!r}")
    KEYWORDS.write_text(json.dumps(d, ensure_ascii=False, indent=1) + "\n")
    with open(KW_LOG, "a") as fh:
        fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                             "by": by, "action": action, "term": term,
                             "weight": weight if action == "add" else None,
                             "why": " ".join(str(why or "").split())[:300]}, ensure_ascii=False) + "\n")
    return True


def score(paper, terms):
    """(score, matched terms). A title hit counts double; a term is a whole-word phrase."""
    title, abstract = paper["title"].lower(), paper["abstract"].lower()
    s, hits = 0.0, []
    for term, w in terms.items():
        rx = re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])")
        n = 2 * bool(rx.search(title)) + bool(rx.search(abstract))
        if n:
            s += w * n; hits.append(term)
    return s, hits


def shortlist(papers, terms, week):
    """-> (shown, hit counts). TOP_N by score, then EXPLORE at random from the unmatched."""
    scored, counts = [], {t: 0 for t in terms}
    for p in papers:
        s, hits = score(p, terms)
        for t in hits:
            counts[t] += 1
        scored.append((s, p, hits))
    matched = sorted((x for x in scored if x[0] > 0), key=lambda x: (-x[0], x[1]["id"]))
    unmatched = sorted((x for x in scored if x[0] == 0), key=lambda x: x[1]["id"])
    rnd = random.Random(week)                          # same week, same sample: --dry shows the real one
    shown = [dict(p, via="keywords", matched=h) for _, p, h in matched[:TOP_N]]
    shown += [dict(p, via="explore", matched=[])
              for _, p, _ in rnd.sample(unmatched, min(EXPLORE, len(unmatched)))]
    return shown, counts


# --- the agent --------------------------------------------------------------------------------
def ask(prompt, timeout):
    from run import run_agent
    return run_agent("scout", prompt, timeout=timeout,
                     extra=[x for k in ("model", "effort") if CONF.get(k)
                            for x in (f"--{k}", CONF[k])])


def parse_json(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError("no JSON object in scout's answer: %r" % (text or "")[:300])
    return json.loads(m.group(0))


def _tail(path, n):
    if not path.exists():
        return []
    out = []
    for ln in path.read_text().splitlines()[-n:]:
        try:
            out.append(json.loads(ln))
        except ValueError as exc:
            errlog.skip(f"research-watch: parsing {path.name}", exc)
    return out


RANK = """RANKING. Follow your CLAUDE.md. Week {week}.

INTEREST PROFILE (what the operator's estate is and where it is weak):
{profile}

ALREADY PROPOSED (never pick these again):
{proposed}

HIS ANSWERS TO EARLIER PROPOSALS (newest last):
{feedback}

KEYWORD LIST with this week's hit counts and, where known, last week's (term: weight, hits):
{kw}

PAPERS ({n}). `via` says how each reached you: "keywords" matched the list, "explore" matched
NOTHING and was drawn at random so that vocabulary the list lacks can be seen at all.
{papers}

Pick the THREE papers most likely to yield a concrete, small, testable improvement to this estate.
Prefer measured results over position papers. Then maintain the keyword list: add terms the field
now uses for things in the profile (an "explore" paper you liked is the strongest evidence of a
missing term), remove terms that are dead or only match noise. Changing nothing is a fine answer.

Finish with ONLY this JSON:
{{"top": ["id", "id", "id"],
 "keywords": {{"add": [{{"term": "...", "weight": 1-3, "why": "..."}}], "remove": [{{"term": "...", "why": "..."}}]}}}}
"""

WRITE = """PROPOSAL. Follow your CLAUDE.md. Week {week}.

Read these papers in full with the Read tool before writing anything:
{files}

Then read what you need of the estate to place the idea: start with
~/projects/private-data/estate/analyst-findings.md and ~/projects/private-data/research/profile.md,
and open the code or docs of the component you have in mind (~/projects/moprox-tooling/services,
~/projects/moprox-homelab). Name a component only after opening it.

Choose the ONE paper that gives the best proposal and write it. If a paper is marked "abstract
only", prefer one you could read in full.

Finish with ONLY this JSON:
{{"paper_id": "...",
 "title": "the proposal in under 12 words",
 "telegram": "the post, see CLAUDE.md for its form, under {tg_max} characters",
 "body": "the full proposal in markdown, see CLAUDE.md for its sections"}}
"""


def paper_text(pid):
    """Download a paper's full text to PAPERS/<id>.txt. Returns (path, 'full' | 'abstract only')."""
    PAPERS.mkdir(parents=True, exist_ok=True)
    out = PAPERS / f"{pid}.txt"
    try:
        page = _get(f"https://arxiv.org/html/{pid}", timeout=90, waits=PAPER_WAITS)
        page = re.sub(r"(?is)<(script|style|nav|header|footer|annotation)\b.*?</\1>", " ", page)
        text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", page))
        text = re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()
        if len(text) > 8000:
            out.write_text(text[:TEXT_MAX])
            return out, "full"
        why = f"its HTML page holds only {len(text)} characters"
    except Exception as exc:
        why = f"{type(exc).__name__}: {exc}"
    # Not every paper has an HTML rendering. Said plainly to the agent and in the journal, because
    # a proposal built on an abstract must not read as one built on the paper.
    errlog.warn(f"research-watch: no full text for {pid} ({why}); scout gets the abstract only")
    return None, "abstract only"


def clean(text):
    """The operator's house rule for anything he reads: no em dashes."""
    return re.sub(r"\s*—\s*", ": ", text or "").replace("–", "-")


def weekly(dry):
    week = datetime.now().strftime("%G-W%V")
    done = {r.get("week") for r in _tail(PROPOSED, 500)}
    if week in done and not dry:
        print(f"research-watch: {week} already has its proposal; nothing to do")
        return 0
    d, terms = load_keywords()
    cut = time.time() - WEEK_DAYS * 86400
    seen_ids = {r.get("paper_id") for r in _tail(PROPOSED, 500)}
    papers = [p for p in load_candidates().values() if p.get("ts", 0) >= cut and p["id"] not in seen_ids]
    if len(papers) < 20:
        errlog.die(f"research-watch: only {len(papers)} papers fetched in the last {WEEK_DAYS} days, so the "
                   f"fetch is broken; no proposal this week")
    shown, counts = shortlist(papers, terms, week)
    try:
        stats = json.loads(KW_STATS.read_text())
    except FileNotFoundError:
        stats = {}
    prev = stats.get(sorted(stats)[-1], {}) if stats else {}
    kw_lines = "\n".join(f"- {t}: {w:g}, {counts[t]}" + (f" (last week {prev[t]})" if t in prev else "")
                         for t, w in sorted(terms.items()))
    rank = parse_json(ask(RANK.format(
        week=week, profile=PROFILE.read_text(),
        proposed="\n".join(f"- {r.get('paper_id')}: {r.get('title')}" for r in _tail(PROPOSED, 60)) or "(none yet)",
        feedback="\n".join(f"- {r.get('week')}: {r.get('answer')} {r.get('note', '')}" for r in _tail(FEEDBACK, 20)) or "(none yet)",
        kw=kw_lines, n=len(shown),
        papers=json.dumps([{"id": p["id"], "via": p["via"], "title": p["title"],
                            "abstract": p["abstract"][:900]} for p in shown], ensure_ascii=False, indent=1)),
        timeout=1200))
    by_id = {p["id"]: p for p in shown}
    top = [i for i in rank.get("top") or [] if i in by_id][:3]
    if not top:
        errlog.die(f"research-watch: scout picked no paper from the {len(shown)} shown "
                   f"(answer: {str(rank)[:300]}); no proposal this week")

    # The keyword list, as scout wants it. Bounded, logged, and never fatal to the proposal.
    kw = rank.get("keywords") or {}
    changes = []
    for a in (kw.get("add") or [])[:ADD_MAX]:
        try:
            w = min(3.0, max(1.0, float(a.get("weight") or 1)))
            if dry or kw_change("add", a.get("term"), w, a.get("why"), "scout"):
                changes.append(f"+ {a.get('term')} ({w:g}): {a.get('why')}")
        except Exception as exc:
            errlog.err(f"research-watch: could not add keyword {a!r}", exc)
    for r in (kw.get("remove") or [])[:RM_MAX]:
        try:
            if dry or kw_change("rm", r.get("term"), None, r.get("why"), "scout"):
                changes.append(f"- {r.get('term')}: {r.get('why')}")
        except Exception as exc:
            errlog.err(f"research-watch: could not remove keyword {r!r}", exc)
    if not dry:
        stats[week] = counts
        KW_STATS.write_text(json.dumps({k: stats[k] for k in sorted(stats)[-12:]}, indent=1) + "\n")

    files = []
    for pid in top:
        path, how = paper_text(pid)
        if path is None:
            path = PAPERS / f"{pid}.txt"
            path.write_text(f"ABSTRACT ONLY (no full text could be fetched)\n\n{by_id[pid]['title']}\n\n"
                            f"{by_id[pid]['abstract']}\n")
        files.append(f"- {path}  ({how}; arXiv {pid}; reached you via {by_id[pid]['via']}): "
                     f"{by_id[pid]['title']}")
    prop = parse_json(ask(WRITE.format(week=week, files="\n".join(files), tg_max=TG_MAX), timeout=2400))
    pid = str(prop.get("paper_id") or "")
    if pid not in top or not prop.get("telegram") or not prop.get("body"):
        errlog.die(f"research-watch: scout's proposal is unusable (paper_id {pid!r} not among "
                   f"{top}, or text missing); no proposal this week")
    url = f"https://arxiv.org/abs/{pid}"
    post = clean(prop["telegram"]).strip()
    if url not in post:
        post += f"\n{url}"
    if len(post) > TG_MAX + 200:
        errlog.warn(f"research-watch: scout's post is {len(post)} characters, over the {TG_MAX} asked")
    post += f"\n\nReply \"research {week} yes\" to have it planned, or \"no\" with a word on why."
    body = (f"# {clean(prop.get('title') or by_id[pid]['title'])}\n\n"
            f"Week {week}. Paper: [{by_id[pid]['title']}]({url}) (found via {by_id[pid]['via']}).\n\n"
            f"{clean(prop['body']).strip()}\n\n## Also read this week\n"
            + "\n".join(f"- [{by_id[i]['title']}](https://arxiv.org/abs/{i})" for i in top if i != pid)
            + ("\n\n## Keyword list changes\n" + "\n".join(changes) if changes else "") + "\n")
    if dry:
        print(f"--- shown to scout: {len(shown)} of {len(papers)} papers; picked {top}")
        print("--- keyword changes it asked for:\n" + ("\n".join(changes) or "(none)"))
        print("--- telegram post:\n" + post)
        print("--- proposal file:\n" + body)
        return 0
    PROPOSALS.mkdir(parents=True, exist_ok=True)
    (PROPOSALS / f"{week}.md").write_text(body)
    with open(PROPOSED, "a") as fh:
        fh.write(json.dumps({"week": week, "paper_id": pid, "title": clean(prop.get("title") or ""),
                             "via": by_id[pid]["via"]}, ensure_ascii=False) + "\n")
    import tg
    try:
        tg.send(post, agent="research")
    except BaseException as exc:                       # tg.creds() exits with its reason
        errlog.die(f"research-watch: the {week} proposal is filed in {PROPOSALS} but the Telegram "
                   f"post failed, so the operator has not seen it: {exc}")
    print(f"research-watch: posted {week}: {prop.get('title')} ({pid}); {len(changes)} keyword changes")
    return 0


# --- feedback and hand edits ------------------------------------------------------------------
def feedback(week, answer, note):
    f = PROPOSALS / f"{week}.md"
    if not f.exists():
        raise SystemExit(f"no proposal for {week} in {PROPOSALS}")       # hand-run CLI path
    if answer not in ("yes", "no"):
        raise SystemExit("answer must be yes or no")
    issue = ""
    if answer == "yes":
        text = f.read_text()
        title = text.splitlines()[0].lstrip("# ").strip()
        req = urllib.request.Request(ISSUES_API, json.dumps({
            "title": f"Plan the research proposal the operator accepted: {title}",
            "body": f"The operator said yes to the {week} research-watch proposal"
                    + (f" (\"{note}\")" if note else "") + f". Full text: private-data/research/"
                    f"proposals/{week}.md. Scope the smallest experiment it describes and route it.\n\n"
                    + text[:6000],
            "owner": "planner", "by": "research"}).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            issue = (json.loads(r.read().decode()).get("issue") or {}).get("id", "")
    with open(FEEDBACK, "a") as fh:
        fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                             "week": week, "answer": answer, "note": note, "issue": issue},
                            ensure_ascii=False) + "\n")
    print(f"recorded {answer} for {week}" + (f"; filed {issue} for the planner" if issue else ""))
    return 0


def kw_cli(argv):
    if not argv or argv[0] == "list":
        _, terms = load_keywords()
        for t, w in sorted(terms.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"{w:g}  {t}")
        return 0
    try:
        if argv[0] == "add" and len(argv) >= 2:
            w, rest = 2.0, argv[2:]
            if rest and re.fullmatch(r"[0-9.]+", rest[0]):
                w, rest = float(rest[0]), rest[1:]
            changed = kw_change("add", argv[1], w, " ".join(rest), "hand")
        elif argv[0] == "rm" and len(argv) >= 2:
            changed = kw_change("rm", argv[1], None, " ".join(argv[2:]), "hand")
        else:
            raise ValueError("usage: kw [list | add \"<term>\" [weight] [why] | rm \"<term>\" [why]]")
    except ValueError as exc:
        raise SystemExit(f"research-watch kw: {exc}")                     # hand-run CLI path
    print("changed" if changed else "no change")
    return 0


def main(argv):
    if argv[:1] == ["fetch"]:
        days = int(argv[argv.index("--days") + 1]) if "--days" in argv else 3
        fetch(days); return 0
    if argv[:1] == ["weekly"]:
        return weekly("--dry" in argv)
    if argv[:1] == ["feedback"] and len(argv) >= 3:
        return feedback(argv[1], argv[2].lower(), " ".join(argv[3:]))
    if argv[:1] == ["kw"]:
        return kw_cli(argv[1:])
    print(__doc__.strip().split("\n\n")[-1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
