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
        again, _ = steps.read_new(src, {s["last_updated"] for s in got})
        assert again == []


def test_bst_day_boundary():
    # 23:30 UTC in July is 00:30 BST: the reading belongs to the next London day.
    s = {"last_updated": "2026-07-01T23:30:00+00:00", "steps": 10, "distance": None,
         "distance_unit": None, "floors_ascended": None}
    assert steps.daily([s], "2026-12-19")[0]["date"] == "2026-07-02"


if __name__ == "__main__":
    test_read_and_daily(); test_bst_day_boundary(); print("ok")
