#!/usr/bin/env python3
"""check_jsonl_fraction's two directions, on synthetic jsonl.

    python3 services/freshness/test_fraction.py

The floor (`min_fraction`) is the degradation case and was all this checker had. The ceiling
(`max_fraction`) fires on a condition IMPROVING, which is what the amex-alert-detail-returned lane
needs and what lanes.json's notifications note recorded as impossible until 2026-10-10. Both of the
cases that matter are here: a ceiling must actually fire when the fraction rises past it, and a lane
that sets NEITHER bound must raise rather than evaluate to `ok` forever.
"""
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check

results = []


def case(name, got, want):
    ok = got == want
    results.append(ok)
    print(("ok   " if ok else "FAIL ") + f"{name}: got {got!r} want {want!r}")


def lane(tmp, **kw):
    """A jsonl_fraction lane over `tmp`, window wide enough to hold everything written."""
    base = {"name": "t", "kind": "jsonl_fraction", "glob": str(tmp), "field": "ts",
            "window_h": 24, "where": {"field": "app", "equals": "amex"},
            "predicate": {"field": "text", "matches": r"[£$€]\s?[0-9]"}, "min_records": 4}
    base.update(kw)
    return base


def write(tmp, detailed, bare, other=0):
    """`detailed` alerts carrying an amount, `bare` without, `other` from another app."""
    now = time.time()
    with open(tmp, "w") as fh:
        for i in range(detailed):
            fh.write(json.dumps({"ts": now - i, "app": "amex",
                                 "text": f"You have a £{i}.41 charge at SAINSBURYS."}) + "\n")
        for i in range(bare):
            fh.write(json.dumps({"ts": now - i, "app": "amex",
                                 "text": "There was a transaction on your card."}) + "\n")
        for i in range(other):
            fh.write(json.dumps({"ts": now - i, "app": "telegram", "text": "£5 for lunch?"}) + "\n")


def run(l):
    return check.check_jsonl_fraction(l, check.errlog.Skips("test"))


