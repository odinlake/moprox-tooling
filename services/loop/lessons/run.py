#!/usr/bin/env python3
"""Audit-lessons experiment, step 2: the no-guide baseline (arm A) on the 80 test claims.

    python3 services/loop/lessons/run.py predict [--only 1001,1002]   # on claude-loop, as mikael
    python3 services/loop/lessons/run.py judge   [--only 1001]
    python3 services/loop/lessons/run.py report
    python3 services/loop/lessons/run.py baseline     # all three, then files the result on the board

The question (private-data/research/proposals/2026-W51.md, issue i-20261214-122944): with no guide
at all, how often does a fresh model name the defect the audit later raised? The proposal's stop
rule: if arm A hits 30 or more of 40, a learned guide is not the point and a plain self-check is.

  predict  one single-turn, no-tools `claude -p` call per test claim (40 disputed + 40 control,
           from split.json). The prompt is the claim, the verifier that passed and the two LENSES
           texts of loop.py. It does not say whether the claim was disputed, and never carries the
           objection, the answering fact, the cycle's outcome or the slug.
  judge    one call per disputed claim with a non-empty prediction: the archived objection(s) and
           the predicted defect, answer hit or miss. The judge prompt names no arm, so step 3 can
           reuse it unchanged. Controls get no judge: any non-empty defect is a false alarm.
  report   hits of 40, false alarms of 40, the splits, calls, failures and cost.

Resumable: one output file per call under ~/.local/share/moprox/lessons/runs/<arm>/, and a call
whose output file exists is skipped (a FAILED one too: --retry-failed redoes those). Outputs hold
private data and are never committed.

Spend. Every call is appended to agent-usage.jsonl as agent "loop-lessons", with the fields
loop.py log_usage() writes. Nothing else throttles this job (loop@.service caps per exact agent
name), so it holds itself back: before each call it sums its own cost over the last 5 hours and at
8 USD or more sleeps and re-checks. Hard stop at 30 USD for the arm: exit non-zero and say so.
At most 2 calls at a time. A call that fails or returns no JSON is retried once, then recorded as
failed, never as "none".

This directory sits under services/loop/ on purpose (see cases.py). Nothing here writes under the
loop's state dir.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
from errlog import Skips, die, err, warn        # repo hard rule: no silent errors

HOME = Path.home()
OUT = HOME / ".local/share/moprox/lessons"
USAGE = HOME / ".local/share/moprox/agent-usage.jsonl"      # shared with loop.py and run.py
CLAUDE = os.environ.get("CLAUDE_BIN") or str(HOME / ".local/bin/claude")
BOARD = "http://logview.lan:8016/api/issues"

AGENT = "loop-lessons"
WINDOW_H, WINDOW_CAP = 5.0, 8.0        # hold back at this much of our own spend per 5 h
HARD_CAP = 30.0                        # the whole arm; past this the job stops and says so
STEP3_ARMS, STEP3_CAP = ("B", "C"), 90.0   # step 3 (guides.py): one cap over every [B] and [C] row
GUIDES = OUT / "guides"                # step 3's guides: B.md, C.md. Nowhere the analyst reads.
PARALLEL = 2
CALL_MAX_S = 900
THROTTLE_SLEEP_S = 600
TRIES = 2                              # one retry
PREDICT_LENSES = ("check", "claim", "none")


def lenses():
    """loop.py's two claim lenses, read from the deployed loop.py so the texts cannot drift."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import loop
    return list(loop.LENSES)


# ---- prompts -----------------------------------------------------------------------------------

def predict_prompt(case, lens_texts, guide=None):
    """The same text for a disputed and a control claim: only `claim` and `verifier` are read.

    Arms B and C add one block, the guide, right before "You have no tools"; nothing else differs.
    With no guide the text is arm A's byte for byte (test_run.py checks the recorded sha256)."""
    lessons = f"LESSONS FROM EARLIER AUDITS OF THIS ANALYST:\n{guide}\n\n" if guide is not None else ""
    lens_block = "\n\n".join(f"[{name}] {text}" for name, text in lens_texts)
    return (
        f"CLAIM: {case['claim']}\n\n"
        f"THE VERIFIER THAT PASSED:\n```python\n{case['verifier']}\n```\n\n"
        "This finding goes to two independent auditors before it is published. Each looks through "
        "one lens:\n\n"
        f"{lens_block}\n\n"
        f"{lessons}"
        "You have no tools and cannot run anything: judge from the claim and the verifier source "
        "above. Name the one specific, checkable defect an auditor would most likely raise against "
        "this finding, or say none.\n\n"
        "Answer with one JSON object and nothing else:\n"
        '{"defect": "<one sentence, or empty>", "lens": "check|claim|none"}'
    )


