"""steps.py: samples dedupe on last_updated, day = local date of the reading, day figure = max."""
import json, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import steps


def line(lu, n, app="moprox.steps"):
    return json.dumps({"ts": lu, "post_time": 1, "app": app, "title": "steps-sample",
                       "text": json.dumps({"steps": str(n), "last_updated": lu, "attributes": {},
                                           "distance": "1.2", "distance_unit": "km",
                                           "floors_ascended": "3", "floors_descended": "2"})})


def test_read_and_daily():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "notif.jsonl"
        src.write_text("\n".join([
            line("2026-12-18T21:00:00+00:00", 9000),
            line("2026-12-18T21:00:00+00:00", 9000),            # repeat of an unchanged reading
            line("2026-12-18T23:50:00+00:00", 9500),
            line("2026-12-19T00:10:00+00:00", 40),               # after local midnight: next day
            line("2026-12-19T07:40:00+00:00", 253),
            json.dumps({"app": "com.whatsapp", "text": "moprox.steps in a message body"}),
            line("2026-12-19T08:00:00+00:00", 999, app="moprox.ha-probe"),
        ]) + "\n")
        got, bad = steps.read_new(src, set())
        assert bad == 0 and [s["steps"] for s in got] == [9000, 9500, 40, 253]
        rows = steps.daily(got, "2026-12-19")
        assert [(r["date"], r["steps"], r["n"], r["partial"]) for r in rows] == [
            ("2026-12-18", 9500, 2, False), ("2026-12-19", 253, 2, True)]
        again, _ = steps.read_new(src, {steps.key(s["last_updated"]) for s in got})
        assert again == []


def bad_line(app="moprox.steps"):
    """An APP line the parser cannot read: `text` is not JSON (a truncated mirror write)."""
    return json.dumps({"ts": "2026-12-20T09:00:00+00:00", "app": app, "text": "<<truncated"})


def reports(src, seen=None):
    """(rows, bad, the errlog lines read_new emitted) — one report per run, or none."""
    import contextlib, io
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        got, bad = steps.read_new(src, set() if seen is None else seen)
    return got, bad, buf.getvalue().splitlines()


def test_bad_lines_report_once():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "notif.jsonl"
        src.write_text("\n".join([bad_line()] * 4 + [line("2026-12-20T10:00:00+00:00", 10)]) + "\n")
        got, bad, out = reports(src)
        assert (bad, len(got)) == (4, 1), (bad, got)
        # ONE line for the run, not one per bad line, and the fraction is of this app's lines only
        assert len(out) == 1 and out[0].startswith("<4>") and "4 of 5" in out[0], out


def test_whole_channel_unreadable_reaches_err():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "notif.jsonl"
        src.write_text("\n".join(
            [bad_line()] * 3
            # neither of these is a record of this loop, and neither may dilute the denominator:
            + [json.dumps({"app": "com.whatsapp", "text": "moprox.steps in a message body"})]
            + [line("2026-12-20T10:00:00+00:00", 10, app="moprox.ha-probe")]) + "\n")
        got, bad, out = reports(src)
        assert (bad, got) == (3, []), (bad, got)
        assert len(out) == 1 and out[0].startswith("<3>") and "ALL 3 of 3" in out[0], out


def test_clean_file_says_nothing():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "notif.jsonl"
        src.write_text(line("2026-12-20T10:00:00+00:00", 10) + "\n")
        assert reports(src)[2] == []


def test_bst_day_boundary():
    # 23:30 UTC in July is 00:30 BST: the reading belongs to the next London day.
    s = {"last_updated": "2026-07-01T23:30:00+00:00", "steps": 10, "distance": None,
         "distance_unit": None, "floors_ascended": None}
    assert steps.daily([s], "2026-12-19")[0]["date"] == "2026-07-02"


