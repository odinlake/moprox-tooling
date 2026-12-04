#!/usr/bin/env python3
"""arrival.stored_at(): a new record gets a UTC arrival stamp; a rewrite never moves or invents one."""
import json, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import arrival

with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    now = datetime(2026, 12, 4, 14, 40, 5, 123456, tzinfo=timezone.utc)
    assert arrival.stored_at(d / "1.json", now) == "2026-12-04T14:40:05+00:00"
    got = arrival.stored_at(d / "1.json")
    assert got.endswith("+00:00") and len(got) == 25, got
    assert datetime.fromisoformat(got).utcoffset().total_seconds() == 0, got
    (d / "2.json").write_text(json.dumps({"stored_at": "2026-11-05T02:46:16+00:00"}))
    assert arrival.stored_at(d / "2.json", now) == "2026-11-05T02:46:16+00:00"
    (d / "3.json").write_text(json.dumps({"idCr": 3}))
    assert arrival.stored_at(d / "3.json", now) is None
    (d / "4.json").write_text("{trunc")
    assert arrival.stored_at(d / "4.json", now) is None      # reports at err, by design
print("ok")
