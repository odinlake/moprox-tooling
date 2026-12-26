#!/usr/bin/env python3
"""research-watch: scoring, the explore sample, and bounded keyword changes. No network, no agent.

    python3 services/research/test_research_watch.py
"""
import json, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import research_watch as rw

tmp = Path(tempfile.mkdtemp(prefix="rw-"))
rw.KEYWORDS, rw.KW_LOG = tmp / "keywords.json", tmp / "log.jsonl"
terms0 = {f"filler term {i}": 1 for i in range(rw.MIN_TERMS - 2)}
terms0.update({"agent memory": 3, "mcp": 2})
rw.KEYWORDS.write_text(json.dumps({"_doc": "x", "terms": terms0}))
_, terms = rw.load_keywords()

P = lambda i, t, a: {"id": f"2612.{i:05d}", "title": t, "abstract": a}
s, hits = rw.score(P(1, "Agent Memory for long tasks", "we study agent memory"), terms)
assert s == 9 and hits == ["agent memory"], (s, hits)          # title counts double, plus abstract
assert rw.score(P(2, "Compact MCP servers", ""), terms)[0] == 4
assert rw.score(P(3, "The mcpx protocol", "management memory agent"), terms)[0] == 0   # whole words, in order

papers = [P(i, "Agent memory study" if i < 60 else "Protein folding", "") for i in range(200)]
shown, counts = rw.shortlist(papers, terms, "2026-W51")
assert len(shown) == rw.TOP_N + rw.EXPLORE and counts["agent memory"] == 60
assert [p["via"] for p in shown].count("explore") == rw.EXPLORE
assert all(p["title"] == "Protein folding" for p in shown if p["via"] == "explore")
assert shown == rw.shortlist(papers, terms, "2026-W51")[0]      # same week, same sample
assert shown != rw.shortlist(papers, terms, "2026-W52")[0]      # another week, another sample

# keyword changes: logged, idempotent, and the list has a floor
assert rw.kw_change("add", "  Context  Rot ", 2.0, "new term in the field", "scout") is True
assert rw.kw_change("add", "context rot", 2.0, "", "scout") is False
assert "context rot" in rw.load_keywords()[1]
assert rw.kw_change("rm", "context rot", None, "noise", "hand") is True
assert rw.kw_change("rm", "never was there", None, "", "hand") is False
try:
    rw.kw_change("rm", "mcp", None, "", "scout"); raise AssertionError("went below the floor")
except ValueError:
    pass
log = [json.loads(l) for l in rw.KW_LOG.read_text().splitlines()]
assert [(e["by"], e["action"], e["term"]) for e in log] == [("scout", "add", "context rot"),
                                                           ("hand", "rm", "context rot")], log
assert json.loads(rw.KEYWORDS.read_text())["_doc"] == "x"       # the file's own notes survive

feed = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2612.19031v2</id>
<title>A  title
 wrapped</title><summary> An abstract. </summary><published>2026-12-11T18:59:07Z</published>
<category term="cs.MA"/><category term="cs.AI"/></entry>
<entry><id>http://arxiv.org/abs/cs/0501001v1</id><title>old</title><summary/><published>2005-01-01T00:00:00Z</published></entry></feed>"""
assert rw.parse_feed(feed) == [{"id": "2612.19031", "title": "A title wrapped", "abstract": "An abstract.",
                                "cats": ["cs.MA", "cs.AI"], "published": "2026-12-11T18:59:07Z"}]
assert rw.clean("a — b – c") == "a: b - c"
assert rw.parse_json('ok\n{"top": ["1"]}') == {"top": ["1"]}
# _get retries transient refusals (429/5xx/timeouts), never waits less than the backoff, and gives up in the end
import io, urllib.error
class _Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False
def _stub(script):
    calls = []
    def urlopen(req, timeout=None):
        calls.append(req.full_url); step = script[len(calls) - 1]
        if isinstance(step, BaseException): raise step
        return _Resp(step.encode())
    return urlopen, calls
