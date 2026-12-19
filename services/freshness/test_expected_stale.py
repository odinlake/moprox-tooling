#!/usr/bin/env python3
"""`expected_stale`: a breach the operator declared ahead is printed, not raised, until a date.

    python3 services/freshness/test_expected_stale.py

Polar and technogym-cardio breached once an hour from 2026-12-01 through a gap the operator had
already put in health/hints.jsonl (illness, then a house move with no gym for a month): 169 records
of a true and fully explained state, with ~1100 more to come (i-20261208-204200). A lane can now
carry `"expected_stale": {"until": "YYYY-MM-DD", "why": "..."}`. Drives the shipped main() over a
temporary lanes file with a stub kind, and records what would have been raised instead of sending.
"""
import contextlib
import io
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check

results = []
TODAY = datetime.now(timezone.utc).date()
WHY = "operator: no gym; hints.jsonl ts X"


def day(offset):
    return (TODAY + timedelta(days=offset)).isoformat()


def case(name, got, want):
    ok = got == want
    results.append(ok)
    print(("ok   " if ok else "FAIL ") + f"{name}: got {got!r} want {want!r}")


def run(lanes):
    """main() over `lanes`; returns ([(lane name, detail)] raised, [err messages], stdout lines)."""
    raised, errs, out = [], [], io.StringIO()
    saved = (check.LANES, check.raise_incident, check.errlog.err, dict(check.KINDS))
    with tempfile.TemporaryDirectory() as d:
        check.LANES = Path(d) / "lanes.json"
        check.LANES.write_text(json.dumps({"lanes": lanes}))
        check.KINDS["stub"] = lambda lane, skips: lane.get("detail")
        check.raise_incident = lambda lane, detail, argv=None: raised.append((lane["name"], detail))
        check.errlog.err = lambda msg, exc=None: errs.append(msg)
        try:
            with contextlib.redirect_stdout(out):
                rc = check.main()
        finally:
            check.LANES, check.raise_incident, check.errlog.err = saved[:3]
            check.KINDS.clear(); check.KINDS.update(saved[3])
    case("main exits 0", rc, 0)
    return raised, errs, out.getvalue().splitlines()


def pause(offset=30, why=WHY):
    return {"until": day(offset), "why": why}


def tg(detail="tg 345.0 h", **kw):
    return dict({"name": "technogym-cardio", "kind": "stub", "detail": detail,
                 "implied_by": "polar"}, **kw)


def polar(detail="polar 344.0 h", **kw):
    return dict({"name": "polar", "kind": "stub", "detail": detail}, **kw)


# --- as shipped: both lanes paused, both breaching.
raised, errs, out = run([tg(expected_stale=pause()), polar(expected_stale=pause())])
case("both paused: nothing raised", raised, [])
case("both paused: no err", errs, [])
case("both paused: both printed as EXPECTED, with the end date and the why",
     [l for l in out if l.startswith("EXPECTED")],
     [f"EXPECTED technogym-cardio: tg 345.0 h  [not raised until {day(30)}: {WHY}]",
      f"EXPECTED polar: polar 344.0 h  [not raised until {day(30)}: {WHY}]"])
case("both paused: no STALE line", [l for l in out if l.startswith("STALE")], [])
case("both paused: summary counts them apart",
     out[-1], "0 breach(es), 2 expected and not raised, across 2 lane(s)")

# --- the window is inclusive of its last day, and over the day after.
raised, errs, out = run([polar(expected_stale=pause(0))])
case("until today: still not raised", raised, [])
raised, errs, out = run([polar(expected_stale=pause(-1))])
case("until yesterday: raised, with the ended pause in the detail", raised,
     [("polar", f"polar 344.0 h [expected_stale ended {day(-1)}]")])
case("until yesterday: no err", errs, [])
case("until yesterday: printed as STALE, not EXPECTED", [l.split()[0] for l in out[:1]], ["STALE"])
case("until yesterday: summary", out[-1], "1 breach(es), 0 expected and not raised, across 1 lane(s)")