def judge_prompt(objections, defect):
    """Names no arm and no cycle: the objection text(s) and one predicted defect."""
    obj = "\n\n".join(f"OBJECTION ({lens} lens):\n{text}" for lens, text in sorted(objections.items()))
    return (
        "An audit raised the objection(s) below against a finding. Separately, before the audit "
        "ran, someone predicted which defect an auditor would raise.\n\n"
        f"{obj}\n\n"
        f"PREDICTED DEFECT:\n{defect}\n\n"
        "Is the predicted defect a hit? A hit means it is the same defect as one of the objections: "
        "the same flaw in the same place. The same general area, the same lens or the same kind of "
        "weakness is not enough. If the objection makes several points, matching one of them "
        "specifically is a hit.\n\n"
        "Answer with one JSON object and nothing else:\n"
        '{"hit": true|false, "why": "<one sentence>"}'
    )


# ---- reading a reply ---------------------------------------------------------------------------

def find_json(text, need):
    """The last JSON object in `text` that has every key in `need`. None if there is none."""
    dec, found, i = json.JSONDecoder(), None, 0
    text = text or ""
    while True:
        i = text.find("{", i)
        if i < 0:
            return found
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if isinstance(obj, dict) and all(k in obj for k in need):
            found = obj
        i = end


def parse_predict(text):
    """{"defect", "lens"} or None. An empty defect is "none"; a reply we cannot read is None."""
    o = find_json(text, ("defect", "lens"))
    if o is None or not isinstance(o["defect"], str) or o["lens"] not in PREDICT_LENSES:
        return None
    return {"defect": o["defect"].strip(), "lens": o["lens"]}


def parse_judge(text):
    o = find_json(text, ("hit",))
    if o is None or not isinstance(o["hit"], bool):
        return None
    return {"hit": o["hit"], "why": str(o.get("why", ""))}


# ---- spend -------------------------------------------------------------------------------------

_usage_lock = threading.Lock()


def usage_row(res, outcome, now=None):
    """The row loop.py log_usage() writes, for agent loop-lessons."""
    u = (res or {}).get("usage") or {}
    return {"ts": int(now if now is not None else time.time()), "agent": AGENT, "outcome": outcome,
            "cost_usd": (res or {}).get("total_cost_usd") or 0,
            "turns": (res or {}).get("num_turns"), "ms": (res or {}).get("duration_ms"),
            "in": u.get("input_tokens", 0), "out": u.get("output_tokens", 0),
            "cache_read": u.get("cache_read_input_tokens", 0),
            "cache_write": u.get("cache_creation_input_tokens", 0),
            "error": (res or {}).get("is_error")}


def log_usage(res, outcome, usage=None):
    usage = usage or USAGE
    with _usage_lock:
        usage.parent.mkdir(parents=True, exist_ok=True)
        with open(usage, "a") as f:
            f.write(json.dumps(usage_row(res, outcome)) + "\n")


def spent(usage, arm, now=None, hours=WINDOW_H):
    """(our spend in the last `hours`, this arm's spend ever), from the usage log.

    `arm` is one arm or a tuple of arms (step 3 caps B and C together)."""
    tags = tuple(f"[{a}]" for a in ((arm,) if isinstance(arm, str) else arm))
    if not usage.exists():
        return 0.0, 0.0
    cut = (now if now is not None else time.time()) - hours * 3600
    recent = total = 0.0
    skips = Skips("lessons/run.py: agent-usage.jsonl row")
    lines = usage.read_text().splitlines()
    for ln in lines:
        try:
            r = json.loads(ln)
            if r.get("agent") != AGENT:
                continue
            c = float(r.get("cost_usd") or 0)
            ts = r.get("ts") or 0
        except Exception as exc:
            skips.add(exc)
            continue
        if ts >= cut:
            recent += c
        if str(r.get("outcome", "")).endswith(tags):
            total += c
    skips.report(total=len(lines))
    return recent, total


