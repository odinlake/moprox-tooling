#!/usr/bin/env python3
"""What step 3's numbers rest on in guides.py and run.py: no test case reaches a learn, review or
merge prompt, the guide block is the only change to the predict prompt (arm A's prompt is
unchanged, checked against the sha256 recorded in runs/A where that exists, i.e. on claude-loop),
replies that cannot be read are failures, the cap is enforced without cutting text, the joint
B+C hard stop, McNemar and the report (no guide text on the board). No model is called; only a temp dir is written.

    python3 services/loop/lessons/test_guides.py
"""
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guides
import run

results = []


def check(name, got, want):
    ok = got == want
    results.append(ok)
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else f"\n     got  {got!r}\n     want {want!r}"))


def raises(fn, exc=BaseException):
    try:
        fn()
    except exc:
        return True
    return False


tmp = Path(tempfile.mkdtemp(prefix="lessons-guides-"))
LENS = [("check", "CHECKTEXT"), ("claim", "CLAIMTEXT")]

# ---- the predict prompt: A unchanged, B/C one block ---------------------------------------------
case = {"kind": "pair", "n": 1001, "claim": "X holds", "verifier": "print('v')"}
a = run.predict_prompt(case, LENS)
b = run.predict_prompt(case, LENS, "GUIDE-TEXT")
block = "LESSONS FROM EARLIER AUDITS OF THIS ANALYST:\nGUIDE-TEXT\n\n"
check("the guide block sits right before 'You have no tools' and nothing else differs",
      b, a.replace("You have no tools", block + "You have no tools", 1))
check("guide=None is arm A's text", run.predict_prompt(case, LENS, None), a)

real = run.OUT / "runs" / "A"
if (real / "predict-1001.json").exists():
    import hashlib
    cases, _ = run.load_cases(run.OUT)
    lt = run.lenses()
    for n in (1001, 1002, 1207):
        rec = json.loads((real / f"predict-{n}.json").read_text())
        check(f"arm A prompt for {n} is byte for byte the recorded one",
              hashlib.sha256(run.predict_prompt(cases[n], lt).encode()).hexdigest(), rec["prompt_sha256"])
else:
    print("skip arm A sha256 check: no runs/A here (it runs on claude-loop)")

# ---- no test case reaches a learn, review or merge prompt --------------------------------------
pair = {"kind": "pair", "n": 571, "primary": True, "claim": None, "verifier": "VER", "m": 572,
        "objections": {"check": "OBJ-CHECK", "claim": "OBJ-CLAIM"}, "answer_fact": "FACT", "answer_verifier": "AVER"}
lp = guides.learn_prompt(pair)
check("learn prompt has both versions and both objections",
      all(w in lp for w in ("VER", "OBJ-CHECK", "OBJ-CLAIM", "FACT", "AVER", "not archived")), True)
check("learn prompt for a test N fails", raises(lambda: guides.learn_prompt(dict(pair, n=1001)), AssertionError), True)
check("review prompt for a test N fails",
      raises(lambda: guides.review_prompt(dict(pair, n=1207), [], "S"), AssertionError), True)
check("B entries with a test N fail",
      raises(lambda: guides.b_entries({"accepted": [(1050, {"when": "w", "check": "c", "evidence": "e"})]}),
             AssertionError), True)
check("C entries with a test N fail",
      raises(lambda: guides.c_entries({1100: {"answer_fact": "f"}}), AssertionError), True)


def mkset(train_ns, m_of=None, low=1001):
    d = tmp / f"set{len(list(tmp.iterdir()))}"
    d.mkdir()
    recs = [dict(pair, n=n, m=(m_of or {}).get(n, n + 1)) for n in train_ns]
    (d / "cases.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    (d / "split.json").write_text(json.dumps({"train": train_ns, "test_disputed": [1001, 1002],
                                              "test_control": [1003], "lowest_test_n": low}))
    return d


ok_ns = list(range(500, 564))
check("64 training pairs below 1001 load", len(guides.train_cases(mkset(ok_ns))[0]), 64)
check("a training N at or above 1001 dies", raises(lambda: guides.train_cases(mkset(ok_ns[:-1] + [1004]))), True)
check("a training pair answered by a test cycle dies",
      raises(lambda: guides.train_cases(mkset(ok_ns, {500: 1002}))), True)