# --- both ended: one incident as before, each detail carrying its own suffix.
raised, errs, out = run([tg(expected_stale=pause(-1)), polar(expected_stale=pause(-1))])
sfx = f" [expected_stale ended {day(-1)}]"
case("both ended: folded into one raise on polar", raised,
     [("polar", f"polar 344.0 h{sfx}; also covers lane technogym-cardio: tg 345.0 h{sfx}")])

# --- malformed: fail open. The lane raises as normal and the value is an err on every run.
for label, bad in [("until missing", {"why": WHY}),
                   ("until not a date", {"until": "January", "why": WHY}),
                   ("until an impossible date", {"until": "2027-02-30", "why": WHY}),
                   ("until not zero-padded", {"until": "2027-1-10", "why": WHY}),
                   ("why missing", {"until": day(30)}),
                   ("why blank", {"until": day(30), "why": "  "}),
                   ("not an object", day(30))]:
    raised, errs, out = run([polar(expected_stale=bad)])
    case(f"malformed ({label}): raised as normal, no suffix", raised, [("polar", "polar 344.0 h")])
    case(f"malformed ({label}): one err naming the lane",
         [("polar" in e and "expected_stale" in e) for e in errs], [True])
raised, errs, out = run([polar(detail=None, expected_stale={"until": "January", "why": WHY})])
case("malformed: the err does not wait for a breach", len(errs), 1)
case("malformed, lane ok: nothing raised", raised, [])

# --- a well-formed date past PAUSE_MAX_DAYS is malformed too: it is the one spelling of "a pause
# --- with no end" the shape checks cannot see (every year/month slip leaves a valid date).
case("the bound itself is still accepted",
     check.expected_stale(polar(expected_stale=pause(check.PAUSE_MAX_DAYS)), TODAY)[0], "active")
try:
    got = check.expected_stale(polar(expected_stale=pause(check.PAUSE_MAX_DAYS + 1)), TODAY)[0]
except ValueError as exc:
    got = f"ValueError mentioning the distance: {str(check.PAUSE_MAX_DAYS + 1) in str(exc)}"
case("one day over it is not", got, "ValueError mentioning the distance: True")

SLIP = (datetime.fromisoformat("2927-01-10").date() - TODAY).days   # the live value, one char out
for label, offset in [("one day over", check.PAUSE_MAX_DAYS + 1),
                      ("2027-01-10 mistyped 2927-01-10", SLIP)]:
    raised, errs, out = run([polar(expected_stale=pause(offset))])
    case(f"over the bound ({label}): raised as normal, no suffix", raised,
         [("polar", "polar 344.0 h")])
    case(f"over the bound ({label}): one err naming the lane and the date",
         [("polar" in e and "expected_stale" in e and day(offset) in e) for e in errs], [True])
    case(f"over the bound ({label}): not printed as EXPECTED",
         [l for l in out if l.startswith("EXPECTED")], [])

# --- a pause on one lane of the pair must not hide the other.
raised, errs, out = run([tg(), polar(expected_stale=pause())])
ALONE = (f" [raised alone: implying lane polar breached too but is paused until {day(30)}]")
case("paused polar + unpaused technogym: technogym raised alone, under its own name, and its "
     "detail says the pause is why", raised, [("technogym-cardio", "tg 345.0 h" + ALONE)])
case("paused polar + unpaused technogym: the STALE line carries it too, and is not folded",
     [l for l in out if l.startswith("STALE")], ["STALE  technogym-cardio: tg 345.0 h" + ALONE])
case("paused polar + unpaused technogym: no err", errs, [])
case("paused polar + unpaused technogym: summary",
     out[-1], "1 breach(es), 1 expected and not raised, across 2 lane(s)")
raised, errs, out = run([tg(expected_stale=pause()), polar()])
case("unpaused polar + paused technogym: polar raised without `also covers`", raised,
     [("polar", "polar 344.0 h")])
case("unpaused polar + paused technogym: no err", errs, [])

# --- the suffix is only for an implier that BREACHED inside its pause in this run.
raised, errs, out = run([tg(), polar(detail=None, expected_stale=pause())])
case("paused polar that reads ok + technogym breaching: raised alone, no suffix", raised,
     [("technogym-cardio", "tg 345.0 h")])