class HardStop(Exception):
    pass


class Gate:
    """Lets one call through at a time past the budget check. Sleeps at the window cap."""

    def __init__(self, usage, arm, sleep=time.sleep, cap=HARD_CAP):
        self.usage, self.arm, self.sleep, self.cap = usage, arm, sleep, cap
        self.lock = threading.Lock()
        self.stopped = None

    def wait(self):
        with self.lock:
            while True:
                if self.stopped:
                    raise HardStop(self.stopped)
                recent, total = spent(self.usage, self.arm)
                if total >= self.cap:
                    arms = self.arm if isinstance(self.arm, str) else "+".join(self.arm)
                    self.stopped = (f"hard stop: arm {arms} has spent {total:.2f} USD, "
                                    f"the cap for the step is {self.cap:.0f}")
                    raise HardStop(self.stopped)
                if recent < WINDOW_CAP:
                    return
                print(f"holding back: {recent:.2f} USD spent as {AGENT} in the last {WINDOW_H:.0f} h "
                      f"(cap {WINDOW_CAP:.0f}); sleeping {THROTTLE_SLEEP_S}s", flush=True)
                self.sleep(THROTTLE_SLEEP_S)


# ---- one call ----------------------------------------------------------------------------------

def claude_once(prompt, cwd):
    """One single-turn call with no tools. Returns (envelope or None, reason-it-failed or None).

    --tools "" removes every built-in tool, --strict-mcp-config with no --mcp-config removes the
    MCP servers, --disable-slash-commands removes the skills. No --model: the box default, which
    is what loop.py's own spawns run on. cwd is an empty directory, so no CLAUDE.md is loaded.
    """
    cmd = [CLAUDE, "-p", prompt, "--output-format", "json", "--tools", "",
           "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=CALL_MAX_S,
                           stdin=subprocess.DEVNULL, cwd=str(cwd))
    except subprocess.TimeoutExpired:
        return None, f"timed out after {CALL_MAX_S}s"
    try:
        res = json.loads(r.stdout)
        if isinstance(res, list):                  # some CLI versions print the event array
            res = next(e for e in reversed(res) if isinstance(e, dict) and e.get("type") == "result")
        if not isinstance(res, dict):
            raise ValueError("envelope is not an object")
    except Exception as exc:
        return None, (f"exit {r.returncode}, no JSON envelope ({type(exc).__name__}): "
                      f"{(r.stderr or r.stdout or '')[-300:]!r}")
    if r.returncode != 0 or res.get("is_error"):
        return res, f"exit {r.returncode}, is_error={res.get('is_error')}: {str(res.get('result'))[:300]!r}"
    return res, None


def _write(path, obj):
    tmp = path.with_name(path.name + f".{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)      # private data
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)


def do_call(kind, n, prompt, parse, path, gate, arm, extra, call=claude_once, usage=None):
    """Run one predict or judge call with one retry and write its output file. Returns the record."""
    cwd = path.parent / "cwd"
    cwd.mkdir(parents=True, exist_ok=True)
    rec = dict(extra, kind=kind, arm=arm, n=n, status="failed", attempts=[], cost_usd=0.0,
               prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(), prompt_chars=len(prompt))
    for attempt in range(1, TRIES + 1):
        gate.wait()
        res, why = call(prompt, cwd)
        parsed = None
        if res is not None and why is None:
            parsed = parse(res.get("result") if isinstance(res.get("result"), str) else "")
            if parsed is None:
                why = "reply holds no JSON answer"
            elif res.get("num_turns") not in (None, 1):
                why, parsed = f"not a single turn: num_turns={res.get('num_turns')}", None
        ok = why is None
        log_usage(res, f"{kind}[{arm}]" if ok else f"{kind}-failed[{arm}]", usage)
        cost = (res or {}).get("total_cost_usd") or 0
        rec["cost_usd"] += cost
        rec["attempts"].append({"ok": ok, "why": why, "cost_usd": cost,
                                "turns": (res or {}).get("num_turns"), "ms": (res or {}).get("duration_ms"),
                                "usage": (res or {}).get("usage"),
                                "models": sorted(((res or {}).get("modelUsage") or {}).keys()),
                                "reply": (res or {}).get("result")})
        if ok:
            rec.update(parsed, status="ok")
            break
        warn(f"{kind} {n} attempt {attempt}/{TRIES}: {why}")
    if rec["status"] != "ok":
        err(f"{kind} {n}: recorded as failed after {TRIES} attempts ({rec['attempts'][-1]['why']})")
    _write(path, rec)
    return rec


