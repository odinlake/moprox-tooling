#!/usr/bin/env python3
"""Audit-lessons experiment, step 3: build guides B and C from the 64 training pairs, test both on
the 40 disputed claims against arm A, and report GO or STOP (issue i-20261214-190158).

    python3 services/loop/lessons/guides.py step3                  # a..i below, then files the result
    python3 services/loop/lessons/guides.py learn  [--only 848]    # single stages, for checks by hand
    python3 services/loop/lessons/guides.py review [--only 848]
    python3 services/loop/lessons/guides.py merge --arm B|C [--only-group 0]
    python3 services/loop/lessons/guides.py report                 # print, do not file

  a. learn    one call per `train` pair (N 571..999): the disputed version, the audit's objection(s)
              and the answering version; the reply is 0 to 2 items {when, check, evidence}.
  b. review   one call per pair that produced items: the same case, the items and two sections of
              the analyst's CLAUDE.md; accept or reject each item with a reason.
  c. merge B  accepted items in groups of 8 ordered by N, each group folded into one list; the group
              outputs again in groups of 8 until one is left: guides/B.md.
  d. merge C  the same merge prompt and cap straight over the 64 answer_fact texts: guides/C.md.
  e. gate     fewer than 20 accepted items: no test, STOP.
  f. predict  arms B and C on the 40 test_disputed, run.py's predict prompt plus the guide block.
  g. judge    run.py's judge prompt, unchanged.
  h. controls arm B on the 40 test_control, only if B hits 21 or more AND more than C.
  i. report   POSTed to the board (owner planner, by lessons), also on a hard stop or a crash.

Every call is run.py's: single turn, no tools, no --model, an empty cwd, one retry, one output file
(an existing one is skipped), a usage row as agent loop-lessons with outcome learn[B], review[B],
merge[B], merge[C], predict[B], judge[C] ... The spend hold is run.py's (8 USD per 5 h of all
loop-lessons rows, at most 2 calls at a time); the hard stop is 90 USD over the [B] and [C] rows.

No test or control case may reach a learn, review or merge prompt: train_cases() dies on any N at
or above split.json's lowest_test_n and on an answering cycle that is a test or control cycle, and
every prompt builder checks its case again. Guides and outputs stay under
~/.local/share/moprox/lessons/ on claude-loop: nowhere the analyst reads, never committed.
"""
import argparse
import datetime
import hashlib
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run                                       # noqa: E402  (the call, the gate, the prompts)
from run import die, err                         # noqa: E402  repo hard rule: no silent errors

GROUP = 8
CAP_CHARS = 4000
MIN_ACCEPTED = 20                                # step e: fewer accepted B items means no test
GO_HITS = 21                                     # A's 13 plus 8
REASONS = ("accepted", "unsupported", "not general", "already said")
ANALYST_MD = run.HOME / "projects/private-data/agents/analyst/CLAUDE.md"
ANALYST_SECTIONS = ("### After the verifier, an audit", "## Epistemics")


# ---- the training cases ------------------------------------------------------------------------

def train_cases(out):
    """({n: case} for the 64 training pairs, split). Dies if any of them could leak a test case."""
    sp = json.loads((out / "split.json").read_text())
    low = int(sp["lowest_test_n"])
    test = set(sp["test_disputed"]) | set(sp["test_control"])
    want = set(sp["train"])
    cases = {}
    for line in (out / "cases.jsonl").read_text().splitlines():
        r = json.loads(line)
        if r["kind"] == "pair" and r.get("primary") and r["n"] in want:
            cases[r["n"]] = r
    if set(cases) != want or len(want) != 64:
        die(f"lessons/guides.py: training pairs missing from cases.jsonl: {sorted(want - set(cases))}")
    bad = [n for n, c in cases.items() if n >= low or n in test or c.get("m") in test]
    if bad or low != 1001:
        die(f"lessons/guides.py: training pairs {bad} reach the test range (lowest_test_n {low})")
    for n, c in cases.items():
        if not c.get("verifier") or not c.get("objections") or not c.get("answer_fact") \
                or not c.get("answer_verifier"):
            die(f"lessons/guides.py: training pair {n} lacks a verifier, objection or answering version")
    return cases, sp


