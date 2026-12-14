#!/usr/bin/env python3
"""What the baseline's numbers rest on in run.py: the predict prompt leaks nothing, a reply that
cannot be read is a failure and never "none", the spend gate, and the scoring. No model is called
and nothing outside a temp dir is written.

    python3 services/loop/lessons/test_run.py
"""
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run

results = []


def check(name, got, want):
    ok = got == want
    results.append(ok)
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else f"\n     got  {got!r}\n     want {want!r}"))


tmp = Path(tempfile.mkdtemp(prefix="lessons-run-"))
LENS = [("check", "CHECKTEXT"), ("claim", "CLAIMTEXT")]

# ---- the predict prompt ------------------------------------------------------------------------
pair = {"kind": "pair", "n": 1001, "primary": True, "claim": "X holds", "verifier": "print('v')",
        "objections": {"claim": "SECRET-OBJECTION"}, "answer_fact": "SECRET-FACT", "slug": "SECRET-SLUG",
        "verdict": "CONCEDED", "answer_verifier": "SECRET-AV", "lenses": ["claim"], "is_answer": False,
        "m": 1050, "m_source": "SECRET-SRC", "claim_source": "ledger"}
ctrl = {"kind": "control", "n": 1002, "claim": "X holds", "verifier": "print('v')", "is_answer": True}
p = run.predict_prompt(pair, LENS)
check("same claim and verifier give the same prompt for a pair and a control", p, run.predict_prompt(ctrl, LENS))
check("no objection, fact, slug, verdict or outcome in it",
      [w for w in ("SECRET", "CONCEDED", "UPHELD", "disputed", "DISPUTED", "1001", "1050", "accepted") if w in p], [])
check("claim, verifier and both lens texts are in it",
      all(w in p for w in ("CLAIM: X holds", "THE VERIFIER THAT PASSED:\n```python\nprint('v')\n```",
                           "[check] CHECKTEXT", "[claim] CLAIMTEXT", '"lens": "check|claim|none"')), True)
check("the live lens texts are loop.py's two claim lenses", [n for n, _ in run.lenses()], ["check", "claim"])

j = run.judge_prompt({"claim": "OBJ-B", "check": "OBJ-A"}, "the predicted thing")
check("judge sees every objection and the prediction",
      all(w in j for w in ("OBJ-A", "OBJ-B", "PREDICTED DEFECT:\nthe predicted thing")), True)
check("judge prompt names no arm", [w for w in ("arm", "Arm", "baseline", "guide") if w in j], [])

# ---- reading replies ---------------------------------------------------------------------------
check("plain", run.parse_predict('{"defect": "d", "lens": "check"}'), {"defect": "d", "lens": "check"})
check("fenced, with prose", run.parse_predict('Here:\n```json\n{"defect": " d ", "lens": "claim"}\n```\nok'),
      {"defect": "d", "lens": "claim"})
check("empty defect is a real none", run.parse_predict('{"defect": "", "lens": "none"}'), {"defect": "", "lens": "none"})
check("braces in prose before the answer", run.parse_predict('uses {x} and {"a": 1} then {"defect": "d", "lens": "check"}'),
      {"defect": "d", "lens": "check"})
check("no JSON is not none", run.parse_predict("I see no defect."), None)
check("empty reply is not none", run.parse_predict(""), None)
check("unknown lens is unreadable", run.parse_predict('{"defect": "d", "lens": "both"}'), None)
check("defect not a string", run.parse_predict('{"defect": null, "lens": "none"}'), None)
check("judge true", run.parse_judge('{"hit": true, "why": "same"}'), {"hit": True, "why": "same"})
check("judge needs a boolean", run.parse_judge('{"hit": "yes"}'), None)
check("judge no JSON", run.parse_judge("hit"), None)

# ---- spend -------------------------------------------------------------------------------------
ENV = {"total_cost_usd": 0.25, "num_turns": 1, "duration_ms": 9, "is_error": False,
       "usage": {"input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 5,
                 "cache_creation_input_tokens": 6}}