_h429 = urllib.error.HTTPError("u", 429, "Unknown Error", {"Retry-After": "7"}, None)
_h503 = urllib.error.HTTPError("u", 503, "busy", {}, None)
_h404 = urllib.error.HTTPError("u", 404, "nope", {}, None)
slept = []
_real_open, _real_sleep = rw.urllib.request.urlopen, rw.time.sleep
rw.time.sleep = slept.append
try:
    rw.urllib.request.urlopen, calls = _stub([_h429, TimeoutError("read timed out"), _h503, "<feed/>"])
    assert rw._get("http://x") == "<feed/>" and len(calls) == 4
    assert slept == [10, 30, 90], slept                      # Retry-After 7 does not shorten the 10
    for ra, want in (("0", 10), ("45", 45), ("9999", rw.RETRY_AFTER_MAX)):
        slept.clear()
        rw.urllib.request.urlopen, _ = _stub(
            [urllib.error.HTTPError("u", 503, "busy", {"Retry-After": ra}, None), "<feed/>"])
        assert rw._get("http://x") == "<feed/>" and slept == [want], (ra, slept)
    slept.clear()
    rw.urllib.request.urlopen, calls = _stub([_h503] * 5)
    try:
        rw._get("http://x"); raise AssertionError("did not give up")
    except urllib.error.HTTPError as e:
        assert e.code == 503 and len(calls) == 5 and slept == [10, 30, 90, 300], (calls, slept)
    slept.clear()
    rw.urllib.request.urlopen, calls = _stub([_h503] * 5)
    try:
        rw._get("http://x", waits=rw.PAPER_WAITS); raise AssertionError("did not give up")
    except urllib.error.HTTPError:
        assert len(calls) == 4 and slept == [10, 30, 90], (calls, slept)
    slept.clear()
    rw.urllib.request.urlopen, calls = _stub([_h404])
    try:
        rw._get("http://x"); raise AssertionError("retried a 404")
    except urllib.error.HTTPError as e:
        assert e.code == 404 and len(calls) == 1 and slept == []
finally:
    rw.urllib.request.urlopen, rw.time.sleep = _real_open, _real_sleep

# fetch stores each page as it arrives: a first refusal on page 2 only warns, and page 1 is kept
from datetime import datetime, timezone
now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
page1 = feed.replace("2026-12-11T18:59:07Z", now)
def _pages(url, **kw):
    if "start=0&" in url: return page1
    raise _h429