with tempfile.TemporaryDirectory() as d:
    tmp = Path(d) / "notif.jsonl"

    # --- the ceiling can fire. The whole point: it is silent on the permanent bare state and loud
    # the moment detail returns, which no operator in this checker could express before.
    write(tmp, detailed=0, bare=69)
    case("ceiling silent while every alert is bare", run(lane(tmp, max_fraction=0.10)), None)
    write(tmp, detailed=3, bare=66)                 # the monthly billing notices, 4.3%
    case("ceiling clears the billing cycle", run(lane(tmp, max_fraction=0.10)), None)
    write(tmp, detailed=12, bare=57)                # detail is back
    got = run(lane(tmp, max_fraction=0.10))
    case("ceiling FIRES when detail returns", (got or "").split(" of")[0], "12/69 (17%)")
    case("ceiling breach says ABOVE, not 'only'", "ABOVE the ceiling 10%" in (got or ""), True)

    # --- the floor is unchanged, including that it is the opposite direction on the same data.
    write(tmp, detailed=0, bare=69)
    got = run(lane(tmp, min_fraction=0.50))
    case("floor fires on the bare state", (got or "").startswith("only 0/69 (0%)"), True)
    write(tmp, detailed=60, bare=9)
    case("floor silent when detail is present", run(lane(tmp, min_fraction=0.50)), None)

    # --- both bounds at once: a band.
    write(tmp, detailed=35, bare=34)
    case("inside the band", run(lane(tmp, min_fraction=0.20, max_fraction=0.80)), None)

    # --- a lane naming neither bound computes a fraction and compares it to nothing. It must raise:
    # the main loop turns that into an err-level line naming the lane, where returning None would
    # print `ok` for a lane nobody is checking.
    write(tmp, detailed=12, bare=57)
    try:
        run(lane(tmp))
        case("no bound raises", "returned", "ValueError")
    except ValueError as exc:
        case("no bound raises", "NOT being evaluated" in str(exc), True)

    # --- and it raises BEFORE the glob is consulted, so a config typo is loud even on a lane whose
    # files have moved: an empty glob returns its own breach string and would mask the typo.
    try:
        run(lane(Path(d) / "nope-*.jsonl"))
        case("no bound raises ahead of the glob check", "returned", "ValueError")
    except ValueError:
        case("no bound raises ahead of the glob check", True, True)

    # --- a bound no fraction can cross is the same config error as naming no bound at all, and the
    # silent half of it: a ceiling of 1 (the live `0.1` with its `0.` lost) or 10 (a percent) is
    # never exceeded, a floor of 0 never undercut, so the lane prints `ok` for good. The legal
    # extremes stay legal, because "every record" and "none may" are real settings.
    write(tmp, detailed=12, bare=57)                                   # 17%: inside every band below
    for name, kw in (("ceiling 1 (the lost '0.')", {"max_fraction": 1}),
                     ("ceiling 10 (a percent)", {"max_fraction": 10}),
                     ("ceiling -0.1", {"max_fraction": -0.1}),
                     ("floor 0", {"min_fraction": 0}),
                     ("floor 6 (a percent)", {"min_fraction": 6}),
                     ("floor True", {"min_fraction": True}),
                     ("floor '0.5' as text", {"min_fraction": "0.5"})):
        try:
            run(lane(tmp, **kw))
            case(f"{name} raises", "returned", "ValueError")
        except ValueError as exc:
            case(f"{name} raises", "NOT being evaluated" in str(exc), True)
    case("floor 1.0 is legal and fires", (run(lane(tmp, min_fraction=1.0)) or "").endswith("(floor 100%)"), True)
    case("ceiling 0.0 is legal and fires", "ABOVE the ceiling 0%" in (run(lane(tmp, max_fraction=0.0)) or ""), True)

    # --- min_records still gates: too little traffic is not a verdict in either direction.
    write(tmp, detailed=2, bare=0)
    case("below min_records, ceiling abstains", run(lane(tmp, max_fraction=0.10)), None)

    # --- last_n: the newest N matching rows, not a trailing window (i-20261211-101241). The live
    # shape: one row per day, `date` read as 00:00 UTC, 6 of the newest 10 satisfying. Under
    # window_h 240 the verdict flips across a UTC midnight with no write to the file; under
    # last_n 10 it cannot.
    days = [("2026-12-01", 96), ("2026-12-02", 30), ("2026-12-03", 83), ("2026-12-04", 94),
            ("2026-12-05", 94), ("2026-12-06", 66), ("2026-12-07", 13), ("2026-12-08", 12),
            ("2026-12-09", 33), ("2026-12-10", 60)]
    daily = Path(d) / "daily.jsonl"

    def write_days(rows):
        with open(daily, "w") as fh:
            for dt, pts in rows:
                fh.write(json.dumps({"date": dt, "hr_points": pts, "hr_span_h": 1.0}) + "\n")

    def day_lane(**kw):
        base = {"name": "t", "kind": "jsonl_fraction", "glob": str(daily), "field": "date",
                "where": {"field": "hr_span_h", "notnull": True},
                "predicate": {"field": "hr_points", "at_least": 40},
                "min_fraction": 0.6, "min_records": 4}
        base.update(kw)
        return base

    def at(iso, l):
        real = time.time
        time.time = lambda: check.parse_ts(iso)
        try:
            return run(l)
        finally:
            time.time = real

    write_days(days)
    before, after = "2026-12-10T23:03:47+00:00", "2026-12-11T00:03:17+00:00"
    case("window_h: ok before midnight (6/10)", at(before, day_lane(window_h=240)), None)
    case("window_h: STALE after midnight, same file",
         (at(after, day_lane(window_h=240)) or "").split(" satisfy")[0],
         "only 5/9 (56%) of matching records in the last 240 h")
    case("last_n: ok before midnight", at(before, day_lane(last_n=10)), None)
    case("last_n: ok after midnight, same file", at(after, day_lane(last_n=10)), None)
    case("last_n: same verdict a year on", at("2027-12-11T00:00:00+00:00", day_lane(last_n=10)),
         None)

    # --- and it still breaches, on the newest N by STAMP: a backfilled old date appended at the
    # end of the file does not displace a newer row, and a row failing `where` takes no slot.
    write_days(days + [("2026-12-11", 5), ("2026-11-20", 99)])
    with open(daily, "a") as fh:
        fh.write(json.dumps({"date": "2026-12-12", "hr_points": 99, "hr_span_h": None}) + "\n")
    case("last_n: breach names its scope", at(after, day_lane(last_n=10)),
         "only 5/10 (50%) of the newest 10 matching records satisfy the predicate (floor 60%)")
    case("last_n: fewer rows than N are all judged",
         (at(after, day_lane(last_n=50, min_fraction=0.9)) or "").split(" of")[0],
         "only 7/12 (58%)")
    case("last_n: min_records still gates", at(after, day_lane(last_n=3)), None)

    # --- both, neither, or a last_n that is not a whole number >= 1: raise, never judge. And the
    # same of window_h, the alternative it is declared against: a window of 0 or fewer hours holds
    # no record, so `total` is 0, 0 is under any min_records >= 1, and the lane printed `ok` for
    # ever at no level. `True` is excluded because isinstance says it is an int and it would
    # silently mean a 1 h window; a string reached the arithmetic and raised a bare TypeError
    # naming neither the key nor the lane.
    for name, kw in (("both window_h and last_n", {"window_h": 240, "last_n": 10}),
                     ("neither window_h nor last_n", {}),
                     ("last_n 0", {"last_n": 0}), ("last_n 2.5", {"last_n": 2.5}),
                     ("last_n true", {"last_n": True}),
                     ("window_h 0", {"window_h": 0}),
                     ("window_h 0.0", {"window_h": 0.0}),
                     ("window_h -240", {"window_h": -240}),
                     ("window_h true", {"window_h": True}),
                     ("window_h '240' as text", {"window_h": "240"})):
        try:
            run(day_lane(**kw))
            case(f"{name} raises", "returned", "ValueError")
        except ValueError as exc:
            case(f"{name} raises", "NOT being evaluated" in str(exc), True)
    # The legal values stay legal, and a fractional window is a real setting (0.5 h).
    case("window_h 240 still judges", (at(before, day_lane(window_h=240)) or "").split(" of")[0],
         "only 6/11 (55%)")
    case("window_h 0.5 is legal and judges",
         (at(after, day_lane(window_h=0.5, min_records=1)) or "").split(" of")[0], "only 0/1 (0%)")

print(f"{sum(results)}/{len(results)} ok")
sys.exit(0 if all(results) else 1)
