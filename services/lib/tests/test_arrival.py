#!/usr/bin/env python3
"""arrival.stored_at(): a new record gets a UTC arrival stamp; a rewrite never moves or invents one."""
import json, os, sys, tempfile, time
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

    # "Never host-local" is the whole convention, and the two ways of breaking it --
    # `datetime.now().astimezone()`, and a naive `now()` with "+00:00" appended -- are invisible to
    # every assertion above, because they are all taken in the host's own zone and this host is
    # UTC+0. claude-dev is Europe/London, which is UTC+0 every winter, so the suite would go on
    # accepting both until a summer or a move. The household is relocating to Europe/Stockholm,
    # which is UTC+1 today. So force a zone the host is not in, and check the stamp against a real
    # clock as well as against the format: a mislabelled naive stamp has the right shape and the
    # wrong instant, and only the clock comparison can tell.
    os.environ["TZ"] = "Europe/Stockholm"; time.tzset()
    try:
        got = arrival.stored_at(d / "5.json")                # does not exist: a first arrival
        assert got.endswith("+00:00") and len(got) == 25, got
        skew = abs(datetime.fromisoformat(got).timestamp() - time.time())
        assert skew <= 120, (got, skew)                      # the instant, not just the offset
    finally:
        os.environ.pop("TZ", None); time.tzset()
print("ok")