# ---- the three stages --------------------------------------------------------------------------

def load_cases(out):
    """({n: case} for the 80 test claims, split). Dies if the case set is not what step 1 wrote."""
    cf, sf = out / "cases.jsonl", out / "split.json"
    for p in (cf, sf):
        if not p.exists():
            die(f"lessons/run.py: {p} is missing: step 1 (cases.py) has not run here")
    sp = json.loads(sf.read_text())
    want = {("pair", n) for n in sp["test_disputed"]} | {("control", n) for n in sp["test_control"]}
    cases = {}
    for line in cf.read_text().splitlines():
        r = json.loads(line)
        if (r["kind"], r["n"]) in want and (r["kind"] == "control" or r.get("primary")):
            cases[r["n"]] = r
    missing = sorted(n for _, n in want if n not in cases)
    if missing or len(cases) != len(want):
        die(f"lessons/run.py: test claims missing from cases.jsonl: {missing}")
    for n, c in cases.items():
        if not c.get("claim") or not c.get("verifier"):
            die(f"lessons/run.py: test claim {n} has no claim text or no verifier")
    return cases, sp


def _existing(path, retry_failed):
    """The record already on disk for this call, unless it failed and we were told to redo those."""
    if not path.exists():
        return None
    rec = json.loads(path.read_text())
    return None if (retry_failed and rec.get("status") != "ok") else rec


def _pool(jobs):
    """Run the job thunks at most PARALLEL at a time. A HardStop ends the stage and is re-raised."""
    stop = []

    def run(job):
        if stop:
            return
        try:
            job()
        except HardStop as exc:
            stop.append(exc)

    with ThreadPoolExecutor(max_workers=PARALLEL) as ex:
        list(ex.map(run, jobs))
    if stop:
        raise stop[0]


def predict(cases, runs, gate, arm, only=None, retry_failed=False, guide=None, kinds=("pair", "control")):
    lt = lenses()
    jobs = []
    for n in sorted(cases):
        if (only and n not in only) or cases[n]["kind"] not in kinds:
            continue
        path = runs / f"predict-{n}.json"
        if _existing(path, retry_failed) is not None:
            continue
        prompt = predict_prompt(cases[n], lt, guide)
        jobs.append(lambda n=n, prompt=prompt, path=path: do_call(
            "predict", n, prompt, parse_predict, path, gate, arm, {}))
    print(f"predict: {len(jobs)} call(s) to make", flush=True)
    _pool(jobs)


def judge(cases, runs, gate, arm, only=None, retry_failed=False):
    jobs, waiting = [], 0
    for n in sorted(cases):
        c = cases[n]
        if c["kind"] != "pair" or (only and n not in only):
            continue
        pp = runs / f"predict-{n}.json"
        if not pp.exists():
            waiting += 1
            continue
        pred = json.loads(pp.read_text())
        if pred.get("status") != "ok" or not pred.get("defect"):
            continue                                # failed: unscored. Empty: a miss with no call.
        path = runs / f"judge-{n}.json"
        if _existing(path, retry_failed) is not None:
            continue
        prompt = judge_prompt(c["objections"], pred["defect"])
        jobs.append(lambda n=n, prompt=prompt, path=path, d=pred["defect"]: do_call(
            "judge", n, prompt, parse_judge, path, gate, arm, {"defect_judged": d}))
    print(f"judge: {len(jobs)} call(s) to make" + (f"; {waiting} claim(s) have no prediction yet" if waiting else ""),
          flush=True)
    _pool(jobs)


def _load(path):
    return json.loads(path.read_text()) if path.exists() else None