def _assert_train(*ns):
    """Belt and braces at every prompt builder: nothing at or above the first test cycle."""
    for n in ns:
        if not isinstance(n, int) or n >= 1001:
            raise AssertionError(f"case {n!r} is not a training case (must be below 1001)")


def analyst_sections(path=ANALYST_MD):
    """The two hand-written sections of the analyst's CLAUDE.md, each up to the next heading."""
    lines = path.read_text().splitlines()
    out = []
    for head in ANALYST_SECTIONS:
        start = next((i for i, ln in enumerate(lines) if ln.startswith(head)), None)
        if start is None:
            die(f"lessons/guides.py: section {head!r} not found in {path}")
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("#")), len(lines))
        out.append("\n".join(lines[start:end]).strip())
    return "\n\n".join(out)


# ---- prompts -----------------------------------------------------------------------------------

def case_text(c):
    _assert_train(c["n"])
    claim = c.get("claim") or "(the claim text was not archived; the verifier below is what was proposed)"
    obj = "\n\n".join(f"OBJECTION ({lens} lens):\n{t}" for lens, t in sorted(c["objections"].items()))
    return (
        "THE DISPUTED VERSION\n"
        f"CLAIM: {claim}\n\n"
        f"VERIFIER:\n```python\n{c['verifier']}\n```\n\n"
        "THE AUDIT'S OBJECTION(S)\n"
        f"{obj}\n\n"
        "THE ANSWERING VERSION (the later finding that settled the objection)\n"
        f"FACT:\n{c['answer_fact']}\n\n"
        f"VERIFIER:\n```python\n{c['answer_verifier']}\n```"
    )


def learn_prompt(c):
    return (
        "An analyst publishes findings about the computer estate it runs on. Each finding is a claim "
        "and a verifier, a Python script whose passing is the evidence. Before a finding is published "
        "two auditors examine it; below is one finding an audit disputed, the objection, and the later "
        "version that answered it.\n\n"
        f"{case_text(c)}\n\n"
        "Compare the two versions. What should the analyst have checked before proposing the "
        "disputed version, that the objection found and the answering version settled? Write 0 to 2 "
        "lessons. Each has:\n"
        '- "when": the situation in a claim or verifier where it applies, described so that it would '
        "recognise a different case (no file, slug, unit or cycle of this one);\n"
        '- "check": what to check before proposing, and what that evidence can and cannot establish;\n'
        '- "evidence": the passage in this case (a short quote) that supports it.\n'
        "Write zero lessons when the lesson is tied to this one file or system and would not apply to "
        "another claim.\n\n"
        "Answer with one JSON object and nothing else:\n"
        '{"items": [{"when": "...", "check": "...", "evidence": "..."}]}'
    )


def render_items(items, evidence=True):
    out = []
    for i, it in enumerate(items, 1):
        s = f"{i}. When {it['when']}\n   Check: {it['check']}"
        if evidence and it.get("evidence"):
            s += f"\n   Evidence: {it['evidence']}"
        out.append(s)
    return "\n".join(out)


def review_prompt(c, items, sections):
    return (
        "An analyst publishes findings about the computer estate it runs on: a claim and a verifier "
        "script. Below is one finding an audit disputed, the objection, and the later version that "
        "answered it. A learner read this case and proposed lessons for the analyst. Review each.\n\n"
        f"{case_text(c)}\n\n"
        "WHAT THE ANALYST'S INSTRUCTIONS ALREADY SAY (two sections of its prompt):\n"
        f"{sections}\n\n"
        f"PROPOSED LESSONS:\n{render_items(items)}\n\n"
        "Accept or reject each lesson. Reject it with the reason:\n"
        '- "unsupported" when the case does not support it. Judge against the whole case above, not '
        "only the passage the learner quoted, and reject a lesson whose quoted passage is not in the "
        "case or does not show what the lesson says;\n"
        '- "not general" when it could not apply to a different claim;\n'
        '- "already said" when the instructions above already say it.\n'
        'Otherwise accept it with the reason "accepted".\n\n'
        "Answer with one JSON object and nothing else, one verdict per lesson in order:\n"
        '{"verdicts": [{"item": 1, "accept": true, "reason": "accepted|unsupported|not general|already said", '
        '"why": "<one line>"}]}'
    )


