#!/usr/bin/env python3
"""reconcile.py step 6: the high tier is indexed whole and alone; a high fact left out is named at err.

    python3 services/memory/test_high_tier.py

MEMORY.md was byte-identical except for its cold counter for 55 days (2026-10-12 to 12-06) because
an already-indexed high fact outranked every newer one, so 13 of 44 high facts could never get in
(i-20261206-161252). What must hold now, driving the shipped file as a child over a temp store:
a planted high fact is admitted while the state file lists other high facts as hot; an overflowing
high tier loses its longest row, not a short one, and says which at err, on dry runs too; the
result does not depend on the state file.

Below high nothing is indexed (i-20261206-211411). normal/low used to fill the bytes high left,
ranked with the same incumbency bonus: 8 slots for ~550 facts, frozen, and closed without a word as
high grew. So: a normal fact is not indexed whether or not a state file names it, however large the
budget, and not into the bytes an overflowing high tier leaves over; no state file is written.

And the journal does not vote on membership (i-20261216-161521): a row claiming a salience neither
promotes nor demotes, while the same row's agent is still folded back into the fact file.
"""
import json
import os
import atexit
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "reconcile.py"
results = []


def case(name, got, want):
    ok = got == want
    results.append(ok)
    print(("ok   " if ok else "FAIL ") + f"{name}: got {got!r} want {want!r}")


def store(facts, hot=None, journal=None):
    """facts: {name: (salience, desc_len, last_used)}. hot: names for the state file, or None.
    journal: {filename: [row, ...]} written under journals/, as the agents append them."""
    d = Path(tempfile.mkdtemp(prefix="reconcile-test-"))
    atexit.register(shutil.rmtree, d, ignore_errors=True)   # best-effort cleanup of a temp store
    for name, (sal, n, used) in facts.items():
        (d / f"{name}.md").write_text(
            f"---\nname: {name}\ndescription: {'x' * n}\nmetadata:\n  type: project\n"
            f"  scope: global\n  salience: {sal}\n  last_used: {used}\n---\n\nbody\n")
    if hot is not None:
        (d / ".reconcile-state.json").write_text(json.dumps({"hot": sorted(hot)}))
    for fname, rows in (journal or {}).items():
        (d / "journals").mkdir(exist_ok=True)
        (d / "journals" / fname).write_text("".join(json.dumps(r) + "\n" for r in rows))
    return d


def run(d, budget=None, dry=False):
    env = {k: v for k, v in os.environ.items() if k not in ("MEMORY_BUDGET", "TODAY")}
    env["MEMORY_DIR"] = str(d)
    if budget is not None:
        env["MEMORY_BUDGET"] = str(budget)
    r = subprocess.run([sys.executable, str(SCRIPT)] + (["--dry-run"] if dry else []),
                       env=env, capture_output=True, text=True)
    idx = d / "MEMORY.md"
    rows = re.findall(r"^- \[([^\]]+)\]", idx.read_text(), re.M) if idx.exists() else None
    errs = [l for l in r.stderr.splitlines() if l.startswith("<3>")]
    return r, rows, errs


# --- arm A: three high incumbents hold 490 of 500 B; a newer-or-not 28 B high fact is planted.
#     Tier is 518 B, so one row must go: the longest, and never the probe.
#     Every figure here is the row AS WRITTEN, in bytes -- `- [name](name.md) — <desc> <glyphs>` and
#     its newline -- because that is what the budget now counts (reconcile.py line_cost/row).
A = {"inc-a": ("high", 100, "2026-12-01"), "inc-b": ("high", 100, "2026-12-01"),
     "inc-long": ("high", 200, "2026-12-01"), "probe": ("high", 0, "2026-01-01")}
INC = ["inc-a", "inc-b", "inc-long"]
r, rows, errs = run(store(A, hot=INC), budget=500)
case("A: exit status 0 on overflow", r.returncode, 0)
case("A: probe admitted past the incumbents; longest row is the one lost", rows, ["inc-a", "inc-b", "probe"])
case("A: summary names the dropped high fact",
     "1 high dropped: inc-long" in r.stdout, True)
case("A: exactly one err line", len(errs), 1)
e = errs[0] if errs else ""
case("A: err names the fact, its cost, the tier's bytes and the budget",
     ("inc-long (234 B)" in e, "4 high facts need 518 B" in e, "MEMORY_BUDGET is 500 B" in e),
     (True, True, True))
case("A: err names no fact that is indexed", [n for n in ("inc-a", "inc-b", "probe") if n in e], [])
case("A: err says what to do",
     "Demote one out of high or shorten a description; do not just raise MEMORY_BUDGET" in e, True)

# --- the same store with no state file, and with the state file naming the loser: same index
_, rows_nostate, _ = run(store(A), budget=500)
case("A: no state file, same index", rows_nostate, rows)
_, rows_other, _ = run(store(A, hot=["inc-long", "probe"]), budget=500)
case("A: state file naming the longest row as hot, same index", rows_other, rows)

# --- recency plays no part inside high: make the longest row the newest
A2 = dict(A, **{"inc-long": ("high", 200, "2026-12-31")})
_, rows_new, _ = run(store(A2, hot=INC), budget=500)
case("A: longest row newest by last_used, still the one lost", rows_new, rows)

# --- dry run: same report, nothing written
d = store(A, hot=INC)
r, rows, errs = run(d, budget=500, dry=True)
case("dry-run: err line still emitted", (len(errs), "inc-long (234 B)" in (errs or [""])[0]), (1, True))
case("dry-run: summary still names it", "1 high dropped: inc-long [dry-run]" in r.stdout, True)
case("dry-run: MEMORY.md not written", rows, None)