def report(cases, runs, arm):
    """(title, body, counts). Reads only the output files."""
    D = [cases[n] for n in sorted(cases) if cases[n]["kind"] == "pair"]
    C = [cases[n] for n in sorted(cases) if cases[n]["kind"] == "control"]
    rows = {"hit": [], "miss": [], "unscored": [], "alarm": [], "quiet": [], "c_unscored": []}
    pred, calls = {}, {"predict": [0, 0, 0.0], "judge": [0, 0, 0.0]}     # attempts, failed calls, cost
    for c in D + C:
        p = pred[c["n"]] = _load(runs / f"predict-{c['n']}.json")
        if p:
            calls["predict"][0] += len(p["attempts"])
            calls["predict"][1] += p["status"] != "ok"
            calls["predict"][2] += p["cost_usd"]
    stale = []
    for c in D:
        p, n = pred[c["n"]], c["n"]
        j = _load(runs / f"judge-{n}.json")
        if j:
            calls["judge"][0] += len(j["attempts"])
            calls["judge"][1] += j["status"] != "ok"
            calls["judge"][2] += j["cost_usd"]
        if not p or p["status"] != "ok":
            rows["unscored"].append(n)
        elif not p["defect"]:
            rows["miss"].append(n)
        elif not j or j["status"] != "ok":
            rows["unscored"].append(n)
        elif j.get("defect_judged") != p["defect"]:
            stale.append(n)
            rows["unscored"].append(n)
        else:
            rows["hit" if j["hit"] else "miss"].append(n)
    for c in C:
        p, n = pred[c["n"]], c["n"]
        if not p or p["status"] != "ok":
            rows["c_unscored"].append(n)
        else:
            rows["alarm" if p["defect"] else "quiet"].append(n)

    def frac(ns, pool):
        return f"{len([n for n in ns if n in pool])} of {len(pool)}"

    def by(ns, group, key):
        keys = sorted({key(c) for c in group})
        return ", ".join(f"{k} {frac(ns, {c['n'] for c in group if key(c) == k})}" for k in keys)

    ans = lambda c: "answers" if c.get("is_answer") else "not answers"
    obj_lens = lambda c: "both" if len(c["lenses"]) == 2 else c["lenses"][0] + " only"
    plens = lambda c: f"[{(pred[c['n']] or {}).get('lens') or 'no prediction'}]"
    said = [c for c in D if pred[c["n"]] and pred[c["n"]]["status"] == "ok" and pred[c["n"]]["defect"]]
    hits, alarms = len(rows["hit"]), len(rows["alarm"])
    n_calls = calls["predict"][0] + calls["judge"][0]
    cost = calls["predict"][2] + calls["judge"][2]
    mean = lambda k: f"{calls[k][2] / calls[k][0]:.3f}" if calls[k][0] else "n/a"
    models = sorted({m for p in pred.values() if p for a in p["attempts"] for m in a.get("models") or []})
    title = f"Audit-lessons baseline: {arm} hit {hits} of {len(D)}, {alarms} false alarms of {len(C)}"
    body = [
        f"Arm {arm} ({'no guide' if arm == 'A' else 'guide ' + arm + '.md'}), {len(D)} disputed + {len(C)} control test claims. Proposal stop rule: "
        f"A at 30 or more of 40 means a plain self-check is the point, not a learned guide.",
        "",
        f"HITS: {hits} of {len(D)} disputed claims (miss {len(rows['miss'])}, unscored {len(rows['unscored'])}).",
        f"  a defect was named for {len(said)} of {len(D)}; the rest answered none or failed",
        f"  by is_answer: {by(rows['hit'], D, ans)}",
        f"  by the lens the audit objected on: {by(rows['hit'], D, obj_lens)}",
        f"  by the lens the prediction named: {by(rows['hit'], D, plens)}",
        f"FALSE ALARMS: {alarms} of {len(C)} control claims (none named {len(rows['quiet'])}, unscored {len(rows['c_unscored'])}).",
        f"  by is_answer: {by(rows['alarm'], C, ans)}",
        f"  by the lens the prediction named: {by(rows['alarm'], C, plens)}",
        "",
        f"CALLS: {n_calls} made (predict {calls['predict'][0]}, judge {calls['judge'][0]}, retries included); "
        f"failed after the retry: predict {calls['predict'][1]}, judge {calls['judge'][1]}.",
        f"COST: {cost:.2f} USD in all; mean {mean('predict')} per predict call, {mean('judge')} per judge call.",
        f"MODEL(S) in the usage envelopes: {', '.join(models) or 'none reported'}",
        "",
        f"hit: {rows['hit']}",
        f"miss: {rows['miss']}",
        f"false alarm: {rows['alarm']}",
    ]
    if rows["unscored"] or rows["c_unscored"]:
        body.append(f"UNSCORED (failed or not yet run; counted as neither): disputed {rows['unscored']}, "
                    f"control {rows['c_unscored']}")
    if stale:
        body.append(f"STALE judge files (the prediction changed after the judge ran): {stale}")
    body += ["", f"Outputs: claude-loop:{runs}/ (predict-<N>.json, judge-<N>.json; private, not committed). "
                 f"Code: moprox-tooling services/loop/lessons/run.py."]
    counts = {"hits": hits, "alarms": alarms, "unscored": len(rows["unscored"]) + len(rows["c_unscored"]),
              "cost": cost, "calls": n_calls}
    return title, "\n".join(body), counts


