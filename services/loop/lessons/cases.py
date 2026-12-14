#!/usr/bin/env python3
"""Audit-lessons experiment, step 1: the dispute/answer case set. Reads archives, calls no model.

    python3 services/loop/lessons/cases.py            # on claude-loop, as mikael
    python3 services/loop/lessons/cases.py --force    # replace an existing case set

The question (private-data/research/proposals/2026-W51.md, issue i-20261214-112123): would a
checklist learned from the analyst's conceded audit objections let it foresee an objection before
it submits? This file only builds the cases that question is asked on:

  a PAIR is a disputed cycle N (its claim, the verifier that passed, the audit objections) and the
  published fact that later conceded or upheld the objection (plus the answering cycle M's
  verifier, where M can be found);
  a CONTROL is a claim the audit accepted with no objection.

Inputs are only read: the analyst's state dir (verifiers/, objections/, ledger.json and its
2026-11-16 snapshot, digest.jsonl) and moprox-memory (journals/analyst.jsonl and the fact files).
Output is cases.jsonl and split.json in ~/.local/share/moprox/lessons, OUTSIDE the state dir, and
is never committed: it is private data.

This directory sits under services/loop/ on purpose: that is the tree the loop's change gate
refuses to patch, so the analyst cannot edit its own experiment.

An existing case set is NOT overwritten without --force. The ledger keeps only its last 30
resolved and 50 disputed rows, so a rebuild next week loses claim texts this build still had, and
the later steps must score against the split the earlier ones used. Without --force a second run
rebuilds in memory and says whether the result is the same.
"""
import argparse
import hashlib
import json
import os
import re
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
from errlog import Skips, die        # repo hard rule: no silent errors

HOME = Path.home()
STATE = HOME / ".local/share/moprox/loop/analyst"
MEMORY = HOME / "projects/moprox-memory"
OUT = HOME / ".local/share/moprox/lessons"

SEED = 20261214
N_TEST, N_CONTROL, N_TRAIN = 40, 40, 64

# The wording an answering fact (and an answering claim) opens with, as the analyst writes it:
#   "The cycle-N [claim] objection is CONCEDED", "Both cycle-N objections are CONCEDED",
#   "Both prongs of the cycle-N [claim] objection are CONCEDED".
ANSWER_RE = re.compile(r"cycle[- ](\d+)[^.]{0,40}?objections? (?:is|are) (CONCEDED|UPHELD|REFUTED)")
OPENING = 240          # "opens with": the verdict must sit in the first 240 characters
DEAD_LENS = "LENS DID NOT COMPLETE"
LENSES = ("check", "claim")
_OBJ_FILE = re.compile(r"^c(\d+)-(check|claim)(?:-\d+)?\.txt$")
_DIGEST_HEAD = "DISPUTED — the verifier passed but the audit objected\n"
_DIGEST_OBJ = re.compile(r"\n\n\[(?:check|claim)\] ")


def answers(text):
    """(N, verdict) if `text` opens by ruling on cycle N's audit objection, else None."""
    m = ANSWER_RE.search((text or "")[:OPENING])
    return (int(m.group(1)), m.group(2)) if m else None


def description(md):
    """The `description:` line of a fact file, unquoted. '' if it has none."""
    for line in md.splitlines()[:12]:
        if line.startswith("description:"):
            d = line[len("description:"):].strip()
            if len(d) >= 2 and d[0] == d[-1] and d[0] in "\"'":
                d = d[1:-1]
            return d
    return ""


def digest_claim(text):
    """(claim, clipped) from a digest row kind="disputed". (None, False) for any other row.

    The row is "DISPUTED — ...\\n<claim>\\n\\n<objections>", cut at 4000 characters by notify.log.
    If no objection follows the claim, the cut fell inside the claim: it is clipped.
    """
    if not text.startswith(_DIGEST_HEAD):
        return None, False
    body = text[len(_DIGEST_HEAD):]
    m = _DIGEST_OBJ.search(body)
    return (body[:m.start()], False) if m else (body, True)


def _order(seed, n):
    """A fixed pseudo-random rank for cycle n. A hash, so it does not depend on the Python version."""
    return hashlib.sha256(f"{seed}:{n}".encode()).hexdigest()