def merge_prompt(entries, final):
    """One prompt for both guides. `entries` is a list of (label, text); B and C differ only there."""
    body = "\n\n".join(f"[{label}]\n{text}" for label, text in entries)
    cap = (f"\n\nThis is the final list: it goes to the analyst as it stands. Rendered as numbered "
           f"\"When ... / Check: ...\" lines, all of it must fit in {CAP_CHARS - 200} characters. "
           "Merge harder rather than drop a lesson the entries support." if final else "")
    return (
        "An analyst publishes findings about the computer estate it runs on: a claim and a verifier "
        "script, which two auditors examine before publication. Below are entries drawn from earlier "
        "audits of its findings. Each is a lesson (when it applies, what to check) or a finding that "
        "answered an audit's objection.\n\n"
        f"{body}\n\n"
        "Fold them into one list of lessons for the analyst to read before it proposes a finding:\n"
        "- merge entries that say the same thing into one lesson;\n"
        "- where entries conflict, settle it against the evidence they give, and drop what that "
        "evidence does not support;\n"
        "- keep each lesson general: describe the situation so that it recognises a new case, not "
        "one file, unit or cycle;\n"
        '- each lesson has "when" (the situation in a claim or verifier where it applies) and "check" '
        "(what to check before proposing, and what that evidence can and cannot establish)."
        f"{cap}\n\n"
        "Answer with one JSON object and nothing else:\n"
        '{"items": [{"when": "...", "check": "..."}]}'
    )


# ---- reading replies ---------------------------------------------------------------------------

def _items(o, keys, most=None):
    if o is None or not isinstance(o.get("items"), list):
        return None
    its = o["items"]
    if most is not None and len(its) > most:
        return None
    clean = []
    for it in its:
        if not isinstance(it, dict) or not all(isinstance(it.get(k), str) and it[k].strip() for k in keys):
            return None
        clean.append({k: it[k].strip() for k in keys})
    return clean


def parse_learn(text):
    its = _items(run.find_json(text, ("items",)), ("when", "check", "evidence"), most=2)
    return None if its is None else {"items": its}


def parse_merge(text):
    its = _items(run.find_json(text, ("items",)), ("when", "check"))
    return None if not its else {"items": its}          # an empty merged list is a failure


def make_parse_review(k):
    def parse(text):
        o = run.find_json(text, ("verdicts",))
        if o is None or not isinstance(o["verdicts"], list) or len(o["verdicts"]) != k:
            return None
        out = []
        for i, v in enumerate(o["verdicts"], 1):
            if not isinstance(v, dict) or v.get("item") != i or not isinstance(v.get("accept"), bool) \
                    or v.get("reason") not in REASONS or v["accept"] != (v["reason"] == "accepted"):
                return None
            out.append({"item": i, "accept": v["accept"], "reason": v["reason"], "why": str(v.get("why", ""))})
        return {"verdicts": out}
    return parse


# ---- stages a to d -----------------------------------------------------------------------------

def _rec(path):
    return json.loads(path.read_text()) if path.exists() else None


def learn(train, work, gate, only=None, retry_failed=False):
    jobs = []
    for n in sorted(train):
        path = work / f"learn-{n}.json"
        if (only and n not in only) or run._existing(path, retry_failed) is not None:
            continue
        p = learn_prompt(train[n])
        jobs.append(lambda n=n, p=p, path=path: run.do_call("learn", n, p, parse_learn, path, gate, "B", {}))
    print(f"learn: {len(jobs)} call(s) to make", flush=True)
    run._pool(jobs)