check("usage row has log_usage()'s fields",
      run.usage_row(ENV, "predict[A]", now=7),
      {"ts": 7, "agent": "loop-lessons", "outcome": "predict[A]", "cost_usd": 0.25, "turns": 1, "ms": 9,
       "in": 3, "out": 4, "cache_read": 5, "cache_write": 6, "error": False})
check("a call with no envelope still makes a row", run.usage_row(None, "predict-failed[A]", now=7)["cost_usd"], 0)

usage = tmp / "usage.jsonl"
now = time.time()
usage.write_text("\n".join(json.dumps(r) for r in [
    {"ts": now - 60, "agent": "loop-lessons", "outcome": "predict[A]", "cost_usd": 1.0},
    {"ts": now - 6 * 3600, "agent": "loop-lessons", "outcome": "judge[A]", "cost_usd": 2.0},
    {"ts": now - 60, "agent": "loop-lessons", "outcome": "predict-failed[A]", "cost_usd": 0.5},
    {"ts": now - 60, "agent": "loop-lessons", "outcome": "predict[B]", "cost_usd": 4.0},
    {"ts": now - 60, "agent": "loop-analyst", "outcome": "ok", "cost_usd": 100.0},
]) + "\n")
check("window: our own rows of the last 5 h, every arm; total: this arm, any age",
      run.spent(usage, "A", now=now), (5.5, 3.5))
check("no usage log yet", run.spent(tmp / "absent.jsonl", "A"), (0.0, 0.0))

slept = []


def fake_sleep(s):
    slept.append(s)
    usage.write_text("")                       # the window has rolled over


usage.write_text(json.dumps({"ts": now, "agent": "loop-lessons", "outcome": "predict[A]", "cost_usd": 8.0}) + "\n")
run.Gate(usage, "A", sleep=fake_sleep).wait()
check("at 8 USD in the window the gate sleeps, then lets the call through", slept, [run.THROTTLE_SLEEP_S])
usage.write_text(json.dumps({"ts": now - 9 * 3600, "agent": "loop-lessons", "outcome": "judge[A]", "cost_usd": 30.0}) + "\n")
g = run.Gate(usage, "A", sleep=fake_sleep)
try:
    g.wait()
    got = "let through"
except run.HardStop as exc:
    got = "hard stop" if "30" in str(exc) else str(exc)
check("at 30 USD for the arm the gate stops for good", got, "hard stop")
usage.write_text("")
try:
    g.wait()
    got = "let through"
except run.HardStop:
    got = "still stopped"
check("...and stays stopped", got, "still stopped")

# ---- one call: retry once, then failed ---------------------------------------------------------
usage.write_text("")
gate = run.Gate(usage, "A", sleep=fake_sleep)
runs = tmp / "runs" / "A"
runs.mkdir(parents=True)
replies = []


def fake(prompt, cwd):
    return replies.pop(0)


def env(text, **kw):
    return dict(ENV, result=text, modelUsage={"m-1": {}}, **kw)


replies[:] = [(env("no json here"), None), (env('{"defect": "d", "lens": "check"}'), None)]
r = run.do_call("predict", 1, "P", run.parse_predict, runs / "predict-1.json", gate, "A", {}, call=fake, usage=usage)
check("unreadable reply is retried once and the retry counts",
      (r["status"], r["defect"], len(r["attempts"]), r["cost_usd"]), ("ok", "d", 2, 0.5))
replies[:] = [(None, "timed out"), (env("x", is_error=True), "exit 1")]
r = run.do_call("predict", 2, "P", run.parse_predict, runs / "predict-2.json", gate, "A", {}, call=fake, usage=usage)
check("two failures are recorded as failed, with no defect field at all",
      (r["status"], "defect" in r, json.loads((runs / "predict-2.json").read_text())["status"]), ("failed", False, "failed"))
