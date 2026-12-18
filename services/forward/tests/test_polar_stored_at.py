#!/usr/bin/env python3
"""polar_fetch.store_raw(): `stored_at` is the first arrival, UTC with +00:00, and a re-store of
the same exercise keeps it. Also: it is the same function technogym_fetch calls."""
import json, sys, tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "technogym"))

# Neither test sends or formats a Telegram message, but `import tg` (reached through market_alert /
# polar_fetch) imports telegramify_markdown at top level, and claude-loop deliberately lacks it. Stub
# it ONLY when absent, so this test runs there; where it is installed the real module is used. An
# absent install on claude-dev is caught by polar-fetch.timer / market-alert.timer, not by this test.
import importlib.util as _ilu, types as _types
if _ilu.find_spec("telegramify_markdown") is None:
    sys.modules["telegramify_markdown"] = _types.ModuleType("telegramify_markdown")
import polar_fetch as pf
import arrival

with tempfile.TemporaryDirectory() as d:
    pf.INCOMING = Path(d)
    ex = {"id": "TESTex01", "upload_time": "2026-12-04T15:00:00Z", "samples": []}
    pf.store_raw(ex, [100, 101])
    dest = Path(d) / "exercise_TESTex01.json"
    text = dest.read_text()
    rec = json.loads(text)
    first = rec["stored_at"]
    assert list(rec)[-1] == "stored_at" and text.endswith('"stored_at":"%s"}' % first), text[-60:]
    dt = datetime.fromisoformat(first)
    assert dt.utcoffset() is not None and dt.utcoffset().total_seconds() == 0, first
    assert first.endswith("+00:00") and len(first) == 25, first

    # a re-store (the retry path) must not move the arrival, whatever the clock says now
    rec["stored_at"] = "2026-09-07T12:05:00+00:00"
    dest.write_text(json.dumps(rec, separators=(",", ":")))
    pf.store_raw(dict(ex, extra=1), [100, 101, 102])
    rec2 = json.loads(dest.read_text())
    assert rec2["stored_at"] == "2026-09-07T12:05:00+00:00", rec2["stored_at"]
    assert rec2["summary"]["extra"] == 1 and rec2["hr"] == [100, 101, 102]   # the rest IS replaced

    # a record that predates the field stays without one when re-stored
    del rec["stored_at"]
    dest.write_text(json.dumps(rec, separators=(",", ":")))
    pf.store_raw(ex, [100])
    assert "stored_at" not in json.loads(dest.read_text())

    assert dest.stat().st_mode & 0o777 == 0o644
    assert [p.name for p in Path(d).iterdir()] == [dest.name]            # no temp debris

assert pf.stored_at is arrival.stored_at
import technogym_fetch as tf
assert tf.stored_at is arrival.stored_at
print("ok")