def review(train, work, gate, sections, only=None, retry_failed=False):
    jobs = []
    for n in sorted(train):
        lr = _rec(work / f"learn-{n}.json")
        path = work / f"review-{n}.json"
        if (only and n not in only) or not lr or lr["status"] != "ok" or not lr["items"] \
                or run._existing(path, retry_failed) is not None:
            continue
        p = review_prompt(train[n], lr["items"], sections)
        jobs.append(lambda n=n, p=p, path=path, k=len(lr["items"]): run.do_call(
            "review", n, p, make_parse_review(k), path, gate, "B", {"items_reviewed": k}))
    print(f"review: {len(jobs)} call(s) to make", flush=True)
    run._pool(jobs)


def tally(train, work):
    """Items written, accepted, the reasons, and the accepted items as (n, item), ordered by N."""
    t = {"pairs": len(train), "learn_ok": 0, "learn_failed": [], "learn_missing": [], "written": 0,
         "zero_item_pairs": 0, "review_failed": [], "review_missing": [], "reasons": {}, "accepted": []}
    for n in sorted(train):
        lr = _rec(work / f"learn-{n}.json")
        if not lr:
            t["learn_missing"].append(n)
            continue
        if lr["status"] != "ok":
            t["learn_failed"].append(n)
            continue
        t["learn_ok"] += 1
        t["written"] += len(lr["items"])
        if not lr["items"]:
            t["zero_item_pairs"] += 1
            continue
        rv = _rec(work / f"review-{n}.json")
        if not rv:
            t["review_missing"].append(n)
            continue
        if rv["status"] != "ok":
            t["review_failed"].append(n)
            continue
        for it, v in zip(lr["items"], rv["verdicts"]):
            t["reasons"][v["reason"]] = t["reasons"].get(v["reason"], 0) + 1
            if v["accept"]:
                t["accepted"].append((n, it))
    return t


class StageFailed(Exception):
    pass


def merge(arm, entries, work, gate, only_group=None, retry_failed=False):
    """Fold `entries` [(label, text)] in groups of GROUP until one list is left. Returns its items.

    Round files are merge-<arm>-r<round>-g<i>.json, so a rerun reuses every finished group. The
    final list must render within CAP_CHARS: one retry asking for it shorter, then StageFailed.
    """
    rnd = 1
    while True:
        groups = [entries[i:i + GROUP] for i in range(0, len(entries), GROUP)]
        final = len(groups) == 1
        jobs, paths = [], []
        for gi, g in enumerate(groups):
            path = work / f"merge-{arm}-r{rnd}-g{gi}.json"
            paths.append(path)
            if only_group is not None and (rnd != 1 or gi != only_group):
                continue
            if run._existing(path, retry_failed) is not None:
                continue
            p = merge_prompt(g, final)
            jobs.append(lambda p=p, path=path, gi=gi, g=g: run.do_call(
                "merge", f"{arm}-r{rnd}-g{gi}", p, parse_merge, path, gate, arm,
                {"round": rnd, "group": gi, "entries": [lb for lb, _ in g]}))
        print(f"merge {arm} round {rnd}: {len(groups)} group(s), {len(jobs)} call(s) to make", flush=True)
        run._pool(jobs)
        if only_group is not None:
            return None
        recs = [_rec(p) for p in paths]
        bad = [p.name for p, r in zip(paths, recs) if not r or r["status"] != "ok"]
        if bad:
            raise StageFailed(f"merge {arm}: {', '.join(bad)} failed (rerun with --retry-failed)")
        if final:
            items = recs[0]["items"]
            if len(guide_text(arm, items, "x" * 120)) <= CAP_CHARS:
                return items
            return _shorter(arm, groups[0], items, work, gate, retry_failed)
        # each group's output is one entry of the next round: 8 lists fold into one, as in the plan
        entries = [(f"merged list {rnd}.{gi}", render_items(r["items"], evidence=False))
                   for gi, r in enumerate(recs)]
        rnd += 1


