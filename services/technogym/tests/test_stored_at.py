#!/usr/bin/env python3
"""stored_at(): a new record gets a UTC arrival stamp; a rewrite never moves or invents one."""
import json, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import technogym_fetch as tf

with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    now = datetime(2026, 12, 4, 14, 40, 5, 123456, tzinfo=timezone.utc)
    # new record: stamped, UTC, explicit offset, whole seconds
    assert tf.stored_at(d / "1.json", now) == "2026-12-04T14:40:05+00:00"
    got = tf.stored_at(d / "1.json")
    assert datetime.fromisoformat(got).utcoffset().total_seconds() == 0, got
    # rewrite of a stamped record: the first arrival is carried over
    (d / "2.json").write_text(json.dumps({"idCr": 2, "stored_at": "2026-11-05T02:46:16+00:00"}))
    assert tf.stored_at(d / "2.json", now) == "2026-11-05T02:46:16+00:00"
    # rewrite of a pre-field record: stays unstamped, not dated to the rewrite
    (d / "3.json").write_text(json.dumps({"idCr": 3}))
    assert tf.stored_at(d / "3.json", now) is None
    # unreadable old copy: no guess
    (d / "4.json").write_text("{trunc")
    assert tf.stored_at(d / "4.json", now) is None
    # compact_record itself stays a pure function of the API payload
    assert set(tf.compact_record({"idCr": 9, "startedOn": "x"}, [])) == \
        {"idCr", "startedOn", "facilityId", "sport", "activities"}
print("ok")
