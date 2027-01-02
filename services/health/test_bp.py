"""bp.py: sys/dia paired within PAIR_S; an unchanged pair (HA restart replay) is not a reading."""
import json, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bp

S, D = "sensor.mophone_blood_pressure_systolic", "sensor.mophone_blood_pressure_diastolic"


def line(ent, v, lu):
    return json.dumps({"ts": lu, "app": "moprox.bp", "title": ent, "text": json.dumps(
        {"entity": ent, "state": str(v), "last_updated": lu, "attributes": {"unit_of_measurement": "mmHg"}})})


def test_pairs_and_replays():
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "n.jsonl"
        src.write_text("\n".join([
            line(S, 128, "2026-12-20T06:01:00+00:00"), line(D, 82, "2026-12-20T06:01:01+00:00"),
            line(S, 128, "2026-12-20T06:01:00+00:00"),                   # duplicate line
            line(S, 128, "2026-12-20T09:00:00+00:00"), line(D, 82, "2026-12-20T09:00:00+00:00"),  # replay
            line(S, 121, "2026-12-20T19:30:00+00:00"), line(D, 82, "2026-12-20T19:30:00+00:00"),  # dia equal
            json.dumps({"app": "com.whatsapp", "text": "moprox.bp"}),
        ]) + "\n")
        got = bp.read_new(src, set())
        assert len(got) == 6
        r = bp.readings(got)
        assert [(x["systolic"], x["diastolic"], x["unit"]) for x in r] == [(128, 82, "mmHg"), (121, 82, "mmHg")], r


def test_bad_lines_report_once_and_all_bad_is_err():
    import contextlib, io

    def run(text):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "n.jsonl"
            src.write_text(text)
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                got = bp.read_new(src, set())
            return got, buf.getvalue().splitlines()

    bad = json.dumps({"ts": "2026-12-20T09:00:00+00:00", "app": "moprox.bp", "text": "<<truncated"})
    got, out = run("\n".join([bad] * 4 + [line(S, 128, "2026-12-20T10:00:00+00:00")]) + "\n")
    # ONE line for the run, not one per bad line, and the fraction is of this app's lines only
    assert len(got) == 1 and len(out) == 1 and out[0].startswith("<4>") and "4 of 5" in out[0], out
    # a notification that merely quotes the app id is not a record of this loop, so 3 of 3 is ALL
    got, out = run("\n".join([bad] * 3 + [json.dumps({"app": "com.whatsapp", "text": "moprox.bp"})]) + "\n")
    assert got == [] and len(out) == 1 and out[0].startswith("<3>") and "ALL 3 of 3" in out[0], out
    assert run(line(S, 128, "2026-12-20T10:00:00+00:00") + "\n")[1] == []


if __name__ == "__main__":
    test_pairs_and_replays(); test_bad_lines_report_once_and_all_bad_is_err(); print("ok")