rw.STORE, rw.CAND = tmp / "store", tmp / "store" / "candidates.jsonl"
rw.GAP = tmp / "store" / "fetch-gap.json"      # not the live store: fetch() writes this on a refusal
rw.CONF = {"categories": ["cs.AI"], "fetch_max": 1000}
_real_get, rw._get, rw.time.sleep = rw._get, _pages, lambda s: None
try:
    assert rw.fetch(3) == 1
    assert [json.loads(l)["id"] for l in rw.CAND.read_text().splitlines()] == ["2612.19031"]
    # ... and records the pages BEHIND it, which the next run's own cut (24 h newer) would call old:
    # that run fetches back to THIS run's cut instead, and clears the marker once it has.
    gap = json.loads(rw.GAP.read_text())
    assert gap["start"] == 200 and rw.time.time() - gap["cut"] > 2.9 * 86400, gap
    assert 0 <= rw.time.time() - gap["since"] < 60, gap
    # A streak of refusals: `since` is kept from the first one, and past GAP_ALERT_H the run fails.
    def _refuse(marker, exc=_h429):
        """-> (raised, the marker afterwards)"""
        rw.GAP.write_text(json.dumps(marker))
        def get(url, **kw): raise exc
        rw._get = get
        try:
            rw.fetch(3); raised = False
        except type(exc):
            raised = True
        return raised, json.loads(rw.GAP.read_text())
    t = rw.time.time()
    for hours, want in ((35, False), (37, True)):
        raised, m = _refuse({"cut": gap["cut"], "start": 0, "since": t - hours * 3600})
        assert raised is want and m["since"] == t - hours * 3600 and m["cut"] == gap["cut"], (hours, raised, m)
    raised, m = _refuse({"cut": gap["cut"], "start": 0})     # a marker from before `since` existed
    assert not raised and m["since"] >= t, m
    assert not _refuse(gap, TimeoutError("read timed out"))[0]
    assert _refuse(gap, _h404)[0] and _refuse(gap, ValueError("not a feed"))[0]   # not a refusal: fails at once
    rw.GAP.write_text(json.dumps(gap))
    behind = feed.replace("2612.19031v2", "2612.19032v2").replace(
        "2026-12-11T18:59:07Z", datetime.fromtimestamp(rw.time.time() - 2.5 * 86400, timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%SZ"))
    # An entry-less feed. arXiv serves every shape below with HTTP 200 and means different things by
    # them: "you have paged past the last result" only when its own totalResults says there WAS a
    # result set and `start` is past its end; otherwise "I answered your query with nothing".
    # Measured against the live API 2026-12-26: cat:cs.AI -> totalResults 221980 on page 0 AND on
    # start=200, a query matching nothing -> totalResults 0 with startIndex 0 and no entries.
    OS = 'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"'
    entryless = lambda total, at: (
        f'<feed xmlns="http://www.w3.org/2005/Atom" {OS}><opensearch:totalResults>{total}'
        f'</opensearch:totalResults><opensearch:startIndex>{at}</opensearch:startIndex></feed>')
    # `page1` carries NO opensearch block -- the real shape of a feed served without one -- so a page
    # 0 that gives the run a yardstick has to be built; production page 0 always carries its count.
    counted = lambda total: page1.replace(
        '<feed xmlns="http://www.w3.org/2005/Atom">',
        f'<feed xmlns="http://www.w3.org/2005/Atom" {OS}><opensearch:totalResults>{total}'
        '</opensearch:totalResults>')
    empty = '<feed xmlns="http://www.w3.org/2005/Atom"/>'
    assert rw.feed_total(entryless(2, 400)) == 2 and rw.feed_total(entryless(0, 0)) == 0
    assert rw.feed_total(counted(221980)) == 221980 and rw.feed_total(page1) is None
    assert rw.feed_total(empty) is None and rw.feed_total("not xml") is None
    rw._get = lambda url, **kw: (counted(400) if "start=0&" in url else
                                 behind if "start=200&" in url else entryless(400, 400))
    rw.fetch(1)                           # 1 day: without the gap, 2612.19032 is 1.5 d too old
    assert [json.loads(l)["id"] for l in rw.CAND.read_text().splitlines()] == ["2612.19031", "2612.19032"]
    assert not rw.GAP.exists(), "the gap was re-covered and should have been cleared"
    # The entry-less arm, every bar of it. Each row reaches the arm at start=200 and differs in one
    # thing; only the first is "you paged past the end", so only the first may clear the gap. The
    # last is why the yardstick is pinned to page 0 and not to the first page that happens to carry
    # a count: an entry-less page must not be allowed to certify itself.
    for name, p0, body, clears in (
            ("past_end",     counted(200),    entryless(200, 200),    True),
            ("shrunk",       counted(221980), entryless(5, 200),      False),   # a collapse, not an end
            ("not_past_end", counted(221980), entryless(221980, 200), False),   # 200 is not past it
            ("zero_total",   counted(221980), entryless(0, 200),      False),   # what `start >= total`
            ("empty",        counted(221980), empty,                  False),   # alone gets wrong
            ("no_yardstick", page1,           entryless(200, 200),    False),   # page 0 had no count
    ):
        rw.GAP.write_text(json.dumps({"cut": rw.time.time() - 3 * 86400, "start": 200}))
        errs, _real_err = [], rw.errlog.err
        rw.errlog.err = lambda *a, **kw: errs.append(a[0])
        try:
            rw._get = lambda url, **kw: p0 if "start=0&" in url else body
            rw.fetch(1)
        finally:
            rw.errlog.err = _real_err
        if clears:
            assert not rw.GAP.exists() and not errs, (name, errs)
            continue
        assert rw.GAP.exists(), f"{name}: an entry-less page cleared the gap"
        m = json.loads(rw.GAP.read_text())
        assert m["start"] == 200, (name, m)
        assert 0 <= rw.time.time() - m["since"] < 60, (name, m)   # the table's markers are undated
        assert len(errs) == 1 and "no listings at start=200" in errs[0], (name, errs)
    # `since` dates the debt, not the run that noticed it: an entry-less page landing on a refusal
    # streak's marker keeps the streak's clock, so the next refusal still fails the unit at
    # GAP_ALERT_H instead of restarting from zero (i-20261226-114018).
    t0 = rw.time.time() - (rw.GAP_ALERT_H + 1) * 3600
    rw.GAP.write_text(json.dumps({"cut": rw.time.time() - 3 * 86400, "start": 200, "since": t0}))
    _real_err = rw.errlog.err
    rw.errlog.err = lambda *a, **kw: None
    try:
        rw._get = lambda url, **kw: counted(221980) if "start=0&" in url else entryless(0, 200)
        rw.fetch(1)
    finally:
        rw.errlog.err = _real_err
    kept = json.loads(rw.GAP.read_text())
    assert kept["since"] == t0, kept
    assert _refuse(kept)[0], f"a gap owed since {rw.GAP_ALERT_H + 1} h ago no longer fails the unit"
    rw.GAP.unlink(missing_ok=True)
    # A gap older than the weekly run's window is owed only back to that window: nothing reads further.
    ago = lambda d: datetime.fromtimestamp(rw.time.time() - d * 86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for days, want in ((3, 1), (30, 5)):  # an explicit --days beyond the window is not shortened by a gap
        rw.GAP.write_text(json.dumps({"cut": rw.time.time() - 30 * 86400, "start": 200}))
        stored, calls = rw.CAND.read_text(), []
        stale = feed.replace("2612.19031v2", "2612.19033v2").replace("2026-12-11T18:59:07Z", ago(rw.WEEK_DAYS + 1))
        rw._get = lambda url, **kw: calls.append(url) or stale
        rw.fetch(days)
        assert len(calls) == want, (days, len(calls))
        if days == 3:
            assert rw.CAND.read_text() == stored, "stored a listing no weekly run can read"
            assert not rw.GAP.exists(), "the gap was covered back to the window and should be cleared"
finally:
    rw._get, rw.time.sleep = _real_get, _real_sleep
print("test_research_watch: ok")