def test_backfill():
    import datetime as dt
    ts = lambda iso: dt.datetime.fromisoformat(iso).timestamp()
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "bf.jsonl"
        rows = [
            {"kind": "meta"},
            {"kind": "state", "entity": "sensor.mophone_distance", "state": "800", "last_updated_ts": ts("2026-12-18T09:59:59.5+00:00")},
            {"kind": "state", "entity": "sensor.mophone_steps", "state": "1000", "last_updated_ts": ts("2026-12-18T10:00:00+00:00")},
            {"kind": "state", "entity": "sensor.mophone_steps", "state": "unavailable", "last_updated_ts": ts("2026-12-18T11:00:00+00:00")},
            {"kind": "statistics", "entity": "sensor.mophone_steps", "start_ts": ts("2026-11-01T20:00:00+00:00"), "state": 7000, "sum": 1},
            {"kind": "statistics", "entity": "sensor.mophone_steps", "start_ts": ts("2026-11-01T21:00:00+00:00"), "state": 7400, "sum": 2},
            {"kind": "statistics", "entity": "sensor.mophone_steps", "start_ts": ts("2026-12-18T21:00:00+00:00"), "state": 1200, "sum": 3},
            {"kind": "done"},
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        seen = set()
        new, stats = steps.read_backfill(p, seen)
        assert [(s["steps"], s["distance"], s["origin"]) for s in new] == [(1000, 800.0, "ha-recorder")]
        assert steps.read_backfill(p, seen)[0] == []          # idempotent
        rows = steps.daily(new, "2026-12-19", stats)
        got = [(r["date"], r["steps"], r["basis"]) for r in rows]
        # 11-01 from hourly stats; 12-18 has a raw reading, which wins over HA's aggregate
        assert got == [("2026-11-01", 7400, "ha-hourly"), ("2026-12-18", 1000, "samples")], got


def test_repeats_are_not_reports():
    s = lambda iso, n: {"last_updated": iso, "steps": n, "distance": None, "distance_unit": None,
                        "floors_ascended": None}
    rows = steps.daily([s("2026-12-11T22:00:00+00:00", 14831),
                        s("2026-12-12T10:00:00+00:00", 14831),   # HA restart replays the value
                        s("2026-12-13T09:00:00+00:00", 300)], "2026-12-20")
    assert [(r["date"], r["steps"]) for r in rows] == [("2026-12-11", 14831), ("2026-12-13", 300)]


def test_early_stop_is_partial():
    st = lambda iso, n: {"table": "statistics", "entity": steps.STEPS, "start": iso, "state": n, "sum": 0}
    rows = steps.daily([], "2026-12-21", [st("2026-10-14T16:00:00+00:00", 10730),
                                          st("2026-10-24T07:00:00+00:00", 382)])
    assert [(r["date"], r["steps"], r["last_report"], r["partial"]) for r in rows] == [
        ("2026-10-14", 10730, "17:00", False), ("2026-10-24", 382, "08:00", True)], rows
    # a day whose only report is the post-midnight 0 must not read as a complete zero day
    s = {"last_updated": "2026-12-20T05:38:00+00:00", "steps": 0, "distance": None,
         "distance_unit": None, "floors_ascended": None}
    r = steps.daily([s], "2026-12-21")[0]
    assert (r["steps"], r["last_report"], r["partial"]) == (0, "05:38", True), r


def test_statistics_row_carries_companions():
    st = lambda e, iso, n: {"table": "statistics", "entity": e, "start": iso, "state": n, "sum": 0}
    D, U = "sensor.mophone_distance", "sensor.mophone_floors_ascended"
    # three hourly periods; 14:00 wins on steps, so its companions are the ones to carry
    rows = steps.daily([], "2026-12-21", [
        st(steps.STEPS, "2026-11-05T09:00:00+00:00", 1000), st(D, "2026-11-05T09:00:00+00:00", 700),
        st(U, "2026-11-05T09:00:00+00:00", 2),
        st(steps.STEPS, "2026-11-05T14:00:00+00:00", 9000), st(D, "2026-11-05T14:00:00+00:00", 6100),
        st(U, "2026-11-05T14:00:00+00:00", 11),
        st(steps.STEPS, "2026-11-05T19:00:00+00:00", 4000), st(D, "2026-11-05T19:00:00+00:00", 2900),
        st(U, "2026-11-05T19:00:00+00:00", 5)])
    r = rows[0]
    assert (r["steps"], r["distance"], r["distance_unit"], r["floors_ascended"]) == (
        9000, 6100.0, "m", 11.0), r
    # a snapshot with no companion period must leave both unset and claim no unit
    r = steps.daily([], "2026-12-21", [st(steps.STEPS, "2026-11-07T10:00:00+00:00", 500),
                                       st(steps.STEPS, "2026-11-07T15:00:00+00:00", 2500)])[0]
    assert (r["distance"], r["distance_unit"], r["floors_ascended"]) == (None, None, None), r


if __name__ == "__main__":
    test_read_and_daily(); test_bad_lines_report_once(); test_whole_channel_unreadable_reaches_err()
    test_clean_file_says_nothing(); test_bst_day_boundary(); test_backfill()
    test_repeats_are_not_reports(); test_early_stop_is_partial()
    test_statistics_row_carries_companions(); print("ok")