md = tmp / "CLAUDE.md"
md.write_text("# a\n## x\nno\n### After the verifier, an audit\nAUDIT-1\nAUDIT-2\n## Your remit\nno\n"
              "## Epistemics — the operator\nEPI\n## When\nno\n")
s = guides.analyst_sections(md)
check("the two analyst sections, each to the next heading",
      ("AUDIT-2" in s, "EPI" in s, "remit" in s, "no" in s), (True, True, False, False))

# ---- replies -----------------------------------------------------------------------------------
check("learn: zero items is an answer", guides.parse_learn('{"items": []}'), {"items": []})
check("learn: two items", len(guides.parse_learn(json.dumps({"items": [{"when": "w", "check": "c", "evidence": "e"}] * 2}))["items"]), 2)
check("learn: three items is unreadable", guides.parse_learn(json.dumps({"items": [{"when": "w", "check": "c", "evidence": "e"}] * 3})), None)
check("learn: missing evidence is unreadable", guides.parse_learn('{"items": [{"when": "w", "check": "c"}]}'), None)
check("learn: no JSON is a failure, not zero items", guides.parse_learn("Nothing general here."), None)
pr = guides.make_parse_review(2)
check("review: one verdict per item, in order",
      pr('{"verdicts": [{"item": 1, "accept": true, "reason": "accepted", "why": "y"}, '
         '{"item": 2, "accept": false, "reason": "already said", "why": "z"}]}')["verdicts"][1]["reason"], "already said")
check("review: too few verdicts", pr('{"verdicts": [{"item": 1, "accept": true, "reason": "accepted"}]}'), None)
check("review: accept with a rejecting reason is unreadable",
      pr('{"verdicts": [{"item": 1, "accept": true, "reason": "unsupported"}, {"item": 2, "accept": false, "reason": "not general"}]}'), None)
check("merge: an empty list is a failure", guides.parse_merge('{"items": []}'), None)

# ---- the merge: groups, rounds, the cap --------------------------------------------------------
usage = tmp / "usage.jsonl"
usage.write_text("")
gate = run.Gate(usage, run.STEP3_ARMS, cap=run.STEP3_CAP, sleep=lambda s: None)
calls = []


def env(text):
    return {"result": text, "total_cost_usd": 0.1, "num_turns": 1, "usage": {}, "modelUsage": {"m": {}}}


def fake_short(prompt, cwd):
    calls.append(prompt)
    return env(json.dumps({"items": [{"when": f"w{len(calls)}", "check": "c"}]})), None


real_call = run.claude_once
run.claude_once = fake_short
orig_do_call = run.do_call
run.do_call = lambda *a, **k: orig_do_call(*a, call=fake_short, usage=usage, **k)
work = tmp / "work"
work.mkdir()
entries = [(f"e{i}", f"text {i}") for i in range(20)]
items = guides.merge("B", entries, work, gate)
check("20 entries: 3 groups, then one final merge", (len(calls), sorted(p.name for p in work.glob("merge-*"))),
      (4, ["merge-B-r1-g0.json", "merge-B-r1-g1.json", "merge-B-r1-g2.json", "merge-B-r2-g0.json"]))
check("only the final merge is told the cap", ["final list" in p for p in calls], [False, False, False, True])
g0 = next(p for p in calls if "[e0]" in p)
check("groups are taken in order (threads may run them in any order)",
      ("[e7]" in g0, "[e8]" in g0, any("[e8]" in p and "[e15]" in p and "[e16]" not in p for p in calls)),
      (True, False, True))
check("round 2 takes each group's whole list as one entry",
      (calls[-1].count("[merged list 1."), "[merged list 1.2]" in calls[-1]), (3, True))
calls.clear()
w3 = tmp / "w3"
w3.mkdir()
guides.merge("C", [(f"e{i}", "t") for i in range(64)], w3, gate)
check("64 entries: 8 groups and one final, 9 calls", len(calls), 9)
calls.clear()
guides.merge("B", entries, work, gate)
check("a rerun reuses every finished group", len(calls), 0)

LONG = "x" * 2500


def fake_long(prompt, cwd):
    calls.append(prompt)
    return env(json.dumps({"items": [{"when": "w", "check": LONG}, {"when": "v", "check": LONG}]})), None