def split(pairs, controls, seed=SEED, n_test=N_TEST, n_control=N_CONTROL, n_train=N_TRAIN):
    """The split, by cycle number. Pure: the same input gives the same output.

    pairs:    {n: {"has_claim", "lenses", "is_answer", "answers_n"}}   conceded/upheld disputes
    controls: {n: {"is_answer", "answers_n"}}                          accepted, no objection
    Returns a dict; `short` lists what could not be filled (empty when all is well).
    """
    short = []
    test = sorted((n for n, p in pairs.items() if p["has_claim"]), reverse=True)[:n_test]
    if len(test) < n_test:
        short.append(f"test_disputed: {len(test)} of {n_test}")
    low = min(test) if test else 0

    # A test claim that is itself the answer to an older dispute must not meet that dispute in
    # training: the guide would have been taught from the very fact the test claim states.
    taught_by_test = {pairs[n]["answers_n"] for n in test if pairs[n].get("answers_n")}
    older = sorted((n for n in pairs if n < low and n not in taught_by_test), reverse=True)
    with_check = [n for n in older if "check" in pairs[n]["lenses"]]
    claim_only = [n for n in older if "check" not in pairs[n]["lenses"]]
    half = n_train // 2
    tr_check, tr_claim = with_check[:half], claim_only[:n_train - half]
    if len(tr_check) < half:                       # one kind ran short: fill from the other
        tr_claim = claim_only[:n_train - len(tr_check)]
    elif len(tr_claim) < n_train - half:
        tr_check = with_check[:n_train - len(tr_claim)]
    train = sorted(tr_check + tr_claim)
    if len(train) < n_train:
        short.append(f"train: {len(train)} of {n_train}")

    # Controls: same cycle range as the test disputes, the same number of answer-claims among them,
    # and none that answers a training dispute (same leak as above, from the other side).
    k = sum(1 for n in test if pairs[n]["is_answer"])
    k = min(k, n_control)
    tset = set(train)
    cand = sorted((n for n, c in controls.items()
                   if n >= low and n not in pairs and c.get("answers_n") not in tset),
                  key=lambda n: _order(seed, n))
    ans = [n for n in cand if controls[n]["is_answer"]]
    non = [n for n in cand if not controls[n]["is_answer"]]
    picked = ans[:k] + non[:n_control - k]
    if len(ans) < k or len(non) < n_control - k:
        short.append(f"test_control: answers {min(len(ans), k)} of {k}, "
                     f"others {min(len(non), n_control - k)} of {n_control - k}")
    return {"seed": seed, "lowest_test_n": low,
            "test_disputed": sorted(test), "test_control": sorted(picked), "train": train,
            "train_with_check": sorted(tr_check), "train_claim_only": sorted(tr_claim),
            "test_answers": k, "control_candidates": len(cand),
            "excluded_from_train_answered_by_test": sorted(n for n in taught_by_test if n in pairs and n < low),
            "short": short}


# ---- reading the archives --------------------------------------------------------------------

def _rows(led, key):
    return [r for r in led.get(key, []) if isinstance(r, dict) and "cycle" in r]


def _read(path):
    return path.read_text(errors="replace")


def load_objections(state):
    """{n: {lens: text}} from objections/c<N>-<lens>.txt, dead lenses dropped. And the raw N set."""
    out, seen = {}, set()
    d = state / "objections"
    for f in sorted(d.iterdir()):
        m = _OBJ_FILE.match(f.name)
        if not m:
            continue                        # -reply and -timeout-transcript variants: not objections
        n, lens = int(m.group(1)), m.group(2)
        seen.add(n)
        text = _read(f).strip()
        if not text or text.startswith(DEAD_LENS) or text.startswith(f"[{lens}] {DEAD_LENS}"):
            continue
        prev = out.setdefault(n, {}).get(lens)
        out[n][lens] = text if prev is None else prev + "\n\n" + text
    return out, seen


def load_digest(state):
    """{n: (claim, clipped)} from digest.jsonl: a disputed row belongs to the next "cycle N" row."""
    out, pending = {}, []
    bad = Skips("cases.py: digest.jsonl row")
    amb = Skips("cases.py: digest cycle with more than one disputed claim (claim not taken)")
    lines = _read(state / "digest.jsonl").splitlines()
    for line in lines:
        try:
            r = json.loads(line)
            kind, text = r["kind"], r["text"]
        except Exception as exc:
            bad.add(exc)
            continue
        if kind == "disputed":
            pending.append(text)
        elif kind == "cycle":
            m = re.match(r"cycle (\d+)\b", text)
            found = [c for c in (digest_claim(t) for t in pending) if c[0] is not None]
            pending = []
            if not m or not found:
                continue
            if len(found) > 1:
                amb.add(ValueError(f"cycle {m.group(1)}: {len(found)} disputed rows"))
                continue
            out[int(m.group(1))] = found[0]
    bad.report(total=len(lines))
    amb.report()
    return out