def _shorter(arm, group, items, work, gate, retry_failed):
    long = len(render_items(items, evidence=False))
    path = work / f"merge-{arm}-shorter.json"
    if run._existing(path, retry_failed) is None:
        p = (merge_prompt(group, True) + f"\n\nA first answer to this came to {long} characters of "
             f"lessons, over the cap. Write the list again, shorter: merge more, say each thing once, "
             f"in fewer words.")
        run.do_call("merge", f"{arm}-shorter", p, parse_merge, path, gate, arm, {"first_chars": long})
    r = _rec(path)
    if r["status"] == "ok" and len(guide_text(arm, r["items"], "x" * 120)) <= CAP_CHARS:
        return r["items"]
    got = len(render_items(r["items"], evidence=False)) if r["status"] == "ok" else "failed"
    raise StageFailed(f"merge {arm}: the final list is over {CAP_CHARS} characters ({long}, then {got}); "
                      "the stage fails rather than cut text")


def guide_text(arm, items, header):
    return f"{header}\n{render_items(items, evidence=False)}\n"


def header(arm, t=None):
    day = datetime.date.today().isoformat()
    what = (f"items written {t['written']} / accepted {len(t['accepted'])}" if arm == "B"
            else "64 answer_fact texts merged, no comparison, no review")
    return f"# Audit lessons, guide {arm}: built {day}, cutoff cycle 999, {what}"


def b_entries(t):
    for n, _ in t["accepted"]:
        _assert_train(n)
    return [(f"lesson from cycle {n}", f"When {it['when']}\nCheck: {it['check']}\nEvidence: {it['evidence']}")
            for n, it in t["accepted"]]


def c_entries(train):
    return [(f"finding that answered the audit of cycle {n}", train[n]["answer_fact"])
            for n in sorted(train) if _assert_train(n) is None]


def build_guide(arm, entries, work, guides, gate, retry_failed, t=None):
    gp = guides / f"{arm}.md"
    if gp.exists():
        print(f"guide {arm}: {gp} exists, used as it stands", flush=True)
        return gp.read_text()
    items = merge(arm, entries, work, gate, retry_failed=retry_failed)
    text = guide_text(arm, items, header(arm, t))
    if len(text) > CAP_CHARS:                 # the header is longer than the 120 allowed for it
        raise StageFailed(f"guide {arm} is {len(text)} characters with its header, over {CAP_CHARS}")
    tmp = gp.with_name(gp.name + ".tmp")
    tmp.write_text(text)
    tmp.chmod(0o600)
    tmp.replace(gp)
    print(f"guide {arm}: {len(text)} characters, {len(items)} lesson(s) -> {gp}", flush=True)
    return text


# ---- scoring and the report --------------------------------------------------------------------

def outcomes(D, runs):
    """{n: "hit"|"miss"|"unscored"} for one arm's disputed claims, scored as run.report() does."""
    res = {}
    for c in D:
        n = c["n"]
        p, j = _rec(runs / f"predict-{n}.json"), _rec(runs / f"judge-{n}.json")
        if not p or p["status"] != "ok":
            res[n] = "unscored"
        elif not p["defect"]:
            res[n] = "miss"
        elif not j or j["status"] != "ok" or j.get("defect_judged") != p["defect"]:
            res[n] = "unscored"
        else:
            res[n] = "hit" if j["hit"] else "miss"
    return res


def mcnemar(b, c):
    """Exact two-sided McNemar p on b and c discordant pairs."""
    k = b + c
    if k == 0:
        return 1.0
    tail = sum(math.comb(k, i) for i in range(min(b, c) + 1)) / 2 ** k
    return min(1.0, 2 * tail)


