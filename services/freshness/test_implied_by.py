#!/usr/bin/env python3
"""`implied_by`: two lanes that breach for one event raise ONE incident.

    python3 services/freshness/test_implied_by.py

technogym-cardio's newest record is never newer than polar's, so a week without training breached
both and the queue showed one event as two incidents (i-20261203-211354). The fold must act only
when both have breached in the same run: technogym-cardio alone is the hollow-record case polar
cannot see and stays its own incident. Drives the shipped main() over a temporary lanes file with
a stub kind, and records what would have been raised instead of sending it.
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check

results = []


def case(name, got, want):
    ok = got == want
    results.append(ok)
    print(("ok   " if ok else "FAIL ") + f"{name}: got {got!r} want {want!r}")


def boom(lane, skips):
    raise RuntimeError("check blew up")


def run(lanes):
    """main() over `lanes`; returns ([(lane name, detail)] raised, [err messages])."""
    raised, errs = [], []
    saved = (check.LANES, check.raise_incident, check.errlog.err, dict(check.KINDS))
    with tempfile.TemporaryDirectory() as d:
        check.LANES = Path(d) / "lanes.json"
        check.LANES.write_text(json.dumps({"lanes": lanes}))
        check.KINDS["stub"] = lambda lane, skips: lane.get("detail")
        check.KINDS["boom"] = boom
        check.raise_incident = lambda lane, detail, argv=None: raised.append((lane["name"], detail))
        check.errlog.err = lambda msg, exc=None: errs.append(msg)
        try:
            rc = check.main()
        finally:
            check.LANES, check.raise_incident, check.errlog.err = saved[:3]
            check.KINDS.clear(); check.KINDS.update(saved[3])
    case("main exits 0", rc, 0)
    return raised, errs


def tg(detail="tg 227.7 h", **kw):
    return dict({"name": "technogym-cardio", "kind": "stub", "detail": detail,
                 "implied_by": "polar"}, **kw)


def polar(detail="polar 226.9 h", **kw):
    return dict({"name": "polar", "kind": "stub", "detail": detail}, **kw)


# --- file order as shipped: the implied lane comes FIRST, which is why raising waits for the loop.
raised, errs = run([tg(), polar()])
case("both breach: one raise, on polar, naming technogym-cardio", raised,
     [("polar", "polar 226.9 h; also covers lane technogym-cardio: tg 227.7 h")])
case("both breach: no err", errs, [])

raised, errs = run([polar(), tg()])
case("both breach, other file order: same single raise", raised,
     [("polar", "polar 226.9 h; also covers lane technogym-cardio: tg 227.7 h")])

raised, errs = run([tg(), polar(detail=None)])
case("technogym alone: raised on its own", raised, [("technogym-cardio", "tg 227.7 h")])
case("technogym alone: no err", errs, [])

raised, errs = run([tg(detail=None), polar()])
case("polar alone: raised on its own, nothing appended", raised, [("polar", "polar 226.9 h")])

raised, errs = run([tg(detail=None), polar(detail=None)])
case("neither breaches: nothing raised", raised, [])

# --- the implying lane errored: its state is unknown, so the implied breach must not be dropped.
raised, errs = run([tg(), polar(kind="boom")])
case("polar's check raised: technogym raised on its own", raised, [("technogym-cardio", "tg 227.7 h")])
case("polar's check raised: that err is the only one", len(errs), 1)

# --- a typo in implied_by would switch the fold off without a word.
raised, errs = run([tg(implied_by="polaar"), polar()])
case("implied_by names a missing lane: both raised", raised,
     [("technogym-cardio", "tg 227.7 h"), ("polar", "polar 226.9 h")])
case("implied_by names a missing lane: err", [("polaar" in e and "technogym-cardio" in e) for e in errs],
     [True])
raised, errs = run([tg(implied_by="polaar", detail=None), polar(detail=None)])
case("...and the err does not wait for a breach", len(errs), 1)

# --- an unrelated breach is untouched and keeps file order.
raised, errs = run([{"name": "a", "kind": "stub", "detail": "a stale"}, tg(), polar()])
case("unrelated lane unaffected", raised,
     [("a", "a stale"), ("polar", "polar 226.9 h; also covers lane technogym-cardio: tg 227.7 h")])

# --- a chain has no rule for where the leaf's detail goes: the leaf is not folded, and it says so.
raised, errs = run([tg(), polar(implied_by="a"), {"name": "a", "kind": "stub", "detail": "a stale"}])
case("chain: the middle lane still folds into its root, the leaf is raised", raised,
     [("technogym-cardio", "tg 227.7 h"), ("a", "a stale; also covers lane polar: polar 226.9 h")])
case("chain: err", len(errs), 1)

# --- a dead implied_by on the IMPLYING lane is not a chain: it folds nothing, so it is a root.
# Three spellings of dead, each of which used to raise technogym-cardio separately and tell the
# reader it was a chain: a typo, a self-reference, and an explicit null.
for spelling, imp in (("typo", "polaar"), ("self", "polar"), ("null", None)):
    raised, errs = run([tg(), polar(implied_by=imp)])
    case(f"dead implied_by on the implier ({spelling}): still one incident", raised,
         [("polar", "polar 226.9 h; also covers lane technogym-cardio: tg 227.7 h")])
    case(f"dead implied_by on the implier ({spelling}): no chain err",
         [e for e in errs if "chain" in e], [])
# and the typo itself is still said out loud, on the lane that carries it.
raised, errs = run([tg(), polar(implied_by="polaar")])
case("dead implied_by on the implier: the typo is still an err",
     [("polaar" in e and "polar" in e) for e in errs], [True])

print(f"{sum(results)}/{len(results)} ok")
sys.exit(0 if all(results) else 1)