# --- the tier fits: whole tier indexed, nothing at err, summary says 0
r, rows, errs = run(store(A, hot=INC), budget=518)
case("fits exactly: all four high rows indexed", rows, ["inc-a", "inc-b", "inc-long", "probe"])
case("fits exactly: no err line", errs, [])
case("fits exactly: summary says 0 high dropped", ", 0 high dropped\n" in r.stdout, True)
r, rows, errs = run(store(A, hot=INC))
case("default budget: all four indexed, 0 dropped, no err",
     (rows, "/16000 B)" in r.stdout, ", 0 high dropped" in r.stdout, errs),
     (["inc-a", "inc-b", "inc-long", "probe"], True, True, []))

# --- equal cost inside high: name breaks the tie, whatever the state file says
T = {"tie-a": ("high", 50, "2026-01-01"), "tie-b": ("high", 50, "2026-12-01")}
r, rows, errs = run(store(T, hot=["tie-b"]), budget=100)
case("tie: first by name kept, and the other named", (rows, "1 high dropped: tie-b" in r.stdout), (["tie-a"], True))

# --- below high nothing is indexed: neither an incumbent named in a state file nor a newer fact,
#     and the state file changes nothing. An unindexed normal fact is not an err.
N = {"norm-old": ("normal", 50, "2026-01-01"), "norm-new": ("normal", 50, "2026-12-01"),
     "low-one": ("low", 0, "2026-12-01"), "top": ("high", 10, "2026-06-01")}
r, rows, errs = run(store(N, hot=["norm-old", "top"]), budget=250)
case("normal: neither the state-file incumbent nor the newer fact is indexed", rows, ["top"])
case("normal: an unindexed normal fact is not reported as high or at err",
     (", 0 high dropped" in r.stdout, errs), (True, []))
case("normal: summary counts high only as hot, the rest as cold",
     "4 facts, 1 hot (34/250 B), 3 cold," in r.stdout, True)
_, rows, _ = run(store(N), budget=250)
case("normal: no state file, same index", rows, ["top"])

# --- room is not the reason: with the budget far above the high tier, still high only
d = store(N, hot=["norm-old", "low-one"])
r, rows, errs = run(d, budget=100000)
case("huge budget: normal/low rows still not indexed", (rows, errs), (["top"], []))
foot = [l for l in (d / "MEMORY.md").read_text().splitlines() if l.startswith("## ") and "more" in l]
case("footer: one line, counts the unindexed facts, does not send the reader to the archive",
     (len(foot), "(3 more facts at normal/low salience" in (foot or [""])[0], "archive" in (foot or [""])[0]),
     (1, True, False))

# --- high overflows and the bytes left over would fit a small normal fact: it is not admitted
O = {"h-short": ("high", 20, "2026-01-01"), "h-long": ("high", 200, "2026-01-01"),
     "n-tiny": ("normal", 0, "2026-12-01")}
d = store(O, hot=["n-tiny"])
r, rows, errs = run(d, budget=200)                            # h-short 52 B, 148 B left, n-tiny 30 B
case("overflow: leftover bytes are not spent on a normal row",
     (rows, "1 high dropped: h-long" in r.stdout, len(errs)), (["h-short"], True, 1))
# the err reaches the journal; the index itself must not pass a dropped high fact off as normal/low
heads = [l for l in (d / "MEMORY.md").read_text().splitlines() if l.startswith("## ")]
case("overflow: the index names the dropped high fact, and counts only the one normal fact as normal/low",
     ([re.search(r"\((\d+) more facts at normal/low", l).group(1) for l in heads if "more facts" in l],
      [bool(re.search(r"h-long.*\(h-long\.md\)", l)) for l in heads if "MEMORY_BUDGET" in l]),
     (["1"], [True]))

# --- a journal row does not vote on index membership (i-20261216-161521). `salience:` in a row is
#     audit trail; the file's own field decides. Until 2026-12-16 the fold overrode the file, and
#     which row won was journal FILENAME order, so `august-agents-project` -- demoted in its file
#     and in its newest row -- stayed in the tier and put it 87 B over budget. Both directions, and
#     a control proving the SAME rows are read: their agent is folded into both files.
J = {"j-demoted": ("normal", 10, "2026-01-01"), "j-high": ("high", 10, "2026-01-01")}
d = store(J, journal={"steward.jsonl": [
    {"ts": "2026-12-01", "slug": "j-demoted", "agent": "steward", "action": "update",
     "salience": "high", "note": "salience normal -> high"},
    {"ts": "2026-12-01", "slug": "j-high", "agent": "steward", "action": "update",
     "salience": "normal", "note": "salience high -> normal"}]})
r, rows, errs = run(d, budget=10000)
case("journal: a row claiming high does not index a normal fact, nor a row claiming normal un-index a high one",
     (rows, errs, r.returncode), (["j-high"], [], 0))
case("journal: those same rows WERE read -- their agent is folded back into both fact files",
     [("agents: [steward]" in (d / f"{n}.md").read_text()) for n in ("j-demoted", "j-high")],
     [True, True])

# --- no state file is written, and one that is already there is neither read nor rewritten
d = store(N)
run(d)
case("a run writes no .reconcile-state.json", (d / ".reconcile-state.json").exists(), False)
d = store(N, hot=["norm-old"])
before = (d / ".reconcile-state.json").read_bytes()
run(d)
case("a stale state file is left as it was", (d / ".reconcile-state.json").read_bytes(), before)

print(f"{sum(results)}/{len(results)} ok")
sys.exit(0 if all(results) else 1)
