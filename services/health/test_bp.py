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


if __name__ == "__main__":
    test_pairs_and_replays(); print("ok")
