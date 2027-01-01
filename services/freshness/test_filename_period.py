#!/usr/bin/env python3
"""check_filename_period(): the two-clause detail fits the incident row and is splittable.

    python3 services/freshness/test_filename_period.py

logview's incident row then served the first 300 chars of a breach record (since i-20261210-201056
it serves a lane's whole detail, up to 1000: check.py RECORD_MAX). statements-halifax's detail
led with the tip clause and ran to 319 chars behind a 31-char head, so the interior-gap clause —
the only evidence in any row that a statement INSIDE the archive was never filed — was cut from
every served row; and the clauses were joined with breach_message's own ` | `, so the detail|note
boundary could not be recovered either (i-20261210-191423).

Driven over the shipped statements-halifax lane and the basenames of the live archive as of
2026-12-10 (unchanged since 2026-07-06). Empty files: the kind reads nothing inside them.
"""
import calendar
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


HALIFAX = ("2025-01-05 2025-02-03 2025-04-03 2025-05-04 2025-06-03 2025-07-03 2025-08-03 "
           "2025-09-03 2025-10-05 2025-11-03 2025-12-03 2026-01-04 2026-02-03 2026-03-03 "
           "2026-04-05 2026-05-03 2026-06-03 2026-07-05").split()
ROW = 300          # a brevity bound for this lane; logview no longer cuts a detail here
HOLE = "2025-02-03.pdf -> 2025-04-03.pdf (59 d)"

lanes = json.loads(check.LANES.read_text())
lanes = lanes["lanes"] if isinstance(lanes, dict) else lanes
shipped = next(l for l in lanes if l["name"] == "statements-halifax")
case("shipped lane is filename_period", shipped["kind"], "filename_period")


def at(stamp, lane, skips=None):
    """The lane's detail with the clock at `stamp` (YYYY-MM-DD, UTC noon)."""
    y, m, d = map(int, stamp.split("-"))
    real = check.time.time
    check.time.time = lambda: calendar.timegm((y, m, d, 12, 0, 0))
    try:
        return check.check_filename_period(lane, set() if skips is None else skips)
    finally:
        check.time.time = real


with tempfile.TemporaryDirectory() as tmp:
    for d in HALIFAX:
        (Path(tmp) / f"{d}.pdf").touch()
    # The cases below measure the hole rule itself, so they run without the shipped declaration of
    # this very hole; the known_gaps cases at the end put it back.
    lane = {k: v for k, v in shipped.items() if k != "known_gaps"}
    lane["glob"] = f"{tmp}/*.pdf"

    # The live state: tip stale AND the interior hole. Also far ahead, where the age gains a digit.
    for stamp in ("2026-12-10", "2028-12-10"):
        detail = at(stamp, lane)
        record = check.breach_message(lane, detail)
        row = record[:ROW]
        case(f"{stamp}: both clauses fire", (HOLE in detail, "newest covered period ends 2026-07-05" in detail), (True, True))
        case(f"{stamp}: head + detail fits the {ROW}-char row",
             len(f"lane {lane['name']} STALE: {detail}") <= ROW, True)
        case(f"{stamp}: the served row carries the hole", HOLE in row, True)
        case(f"{stamp}: the served row carries the tip", "2026-07-05.pdf of 18 file(s)" in row, True)
        case(f"{stamp}: the hole leads the detail", detail.startswith("1 interior gap(s)"), True)
        case(f"{stamp}: detail holds no ` | `", " | " in detail, False)
        case(f"{stamp}: first ` | ` of the record is the detail|note boundary",
             record.split(" | ", 1)[0], f"lane {lane['name']} STALE: {detail}")
        case(f"{stamp}: clauses split on DETAIL_SEP", len(detail.split(check.DETAIL_SEP)), 2)

    # Tip fresh: the hole alone still breaches, in one clause.
    detail = at("2026-07-20", lane)
    case("fresh tip: hole alone", (detail.startswith("1 interior gap(s)"), HOLE in detail,
                                  check.DETAIL_SEP in detail), (True, True, False))

    # No hole (limit above the 59 d step): tip alone, as statements-amex reports.
    detail = at("2026-12-10", dict(lane, max_age_h=1500))
    case("no hole: tip alone", (detail.startswith("newest covered period ends 2026-07-05"),
                               check.DETAIL_SEP in detail), (True, False))

    # Healthy: neither.
    case("fresh and whole: ok", at("2026-07-20", dict(lane, max_age_h=1500)), None)

    # known_gaps (i-20261215-174255): the shipped entry hides exactly that pair and nothing else.
    case("shipped lane declares exactly the 2025-03 hole",
         [(g["from"], g["to"]) for g in shipped.get("known_gaps", [])],
         [("2025-02-03.pdf", "2025-04-03.pdf")])
    kg = dict(lane, known_gaps=shipped["known_gaps"])
    case("known gap, fresh tip: ok", at("2026-07-20", kg), None)
    detail = at("2026-12-10", kg)
    case("known gap, stale tip: tip clause only",
         (detail.startswith("newest covered period ends 2026-07-05"), "interior gap" in detail),
         (True, False))

    errs = []
    real_err = check.errlog.err
    check.errlog.err = lambda msg, exc=None, **kw: errs.append(msg)
    try:
        for bad in ({"from": "2025-02-03.pdf", "to": "2025-04-03.pdf"},
                    [{"from": "2025-02-03.pdf", "to": "2025-04-03.pdf", "why": " "}],
                    [{"from": "2025-02-03.pdf", "why": "x"}],
                    ["2025-02-03.pdf -> 2025-04-03.pdf"],
                    [shipped["known_gaps"][0], {"from": "a.pdf", "to": "b.pdf"}]):
            errs.clear()
            detail = at("2026-07-20", dict(lane, known_gaps=bad))
            case(f"malformed {bad!r:.50}: hole still reported", HOLE in (detail or ""), True)
            case(f"malformed {bad!r:.50}: one err naming the lane",
                 (len(errs), "statements-halifax" in "".join(errs)), (1, True))
        errs.clear()
        at("2026-07-20", kg)
        case("well-formed known_gaps: no err", errs, [])
    finally:
        check.errlog.err = real_err