def build(state, memory):
    """Returns (records, split, report_lines)."""
    for p in (state / "verifiers", state / "objections", state / "ledger.json",
              memory / "journals/analyst.jsonl"):
        if not p.exists():
            die(f"cases.py: input missing: {p}")
    led = json.loads(_read(state / "ledger.json"))
    bak_path = state / "ledger.json.bak-20261116"
    bak = json.loads(_read(bak_path)) if bak_path.exists() else {}
    objections, obj_cycles = load_objections(state)
    digest = load_digest(state) if (state / "digest.jsonl").exists() else {}

    def verifier(n):
        p = state / "verifiers" / f"c{n}.py"
        return _read(p) if p.exists() else None

    # Claim text of disputed cycles: the live ledger first, then the snapshot, then the digest.
    claims = {}
    for src, l in (("ledger", led), ("bak", bak)):
        for key in ("resolved", "disputed"):
            for r in _rows(l, key):
                if r.get("claim"):
                    claims.setdefault(int(r["cycle"]), (r["claim"], src, False))
    both = [(n, claims[n][0], digest[n]) for n in digest if n in claims]
    dig_same = sum(1 for _, c, (d, _) in both if c == d)
    dig_prefix = sum(1 for _, c, (d, _) in both if c != d and c.startswith(d.rstrip("…")))
    dig_flag_ok = sum(1 for _, c, (d, clipped) in both if (c != d) == clipped)
    for n, (c, clipped) in digest.items():
        claims.setdefault(n, (c, "digest", clipped))

    # The answering cycle M: an accepted row whose claim opens by ruling on N, or `answered_by`.
    accepted = {}                                   # live ledger wins over the snapshot
    for l in (bak, led):
        for r in _rows(l, "accepted"):
            accepted.setdefault(int(r["cycle"]), []).append(r)
    answer_rows = {}                                # n -> [(m, claim)]
    for m_, rows in accepted.items():
        for r in rows:
            a = answers(r.get("claim"))
            if a:
                answer_rows.setdefault(a[0], []).append((m_, r["claim"]))
    answered_by = {}
    for l in (bak, led):
        for r in _rows(l, "resolved"):
            if str(r.get("answered_by") or "").isdigit():
                answered_by[int(r["cycle"])] = int(r["answered_by"])

    def find_m(n, desc):
        stem = desc.rstrip("…")[:80]
        cands = answer_rows.get(n, [])
        exact = sorted({m_ for m_, c in cands if stem and c.startswith(stem)})
        if exact:
            return exact[0], "accepted-claim-matches-fact"
        if len({m_ for m_, _ in cands}) == 1:
            return cands[0][0], "accepted-claim-names-n"
        if n in answered_by:
            return answered_by[n], "answered_by"
        return None, None

    # Answering facts, in journal order.
    jlines = _read(memory / "journals/analyst.jsonl").splitlines()
    jbad = Skips("cases.py: analyst journal row")
    fbad = Skips("cases.py: journalled fact with no readable file")
    slugs = []
    for line in jlines:
        try:
            r = json.loads(line)
            slug = r.get("slug") or r["fact"]
        except Exception as exc:
            jbad.add(exc)
            continue
        if slug not in slugs:
            slugs.append(slug)
    jbad.report(total=len(jlines))

    c = {"facts": 0, "match": 0, "refuted": 0, "no_verifier": 0, "no_objection": 0, "dead_only": 0}
    records, pairs, seen_n = [], {}, set()
    for slug in slugs:
        try:
            md = _read(memory / f"{slug}.md")
        except OSError as exc:
            fbad.add(exc)                           # retired or renamed facts: counted, not fatal
            continue
        c["facts"] += 1
        desc = description(md)
        a = answers(desc)
        if not a:
            continue
        c["match"] += 1
        n, verdict = a
        if verdict == "REFUTED":
            c["refuted"] += 1
            continue
        v = verifier(n)
        if v is None:
            c["no_verifier"] += 1
            continue
        if n not in obj_cycles:
            c["no_objection"] += 1
            continue
        if n not in objections:
            c["dead_only"] += 1
            continue
        m_, m_src = find_m(n, desc)
        claim, src, clipped = claims.get(n, (None, "none", False))
        own = answers(claim) if claim else None
        primary = n not in seen_n                   # two facts can answer one N: the first one leads
        seen_n.add(n)
        rec = {"kind": "pair", "n": n, "primary": primary, "m": m_, "m_source": m_src,
               "verdict": verdict, "lenses": [x for x in LENSES if x in objections[n]], "slug": slug,
               "claim": claim, "claim_source": src, "claim_clipped": clipped,
               "verifier": v, "objections": objections[n], "answer_fact": md,
               "answer_verifier": verifier(m_) if m_ else None,
               "is_answer": bool(own) if claim else None, "answers_n": own[0] if own else None}
        records.append(rec)
        if primary:
            pairs[n] = {"has_claim": bool(claim), "lenses": rec["lenses"],
                        "is_answer": bool(own), "answers_n": rec["answers_n"]}
    fbad.report(total=len(slugs))

    # Control candidates: accepted in the live ledger, no objection file of any kind, one claim.
    any_obj = {int(m.group(1)) for m in (re.match(r"c(\d+)-", f.name)
                                         for f in (state / "objections").iterdir()) if m}
    live = {}
    for r in _rows(led, "accepted"):
        live.setdefault(int(r["cycle"]), []).append(r)
    controls, cc = {}, {"accepted_rows": len(_rows(led, "accepted")), "no_objection": 0,
                        "no_objection_answers": 0, "multi": 0, "no_verifier": 0}
    for n, rows in sorted(live.items()):
        if n in any_obj or n in obj_cycles:
            continue
        cc["no_objection"] += len(rows)
        cc["no_objection_answers"] += sum(1 for r in rows if answers(r.get("claim")))
        if len(rows) != 1 or not rows[0].get("claim"):
            cc["multi"] += 1                        # c<N>.py is one file: whose verifier is it?
            continue
        v = verifier(n)
        if v is None:
            cc["no_verifier"] += 1
            continue
        own = answers(rows[0]["claim"])
        controls[n] = {"is_answer": bool(own), "answers_n": own[0] if own else None}
        records.append({"kind": "control", "n": n, "claim": rows[0]["claim"],
                        "claim_source": "ledger", "claim_clipped": False, "verifier": v,
                        "is_answer": bool(own), "answers_n": own[0] if own else None})

    sp = split(pairs, controls)
    sp["ledger_cycle"] = led.get("cycle")

    # ---- report --------------------------------------------------------------------------------
    by = {(r["kind"], r["n"]): r for r in records if r["kind"] == "control" or r["primary"]}
    P = [r for r in records if r["kind"] == "pair"]
    prim = [r for r in P if r["primary"]]
    test = [by[("pair", n)] for n in sp["test_disputed"]]
    ctrl = [by[("control", n)] for n in sp["test_control"]]
    train = [by[("pair", n)] for n in sp["train"]]

    def size(xs):
        return f"median {int(statistics.median(xs))}, max {max(xs)}" if xs else "none"

    def learner(r):
        return (len(r["verifier"]) + sum(len(t) for t in r["objections"].values())
                + len(r["answer_fact"]) + len(r["answer_verifier"] or ""))

    lens = {"claim only": 0, "both": 0, "check only": 0}
    for r in P:
        lens["both" if len(r["lenses"]) == 2 else r["lenses"][0] + " only"] += 1
    srcs = lambda rs: ", ".join(f"{s} {sum(1 for r in rs if r['claim_source'] == s)}"
                                for s in ("ledger", "bak", "digest", "none")
                                if any(r["claim_source"] == s for r in rs))
    nver = len([f for f in (state / "verifiers").iterdir() if re.match(r"^c\d+\.py$", f.name)])
    rep = [
        f"ledger at cycle {led.get('cycle')}; verifiers c<N>.py: {nver}; cycles with a check/claim objection file: {len(obj_cycles)}",
        f"analyst facts read: {c['facts']} of {len(slugs)} journalled slugs; description matches the answer wording: {c['match']} "
        f"(REFUTED dropped {c['refuted']}, no c<N>.py {c['no_verifier']}, no objection file {c['no_objection']}, dead lens only {c['dead_only']})",
        f"pairs (CONCEDED/UPHELD with verifier and objection): {len(P)} facts, {len(prim)} distinct N, "
        f"N {min(seen_n)}..{max(seen_n)}; UPHELD {sum(1 for r in P if r['verdict'] == 'UPHELD')}",
        f"lenses: claim only {lens['claim only']}, both {lens['both']}, check only {lens['check only']}",
        f"answering cycle m found for {sum(1 for r in P if r['m'])} of {len(P)} pairs; "
        f"answer_verifier present for {sum(1 for r in P if r['answer_verifier'])}",
        f"claim text for {sum(1 for r in prim if r['claim'])} of {len(prim)} N ({srcs(prim)}); "
        f"N below the lowest test N: {sum(1 for r in prim if r['n'] < sp['lowest_test_n'])}",
        f"digest vs ledger claim where both exist: {len(both)} cycles, identical {dig_same}, "
        f"digest is a clipped prefix {dig_prefix}, clip flag right on {dig_flag_ok}",
        f"test_disputed: {len(test)}, lowest N {sp['lowest_test_n']}, highest {max(sp['test_disputed'], default=0)}; "
        f"claim from {srcs(test)}; clipped {sum(1 for r in test if r['claim_clipped'])}; "
        f"themselves answers {sp['test_answers']}",
        f"controls: accepted rows {cc['accepted_rows']}, with no objection file {cc['no_objection']} "
        f"({cc['no_objection_answers']} are answers); candidates at or above the lowest test N: {sp['control_candidates']} "
        f"(left out: {cc['multi']} cycles with several accepted claims, {cc['no_verifier']} with no c<N>.py); "
        f"test_control: {len(ctrl)}, answers among them {sum(1 for r in ctrl if r['is_answer'])}",
        f"train: {len(train)} ({len(sp['train_with_check'])} with a [check] objection, {len(sp['train_claim_only'])} [claim] only), "
        f"N {min(sp['train'], default=0)}..{max(sp['train'], default=0)}; with m {sum(1 for r in train if r['m'])}, "
        f"with answer_verifier {sum(1 for r in train if r['answer_verifier'])}, with claim text {sum(1 for r in train if r['claim'])}; "
        f"kept out because a test claim answers them: {sp['excluded_from_train_answered_by_test']}",
        f"test prompt (claim + verifier) chars: disputed {size([len(r['claim']) + len(r['verifier']) for r in test])}; "
        f"control {size([len(r['claim']) + len(r['verifier']) for r in ctrl])}",
        f"learner input (verifier + objections + answer_fact + answer_verifier) chars over train: {size([learner(r) for r in train])}",
        f"seed {sp['seed']}; short: {sp['short'] or 'nothing'}",
    ]
    sets = [set(sp["test_disputed"]), set(sp["test_control"]), set(sp["train"])]
    if sets[0] & sets[1] or sets[0] & sets[2] or sets[1] & sets[2]:
        die("cases.py: the test, control and train sets overlap; nothing written")
    return records, sp, rep


