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
print("test_research_watch: ok")
