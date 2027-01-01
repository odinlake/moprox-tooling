#!/usr/bin/env python3
"""`expected_stale`: a breach the operator declared ahead is printed, not raised, until a date.

    python3 services/freshness/test_expected_stale.py

Polar and technogym-cardio breached once an hour from 2026-12-01 through a gap the operator had
already put in health/hints.jsonl (illness, then a house move with no gym for a month): 169 records
of a true and fully explained state, with ~1100 more to come (i-20261208-204200). A lane can now
carry `"expected_stale": {"until": "YYYY-MM-DD", "why": "..."}`. Drives the shipped main() over a
temporary lanes file with a stub kind, and records what would have been raised instead of sending.
"""
import ast
import contextlib
import io
import json
import os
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

# --- what the incident row shows. The pause annotations carry no quoted `why`
# --- (i-20261210-141415), and the row serves the whole detail, fold clause included, up to 1000
# --- chars (i-20261210-201056). The why is as long as the shipped one on polar; the lanes are a
# --- live folded pair and their details the live shapes.
ROW_MSG, LANE_DETAIL_MAX = 300, 1000


def incident_row(record):
    """What logview's incident row serves of a lane-stale record.

    A copy of moprox-homelab services/logview/server.py _row_message(msg, True) and its two
    constants. upstream_row() below checks it against that source wherever the repo is readable."""
    cut = record.find(" | ")
    end = len(record) if cut < 0 else cut
    return record[:max(ROW_MSG, min(end, LANE_DETAIL_MAX))]


HOMELAB = Path(os.environ.get("MOPROX_HOMELAB") or Path.home() / "projects/moprox-homelab")


def upstream_row():
    """logview's own _row_message, compiled on its own, or None if that repo is not readable here.

    incident_row above is a copy of another repo's function, and "change it only when that changes"
    is a wish, not a mechanism: the copy modelled a plain 300-char cut for 21 days after the real
    one stopped doing that, and no test could see it (i-20261210-201056, i-20270101-144210). Where
    the source IS readable the copy is checked against it instead of trusted. claude-dev has the
    checkout at the default path; claude-loop does not, but
    `git clone --depth 1 --filter=blob:none --sparse` reaches it from any host with the deploy key,
    and MOPROX_HOMELAB points this at such a tree. Only the two constants and the one function are
    compiled out of the file, so none of the server's imports or module-level work is needed."""
    src = HOMELAB / "services/logview/server.py"
    if not src.exists():
        # run-tests.py counts `SKIP ` lines and reports them per file: a host where this cannot
        # run is not a host where it was checked.
        print(f"SKIP incident_row is not checked against the logview source, no {src}")
        return None
    wanted = ("ROW_MSG", "LANE_DETAIL_MAX")
    body = [n for n in ast.parse(src.read_text()).body
            if (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") in wanted)
            or (isinstance(n, ast.FunctionDef) and n.name == "_row_message")]
    names = sorted({getattr(n, "name", None) or n.targets[0].id for n in body})
    # A missing name is a rename or a deletion upstream, which leaves the copy modelling something
    # that is not there any more — louder than a silent skip, not quieter.
    case("logview source: the row function and both its constants are still there",
         names, ["LANE_DETAIL_MAX", "ROW_MSG", "_row_message"])
    if names != ["LANE_DETAIL_MAX", "ROW_MSG", "_row_message"]:
        print("SKIP incident_row is not checked against the logview source, see the FAIL above")
        return None
    ns = {}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(src), "exec"), ns)
    return ns["_row_message"]


UPSTREAM = upstream_row()
if UPSTREAM is not None:
    # Both limits, both sides of each, the no-note record the docstring calls all detail, and a
    # record whose note itself contains ` | `.
    WIDTHS = [0, 1, 299, 300, 301, 999, 1000, 1001, 2000]
    RECORDS = (["d" * w + " | " + "n" * 500 for w in WIDTHS] + ["d" * w for w in WIDTHS]
               + ["", " | n", "d" * 400 + " | n | n"])
    case("incident_row matches the logview source on every width",
         [len(r) for r in RECORDS if incident_row(r) != UPSTREAM(r, True)], [])


def folded_row(raised_detail):
    """notifications + amex-alerts-arriving, both breaching past an ended pause, through main().
    Returns (raised, row, the whole fold clause, length of the record's detail part)."""
    amex = "newest record carrying data is 1094.8 h old (limit 120 h), at 2026-11-16T21:13:54+00:00"
    raised, _, _ = run([
        {"name": "amex-alerts-arriving", "kind": "stub", "implied_by": "notifications",
         "detail": amex, "expected_stale": pause(-1, LONG_WHY)},
        {"name": "notifications", "kind": "stub", "detail": raised_detail,
         "expected_stale": pause(-1, LONG_WHY)}])
    record = check.breach_message({"name": "notifications", "note": "n " * 400}, raised[0][1])
    return (raised, incident_row(record), f"; also covers lane amex-alerts-arriving: {amex}{sfx}",
            record.index(" | "))


LONG_WHY = "operator, hints.jsonl: " + "no gym through the house move, back in January. " * 5
case("the why is as long as the shipped one on polar (241 chars)", len(LONG_WHY) >= 241, True)
LIVE = "newest record is 1094.8 h old (limit 24 h), at 2026-11-16T21:14:48+00:00"
raised, row, clause, width = folded_row(LIVE)
case("long why, both ended: one raise, on notifications", [n for n, _ in raised],
     ["notifications"])
case("long why: the why text is in no raised detail",
     [LONG_WHY in d or LONG_WHY[:40] in d for _, d in raised], [False])
case("long why: the row shows the ended pause and the whole fold clause",
     (LIVE + sfx in row, clause in row), (True, True))

# --- the same at the widths where the row's two limits bite: `pad` widens the raised lane's own
# --- detail until the record's detail part is exactly `want` chars.
for want, whole in [(ROW_MSG + 1, True), (LANE_DETAIL_MAX, True), (LANE_DETAIL_MAX + 1, False)]:
    _, row, clause, got = folded_row(LIVE + "x" * (want - width))
    case(f"detail of {want} chars: fold clause {'whole' if whole else 'cut'} in the row, no note",
         (got, clause in row, " | " in row), (want, whole, False))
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

# --- the shipped file: every expected_stale in it parses. technogym-cardio, the other lane it was
# added for, left lanes.json on 2026-12-26 with the suspended Technogym lane.
cfg = json.loads((Path(__file__).resolve().parent / "lanes.json").read_text())
declared = {l["name"]: check.expected_stale(l, TODAY) for l in cfg["lanes"] if "expected_stale" in l}
case("shipped lanes.json: the paused lanes", sorted(declared),
     ["polar", "ultrahuman-coverage"])
case("shipped lanes.json: it ends 2027-01-10", {v[1] for v in declared.values()}, {"2027-01-10"})

print(f"{sum(results)}/{len(results)} ok")
sys.exit(0 if all(results) else 1)