def _dump(records, sp):
    return ("".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records),
            json.dumps(sp, indent=1, sort_keys=True) + "\n")


def _write(path, text):
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)      # private data
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--state", type=Path, default=STATE)
    ap.add_argument("--memory", type=Path, default=MEMORY)
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--force", action="store_true", help="replace an existing case set")
    a = ap.parse_args()
    out = a.out.resolve()
    for src in (a.state.resolve(), a.memory.resolve()):
        if out == src or src in out.parents:
            die(f"cases.py: refusing to write under an input tree ({src})")

    records, sp, rep = build(a.state, a.memory)
    print("\n".join(rep))
    cases_txt, split_txt = _dump(records, sp)
    cf, sf = out / "cases.jsonl", out / "split.json"
    if cf.exists() and sf.exists() and not a.force:
        same_c, same_s = cf.read_text() == cases_txt, sf.read_text() == split_txt
        print(f"\nexisting case set in {out} kept (no --force): split.json "
              f"{'identical' if same_s else 'DIFFERS'}, cases.jsonl {'identical' if same_c else 'DIFFERS'}")
        return 0 if same_s else 1
    if sp["short"]:
        die(f"cases.py: the split cannot be filled ({'; '.join(sp['short'])}); nothing written")
    out.mkdir(parents=True, exist_ok=True)
    _write(cf, cases_txt)
    _write(sf, split_txt)
    print(f"\nwrote {cf} ({len(records)} records) and {sf}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