with tempfile.TemporaryDirectory() as tmp:
    # The declared hole plus a second one elsewhere (2025-10-05 missing): only the second is told.
    for d in HALIFAX:
        if d != "2025-10-05":
            (Path(tmp) / f"{d}.pdf").touch()
    kg = dict(shipped, glob=f"{tmp}/*.pdf")
    detail = at("2026-07-20", kg)
    case("known gap + new hole: only the new one",
         (detail.startswith("1 interior gap(s)"), "2025-09-03.pdf -> 2025-11-03.pdf (61 d)" in detail,
          "2025-02-03.pdf" in detail), (True, True, False))

with tempfile.TemporaryDirectory() as tmp:
    # 2025-04-03.pdf goes missing too: the hole is now 2025-02-03 -> 2025-05-04, not the declared pair.
    for d in HALIFAX:
        if d != "2025-04-03":
            (Path(tmp) / f"{d}.pdf").touch()
    detail = at("2026-07-20", dict(shipped, glob=f"{tmp}/*.pdf"))
    case("known gap widened: breaches", "2025-02-03.pdf -> 2025-05-04.pdf (90 d)" in (detail or ""), True)

with tempfile.TemporaryDirectory() as tmp:
    # 2026-04-05.pdf is filed, misnamed 2026-04-31 — date-SHAPED, no real date. The detail it
    # leaves is byte-identical to the archive that really never filed that period, so the skip is
    # the whole difference between "go and get April" and "rename a file".
    for d in HALIFAX:
        (Path(tmp) / f"{'2026-04-31' if d == '2026-04-05' else d}.pdf").touch()
    skips = set()
    detail = at("2026-07-20", dict(shipped, glob=f"{tmp}/*.pdf"), skips)
    case("unreal date: counted as a member the lane cannot read",
         sorted(str(e) for e in skips),
         ["2026-04-31.pdf names a period 2026-04-31 that is not a real date"])
    case("unreal date: the hole it leaves is still reported",
         "2026-03-03.pdf -> 2026-05-03.pdf (61 d)" in (detail or ""), True)

case("DETAIL_SEP is not breach_message's separator", " | " in check.DETAIL_SEP, False)

print(f"{sum(results)}/{len(results)} ok")
sys.exit(0 if all(results) else 1)
