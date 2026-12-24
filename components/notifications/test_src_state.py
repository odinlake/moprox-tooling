#!/usr/bin/env python3
"""ingest.src_state(): the notification slice is told apart from the estate data sharing the mirror.

    python3 components/notifications/test_src_state.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ingest

results = []


def case(name, got, want):
    results.append(got == want)
    print(("ok   " if got == want else "FAIL ") + f"{name}: got {got!r} want {want!r}")


def row(app, age, **kw):
    ts = datetime.fromtimestamp(NOW - age, timezone.utc).isoformat()
    return json.dumps({"ts": ts, "post_time": int((NOW - age) * 1000), "app": app, **kw})


NOW = 1_798_000_000.0
ingest.time = type("T", (), {"time": staticmethod(lambda: NOW)})

with tempfile.TemporaryDirectory() as tmp:
    ingest.SRC = src = Path(tmp) / "notif.jsonl"

    def state(*lines, mtime_age=60):
        src.write_text("".join(l + "\n" for l in lines))
        os.utime(src, (NOW - mtime_age, NOW - mtime_age))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = ingest.src_state()
        return dict(f.split("=") for f in out.split())

    case("absent", ingest.src_state(),
         "src_lines=- src_bytes=- src_age_s=- notif_lines=- notif_age_s=-")

    s = state(row("com.a", 9000), row("com.b", 5000), row("com.a", 7000), "",
              row("moprox.steps", 60), row("moprox.bp", 50), row("moprox.ha-probe", 40))
    case("whole file still counted", (s["src_lines"], s["src_age_s"]), ("6", "60"))
    case("bytes are the file's", s["src_bytes"], str(src.stat().st_size))
    case("only notifications in the slice", s["notif_lines"], "3")
    case("age is the newest notification's, any order", s["notif_age_s"], "5000")

    s = state(row("moprox.steps", 60))
    case("no notification at all", (s["notif_lines"], s["notif_age_s"]), ("0", "-"))

    s = state(row("com.a", 5000), json.dumps({"app": "com.b", "ts": "null"}),
              json.dumps({"app": "com.c"}))
    case("unusable ts is counted, not fatal", (s["notif_lines"], s["notif_age_s"]), ("3", "5000"))

print(f"{sum(results)}/{len(results)} ok")
sys.exit(0 if all(results) else 1)