run.do_call = lambda *a, **k: orig_do_call(*a, call=fake_long, usage=usage, **k)
w2 = tmp / "w2"
w2.mkdir()
check("over the cap twice: the stage fails, nothing is cut",
      raises(lambda: guides.merge("C", entries[:5], w2, gate), guides.StageFailed), True)
check("...after exactly one retry that asks for it shorter",
      (len(calls), "shorter" in calls[-1]), (2, True))
rows = [json.loads(l) for l in usage.read_text().splitlines()]
check("usage outcomes carry the guide's arm", sorted({r["outcome"] for r in rows}), ["merge[B]", "merge[C]"])
run.do_call = orig_do_call
run.claude_once = real_call

# ---- the joint hard stop -----------------------------------------------------------------------
now = time.time()
usage.write_text("\n".join(json.dumps(r) for r in [
    {"ts": now - 9 * 3600, "agent": "loop-lessons", "outcome": "learn[B]", "cost_usd": 50.0},
    {"ts": now - 9 * 3600, "agent": "loop-lessons", "outcome": "merge[C]", "cost_usd": 40.0},
    {"ts": now - 9 * 3600, "agent": "loop-lessons", "outcome": "predict[A]", "cost_usd": 14.0}]) + "\n")
check("B and C rows count together, A's do not", run.spent(usage, ("B", "C"), now=now), (0.0, 90.0))
check("at 90 USD over B+C the gate stops", raises(lambda: run.Gate(usage, ("B", "C"), cap=90.0).wait(), run.HardStop), True)
check("arm A's own cap is untouched", run.spent(usage, "A", now=now)[1], 14.0)

# ---- McNemar and the paired table --------------------------------------------------------------
check("McNemar 10 to 2 (the proposal's example)", round(guides.mcnemar(10, 2), 3), 0.039)
check("McNemar no discordant pairs", guides.mcnemar(0, 0), 1.0)
check("McNemar 3 to 3", guides.mcnemar(3, 3), 1.0)
x = {1: "hit", 2: "hit", 3: "miss", 4: "miss", 5: "unscored"}
y = {1: "hit", 2: "miss", 3: "hit", 4: "miss", 5: "hit"}
check("paired table", guides.paired(x, y, "B", "A").splitlines()[0],
      "B against A: both 1, only B 1, only A 2, neither 1; exact two-sided McNemar p = 1.0000")

# ---- the guide file ----------------------------------------------------------------------------
t = {"written": 9, "accepted": [(1, {})] * 7}
h = guides.header("B", t)
check("B header: date, cutoff, written / accepted", ("cutoff cycle 999" in h, "written 9 / accepted 7" in h), (True, True))
check("C header fits the 120 allowed", len(guides.header("C")) <= 120, True)
check("rendered guide", guides.guide_text("B", [{"when": "a claim counts rows", "check": "the source"}], "H"),
      "H\n1. When a claim counts rows\n   Check: the source\n")

# ---- the report: no guide text on the board -----------------------------------------------------
# The board is read by the analyst, and the guides are kept from it: report() names each guide's
# length and sha256, never its text.
ro = tmp / "report"
for d in ("guides/work", "runs/A", "runs/B", "runs/C"):
    (ro / d).mkdir(parents=True)
SENTINEL = "GUIDE-SENTINEL-7f3a"
(ro / "guides" / "B.md").write_text(f"H\n1. When {SENTINEL}\n   Check: it\n")
(ro / "guides" / "C.md").write_text("H\n1. When c\n   Check: d\n")
(ro / "split.json").write_text(json.dumps({"test_disputed": [1001], "test_control": [1002], "train": [],
                                           "lowest_test_n": 1001}))
(ro / "cases.jsonl").write_text(json.dumps(dict(pair, n=1001, claim="X holds", m=1002, lenses=["check"])) + "\n"
                                + json.dumps({"kind": "control", "n": 1002, "claim": "Y", "verifier": "V"}) + "\n")
rt = {"accepted": [(1, {})] * 20, "learn_ok": 20, "pairs": 20, "written": 20, "zero_item_pairs": 0,
      "reasons": {"accepted": 20}, "learn_failed": [], "review_failed": [], "learn_missing": [],
      "review_missing": []}
_, rbody, _ = guides.report(ro, {}, rt, note="probe")
check("report: guide B is on the board by length and sha256", "GUIDE B (" in rbody and "sha256" in rbody, True)
check("report: guide B's text is not on the board", SENTINEL in rbody, False)

print("\n%d/%d passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