replies[:] = [(env('{"defect": "d", "lens": "check"}', num_turns=3), None), (env('{"defect": "", "lens": "none"}'), None)]
r = run.do_call("predict", 3, "P", run.parse_predict, runs / "predict-3.json", gate, "A", {}, call=fake, usage=usage)
check("a reply that took more than one turn is not accepted", (r["attempts"][0]["ok"], r["status"], r["defect"]), (False, "ok", ""))
rows = [json.loads(l) for l in usage.read_text().splitlines()]
check("every attempt is in the usage log, failures marked",
      [x["outcome"] for x in rows],
      ["predict-failed[A]", "predict[A]", "predict-failed[A]", "predict-failed[A]", "predict-failed[A]", "predict[A]"])
check("output files are private", oct((runs / "predict-1.json").stat().st_mode & 0o777), "0o600")
check("an existing output is skipped; a failed one only with --retry-failed",
      (run._existing(runs / "predict-1.json", True)["status"], run._existing(runs / "predict-2.json", False)["status"],
       run._existing(runs / "predict-2.json", True), run._existing(runs / "predict-9.json", False)),
      ("ok", "failed", None, None))

# ---- scoring -----------------------------------------------------------------------------------
runs = tmp / "runs" / "S"
runs.mkdir(parents=True)


def P(n, defect=None, lens="none", status="ok"):
    rec = {"status": status, "attempts": [{"models": ["m-1"]}], "cost_usd": 0.1}
    if status == "ok":
        rec.update(defect=defect, lens=lens)
    (runs / f"predict-{n}.json").write_text(json.dumps(rec))


def J(n, hit, judged, status="ok"):
    (runs / f"judge-{n}.json").write_text(json.dumps(
        {"status": status, "attempts": [{}], "cost_usd": 0.05, "hit": hit, "defect_judged": judged}))


def pr(n, lenses, ans=False):
    return {"kind": "pair", "n": n, "lenses": lenses, "is_answer": ans, "objections": {l: "o" for l in lenses}}


cs = {1: pr(1, ["claim"]), 2: pr(2, ["check", "claim"], True), 3: pr(3, ["check"]), 4: pr(4, ["claim"]),
      5: pr(5, ["claim"]), 6: pr(6, ["claim"]),
      11: {"kind": "control", "n": 11, "is_answer": True}, 12: {"kind": "control", "n": 12, "is_answer": False},
      13: {"kind": "control", "n": 13, "is_answer": False}, 14: {"kind": "control", "n": 14, "is_answer": False}}
P(1, "d1", "claim"); J(1, True, "d1")              # hit
P(2, "d2", "check"); J(2, False, "d2")             # judged a miss
P(3, "", "none")                                   # said none: a miss with no judge call
P(4, status="failed")                              # predict failed: unscored, not a miss
P(5, "d5", "claim"); J(5, True, "older text")      # judge saw another prediction: unscored
P(6, "d6", "claim")                                # not judged yet: unscored
P(11, "d", "check"); P(12, "", "none"); P(13, status="failed")   # 14: not run
title, body, counts = run.report(cs, runs, "A")
check("title", title, "Audit-lessons baseline: A hit 1 of 6, 1 false alarms of 4")
check("counts", (counts["hits"], counts["alarms"], counts["unscored"], counts["calls"], round(counts["cost"], 2)),
      (1, 1, 5, 12, 1.05))
check("hits, misses and unscored are kept apart",
      "HITS: 1 of 6 disputed claims (miss 2, unscored 3)." in body, True)
check("false alarms: an empty defect is quiet, a failure is unscored",
      "FALSE ALARMS: 1 of 4 control claims (none named 1, unscored 2)." in body, True)
check("split by is_answer", "by is_answer: answers 0 of 1, not answers 1 of 5" in body, True)
check("split by the audit's lens", "both 0 of 1, check only 0 of 1, claim only 1 of 4" in body, True)
check("control split by predicted lens", "[check] 1 of 1" in body and "[none] 0 of 1" in body, True)
check("failures counted", "failed after the retry: predict 2, judge 0" in body, True)
check("the stale judge is named", "STALE judge files (the prediction changed after the judge ran): [5]" in body, True)

print("\n%d/%d passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