raised, errs, out = run([tg(), polar(expected_stale=pause(-1))])
case("ended pause on polar + technogym breaching: the normal fold, no `raised alone`", raised,
     [("polar", f"polar 344.0 h [expected_stale ended {day(-1)}]"
                f"; also covers lane technogym-cardio: tg 345.0 h")])

# --- what the incident row shows: logview serves the record's first 300 chars, so the pause
# --- annotations carry no quoted `why` and the fold stays inside the cut (i-20261210-141415).
# --- The why is as long as the shipped one on polar; the details are the shipped shapes.
LONG_WHY = "operator, hints.jsonl: " + "no gym through the house move, back in January. " * 5
case("the why is as long as the shipped one on polar (241 chars)", len(LONG_WHY) >= 241, True)
raised, errs, out = run([
    tg(detail="newest record is 345.0 h old (limit 336 h), at 2026-11-26T09:00:00+00:00",
       expected_stale=pause(-1, LONG_WHY)),
    polar(detail="newest record is 344.0 h old (limit 336 h), at 2026-11-26T10:00:00+00:00",
          expected_stale=pause(-1, LONG_WHY))])
case("long why, both ended: one raise, on polar", [n for n, _ in raised], ["polar"])
case("long why: the why text is in no raised detail",
     [LONG_WHY in d or LONG_WHY[:40] in d for _, d in raised], [False])
row = check.breach_message({"name": "polar", "note": "n " * 400}, raised[0][1])[:300]
case("long why: the first 300 chars of the record show the ended pause and the fold",
     ("[expected_stale ended" in row, "also covers lane technogym-cardio" in row), (True, True))
raised, errs, out = run([tg(), polar(expected_stale=pause(30, LONG_WHY))])
case("long why, raised alone: the suffix is the diagnosis and nothing after the date",
     raised, [("technogym-cardio", "tg 345.0 h" + ALONE)])
case("raised alone: the suffix stays under 100 chars", len(ALONE) < 100, True)

raised, errs, out = run([tg(expected_stale=pause(-1)), polar(expected_stale=pause())])
case("ended pause on technogym + paused polar: both suffixes, the ended one first", raised,
     [("technogym-cardio", f"tg 345.0 h [expected_stale ended {day(-1)}]" + ALONE)])
raised, errs, out = run([{"name": "a", "kind": "stub", "detail": "a stale"},
                         polar(expected_stale=pause())])
case("a lane with no implied_by beside a paused one: no suffix", raised, [("a", "a stale")])

# --- a lane that is ok says nothing about its pause, live or ended.
raised, errs, out = run([polar(detail=None, expected_stale=pause()),
                         tg(detail=None, expected_stale=pause(-1))])
case("ok lanes: nothing raised", raised, [])
case("ok lanes: no err", errs, [])
case("ok lanes: plain ok lines, the pause is not mentioned", out,
     ["ok     polar", "ok     technogym-cardio"]
     + [l for l in out if l.startswith("NOT RAISING")]
     + ["0 breach(es), 0 expected and not raised, across 2 lane(s)"])

# --- a lane with no key and an unrelated lane behave exactly as before.
raised, errs, out = run([{"name": "a", "kind": "stub", "detail": "a stale"},
                         tg(expected_stale=pause()), polar(expected_stale=pause())])
case("unrelated lane still raised", raised, [("a", "a stale")])

# --- the shipped file: every expected_stale in it parses, and the two it was added for are there.
cfg = json.loads((Path(__file__).resolve().parent / "lanes.json").read_text())
declared = {l["name"]: check.expected_stale(l, TODAY) for l in cfg["lanes"] if "expected_stale" in l}
case("shipped lanes.json: the paused lanes", sorted(declared), ["blood-pressure", "polar", "technogym-cardio"])
case("shipped lanes.json: the gym pair end 2027-01-10",
     {declared[k][1] for k in ("polar", "technogym-cardio")}, {"2027-01-10"})
# blood-pressure: built 2026-12-19, no data until the operator enables the phone's BP sensors.
case("shipped lanes.json: blood-pressure ends 2026-12-27", declared["blood-pressure"][1], "2026-12-27")

print(f"{sum(results)}/{len(results)} ok")
sys.exit(0 if all(results) else 1)