def paired(x, y, nx, ny):
    both = [n for n in x if x[n] == "hit" and y.get(n) == "hit"]
    ox = [n for n in x if x[n] == "hit" and y.get(n) != "hit"]
    oy = [n for n in x if x[n] != "hit" and y.get(n) == "hit"]
    nei = [n for n in x if x[n] != "hit" and y.get(n) != "hit"]
    return (f"{nx} against {ny}: both {len(both)}, only {nx} {len(ox)}, only {ny} {len(oy)}, "
            f"neither {len(nei)}; exact two-sided McNemar p = {mcnemar(len(ox), len(oy)):.4f}\n"
            f"  only {nx}: {sorted(ox)}\n  only {ny}: {sorted(oy)}")


def spend_lines(work, runs_root):
    """Calls, failures and cost per outcome tag, from every step-3 output file."""
    agg = {}
    files = list(work.glob("*.json")) + list((runs_root / "B").glob("*.json")) + list((runs_root / "C").glob("*.json"))
    for f in files:
        r = json.loads(f.read_text())
        tag = f"{r['kind']}[{r['arm']}]"
        a = agg.setdefault(tag, [0, 0, 0, 0.0])         # files, attempts, failed, cost
        a[0] += 1
        a[1] += len(r["attempts"])
        a[2] += r["status"] != "ok"
        a[3] += r["cost_usd"]
    order = ["learn[B]", "review[B]", "merge[B]", "merge[C]", "predict[B]", "judge[B]", "predict[C]", "judge[C]"]
    lines, tot = [], [0, 0, 0.0]
    for tag in order + sorted(set(agg) - set(order)):
        if tag in agg:
            f, a, fl, c = agg[tag]
            lines.append(f"  {tag}: {a} call(s) for {f} output(s), {fl} failed after the retry, {c:.2f} USD "
                         f"(mean {c / a:.3f} per call)")
            tot[0] += a
            tot[1] += fl
            tot[2] += c
    return [f"CALLS: {tot[0]} made, {tot[1]} output(s) failed after the retry. COST: {tot[2]:.2f} USD "
            f"(hard stop {run.STEP3_CAP:.0f} over [B] and [C] rows)."] + lines