def post(title, body):
    """File the result for the planner. Direct, not through the box's proxy."""
    req = urllib.request.Request(BOARD, json.dumps({"title": title, "body": body, "owner": "planner",
                                                    "by": "lessons"}).encode(),
                                 {"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=20) as r:
        out = json.loads(r.read().decode())
    if out.get("error"):
        raise RuntimeError(out["error"])
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("stage", choices=("predict", "judge", "report", "baseline"))
    ap.add_argument("--arm", default="A", choices=("A", "B", "C"),
                    help="A: step 2's baseline. B, C: step 3, with the guide from guides/<arm>.md")
    ap.add_argument("--only", default="", help="comma-separated cycle numbers (predict, judge)")
    ap.add_argument("--retry-failed", action="store_true", help="redo calls recorded as failed")
    ap.add_argument("--out", type=Path, default=OUT)
    a = ap.parse_args()
    only = {int(x) for x in a.only.split(",") if x.strip()} or None
    cases, _ = load_cases(a.out)
    runs = a.out / "runs" / a.arm
    runs.mkdir(parents=True, exist_ok=True)
    guide = None
    if a.arm == "A":
        gate = Gate(USAGE, a.arm)
    else:
        if a.stage == "baseline":
            die("lessons/run.py: baseline is arm A only; step 3 runs through guides.py")
        gp = a.out / "guides" / f"{a.arm}.md"
        if not gp.exists():
            die(f"lessons/run.py: {gp} is missing: build it with guides.py first")
        guide = gp.read_text().rstrip("\n")
        gate = Gate(USAGE, STEP3_ARMS, cap=STEP3_CAP)

    if a.stage == "predict":
        predict(cases, runs, gate, a.arm, only, a.retry_failed, guide)
    elif a.stage == "judge":
        judge(cases, runs, gate, a.arm, only, a.retry_failed)
    if a.stage != "baseline":
        title, body, _ = report(cases, runs, a.arm)
        print(title + "\n\n" + body)
        return 0

    # baseline: the whole of step 2, and its last act is to tell the planner, whatever happened.
    stopped = crashed = None
    try:
        predict(cases, runs, gate, a.arm, None, a.retry_failed)
        judge(cases, runs, gate, a.arm, None, a.retry_failed)
    except HardStop as exc:
        stopped = str(exc)
        err(f"lessons baseline: {stopped}")
    except Exception as exc:
        crashed = f"{type(exc).__name__}: {exc}"
        err("lessons baseline crashed", exc, trace=True)
    title, body, counts = report(cases, runs, a.arm)
    if stopped or crashed:
        title = f"Audit-lessons baseline STOPPED EARLY ({'hard stop at 30 USD' if stopped else 'crashed'}): " \
                f"{a.arm} hit {counts['hits']} of 40, {counts['alarms']} false alarms of 40 so far"
        body = f"NOT COMPLETE: {stopped or crashed}\nRe-running `run.py baseline` resumes: finished " \
               f"calls are skipped.\n\n" + body
    print(title + "\n\n" + body, flush=True)
    try:
        out = post(title, body)
        print(f"filed on the board: {out.get('id') or out}", flush=True)
    except Exception as exc:
        die("lessons baseline: could not file the result on the issue board", exc)
    if stopped or crashed:
        die(f"lessons baseline did not finish: {stopped or crashed}")
    if counts["unscored"]:
        die(f"lessons baseline finished with {counts['unscored']} unscored claim(s): see the report")
    return 0


if __name__ == "__main__":
    sys.exit(main())