def report(out, train, t, note=None):
    """(title, body, verdict). Reads only files."""
    cases, _ = run.load_cases(out)
    D = [cases[n] for n in sorted(cases) if cases[n]["kind"] == "pair"]
    Dd = {c["n"]: c for c in D}
    R = out / "runs"
    arm_res = {a: outcomes(D, R / a) for a in ("A", "B", "C")}
    hits = {a: sum(v == "hit" for v in r.values()) for a, r in arm_res.items()}
    ran = {a: any(v != "unscored" for v in arm_res[a].values()) for a in ("B", "C")}
    gated = len(t["accepted"]) < MIN_ACCEPTED
    ctrl = [n for n in sorted(cases) if cases[n]["kind"] == "control"]
    cpred = {n: _rec(R / "B" / f"predict-{n}.json") for n in ctrl}
    c_done = [n for n in ctrl if cpred[n] and cpred[n]["status"] == "ok"]
    c_alarm = [n for n in c_done if cpred[n]["defect"]]
    complete = not note and all(v != "unscored" for a in ("B", "C") for v in arm_res[a].values())
    go = complete and not gated and hits["B"] >= GO_HITS and hits["B"] > hits["C"]
    verdict = "GO" if go else "STOP"
    title = (f"Audit-lessons step 3: A {hits['A']}, B {hits['B'] if ran['B'] else '-'}, "
             f"C {hits['C'] if ran['C'] else '-'} of 40: {verdict}")
    body = []
    if note:
        body += [f"NOT COMPLETE: {note}", "Re-running `guides.py step3` resumes: finished calls are skipped "
                 "(failed ones only with --retry-failed).", ""]
    why = []
    if gated:
        why.append(f"only {len(t['accepted'])} B items survived the review (the gate is {MIN_ACCEPTED}): no test ran")
    else:
        why.append(f"B hit {hits['B']} (GO needs {GO_HITS} or more, A {hits['A']} plus 8): "
                   f"{'met' if hits['B'] >= GO_HITS else 'not met'}")
        why.append(f"B {'above' if hits['B'] > hits['C'] else 'not above'} C ({hits['C']})")
    body += [f"VERDICT: {verdict}. " + "; ".join(why) + ".",
             f"The false-alarm clause (B no more than A's plus 4) is vacuous: A named a defect on 40 of 40 controls. "
             + (f"B on the controls: {len(c_alarm)} false alarms of {len(c_done)} run." if c_done
                else "B's controls were not run (they run only if B hits 21 or more and beats C)."), ""]
    for a in ("A", "B", "C"):
        if a != "A" and not ran[a]:
            body.append(f"ARM {a}: not run.")
            continue
        _, b, _ = run.report(Dd, R / a, a)
        lines = b.splitlines()
        i = next(k for k, ln in enumerate(lines) if ln.startswith("HITS:"))
        body += [f"ARM {a}:"] + lines[i:i + 5]
        hl = next(ln for ln in lines if ln.startswith("hit: "))
        body.append("  " + hl)
        uns = [n for n, v in arm_res[a].items() if v == "unscored"]
        if uns:
            body.append(f"  unscored (failed or not run): {uns}")
    if ran["B"]:
        body += ["", "PAIRED (by claim, of 40):", paired(arm_res["B"], arm_res["A"], "B", "A")]
        if ran["C"]:
            body.append(paired(arm_res["B"], arm_res["C"], "B", "C"))
    body += ["", f"ITEMS (guide B): {t['learn_ok']} of {t['pairs']} learn calls answered; {t['written']} items "
                 f"written ({t['zero_item_pairs']} pairs wrote none); accepted {len(t['accepted'])}, rejected "
                 f"{sum(v for k, v in t['reasons'].items() if k != 'accepted')}.",
             "  reasons: " + ", ".join(f"{k} {t['reasons'].get(k, 0)}" for k in REASONS)]
    for k, lab in (("learn_failed", "learn failed"), ("review_failed", "review failed (items not counted)"),
                   ("learn_missing", "learn not run"), ("review_missing", "review not run")):
        if t[k]:
            body.append(f"  {lab}: {t[k]}")
    body.append("")
    for a in ("B", "C"):
        gp = out / "guides" / f"{a}.md"
        g = gp.read_text() if gp.exists() else None
        # Length and hash only: the board is read by the analyst, and the guides are kept from it.
        body += [f"GUIDE {a} ({len(g)} characters, sha256 {hashlib.sha256(g.encode()).hexdigest()}, "
                 f"text withheld: read {gp} on claude-loop)" if g else f"GUIDE {a}: (not built)", ""]
    body += spend_lines(out / "guides" / "work", R)
    models = sorted({m for f in list((out / "guides" / "work").glob("*.json")) + list((R / "B").glob("*.json"))
                     + list((R / "C").glob("*.json")) for a in json.loads(f.read_text())["attempts"]
                     for m in a.get("models") or []})
    body += [f"MODEL(S) in the usage envelopes: {', '.join(models) or 'none reported'}", "",
             f"Outputs: claude-loop:{out}/guides/ (B.md, C.md, work/) and runs/B, runs/C (private, not "
             f"committed). Code: moprox-tooling services/loop/lessons/guides.py, run.py."]
    return title, "\n".join(body), verdict


# ---- the chain ---------------------------------------------------------------------------------

def step3(out, gate, retry_failed):
    """a to h. Returns (title, body) for the board; raises only on a bug, never on a stop."""
    train, _ = train_cases(out)
    cases, _ = run.load_cases(out)
    work = out / "guides" / "work"
    learn(train, work, gate, retry_failed=retry_failed)
    review(train, work, gate, analyst_sections(), retry_failed=retry_failed)
    t = tally(train, work)
    if t["learn_failed"] or t["review_failed"]:
        err(f"lessons step 3: learn failed for {t['learn_failed']}, review failed for {t['review_failed']}; "
            "carrying on without them")
    if len(t["accepted"]) < MIN_ACCEPTED:
        print(f"gate: {len(t['accepted'])} accepted items, under {MIN_ACCEPTED}: no test", flush=True)
        return t
    build_guide("B", b_entries(t), work, out / "guides", gate, retry_failed, t)
    build_guide("C", c_entries(train), work, out / "guides", gate, retry_failed)
    for arm in ("B", "C"):
        runs = out / "runs" / arm
        runs.mkdir(parents=True, exist_ok=True)
        g = (out / "guides" / f"{arm}.md").read_text().rstrip("\n")
        run.predict(cases, runs, gate, arm, retry_failed=retry_failed, guide=g, kinds=("pair",))
        run.judge(cases, runs, gate, arm, retry_failed=retry_failed)
    D = [cases[n] for n in sorted(cases) if cases[n]["kind"] == "pair"]
    hb = sum(v == "hit" for v in outcomes(D, out / "runs" / "B").values())
    hc = sum(v == "hit" for v in outcomes(D, out / "runs" / "C").values())
    if hb >= GO_HITS and hb > hc:
        g = (out / "guides" / "B.md").read_text().rstrip("\n")
        run.predict(cases, out / "runs" / "B", gate, "B", retry_failed=retry_failed, guide=g, kinds=("control",))
    else:
        print(f"controls: not run (B {hb}, C {hc})", flush=True)
    return t


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("stage", choices=("step3", "learn", "review", "merge", "report"))
    ap.add_argument("--arm", choices=("B", "C"), help="merge: which guide")
    ap.add_argument("--only", default="", help="learn, review: comma-separated training cycle numbers")
    ap.add_argument("--only-group", type=int, help="merge: run only this group of round 1")
    ap.add_argument("--retry-failed", action="store_true", help="redo calls recorded as failed")
    ap.add_argument("--out", type=Path, default=run.OUT)
    a = ap.parse_args()
    only = {int(x) for x in a.only.split(",") if x.strip()} or None
    out = a.out
    work = out / "guides" / "work"
    work.mkdir(parents=True, exist_ok=True)
    (out / "guides").chmod(0o700)
    gate = run.Gate(run.USAGE, run.STEP3_ARMS, cap=run.STEP3_CAP)
    train, _ = train_cases(out)

    if a.stage == "learn":
        learn(train, work, gate, only, a.retry_failed)
    elif a.stage == "review":
        review(train, work, gate, analyst_sections(), only, a.retry_failed)
    elif a.stage == "merge":
        if not a.arm:
            die("guides.py merge needs --arm B or C")
        t = tally(train, work)
        entries = b_entries(t) if a.arm == "B" else c_entries(train)
        if a.only_group is not None:
            merge(a.arm, entries, work, gate, a.only_group, a.retry_failed)
        else:
            build_guide(a.arm, entries, work, out / "guides", gate, a.retry_failed, t)
    if a.stage != "step3":
        title, body, _ = report(out, train, tally(train, work), note="printed by hand, not the chain")
        print(title + "\n\n" + body)
        return 0

    note = None
    try:
        t = step3(out, gate, a.retry_failed)
    except run.HardStop as exc:
        note = str(exc)
        err(f"lessons step 3: {note}")
    except StageFailed as exc:
        note = str(exc)
        err(f"lessons step 3: {note}")
    except Exception as exc:
        note = f"crashed: {type(exc).__name__}: {exc}"
        err("lessons step 3 crashed", exc, trace=True)
    t = tally(train, work)
    try:
        title, body, verdict = report(out, train, t, note)
    except Exception as exc:
        err("lessons step 3: the report itself failed", exc, trace=True)
        title, body = "Audit-lessons step 3: STOP (the report crashed)", f"{note or ''}\nreport: {exc!r}"
    print(title + "\n\n" + body, flush=True)
    try:
        res = run.post(title, body)
        print(f"filed on the board: {res.get('id') or res}", flush=True)
    except Exception as exc:
        die("lessons step 3: could not file the result on the issue board", exc)
    if note:
        die(f"lessons step 3 did not finish: {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
