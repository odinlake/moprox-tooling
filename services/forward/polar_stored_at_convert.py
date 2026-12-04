#!/usr/bin/env python3
"""ONE-OFF (issue i-20261204-150959, run 2026-12-04): rewrite the naive `stored_at` values in
private-data/polar/incoming as UTC with an explicit offset. Kept for audit, not scheduled.

Until 2026-12-04 polar_fetch.store_raw wrote `time.strftime("%Y-%m-%dT%H:%M:%S")`: the host's local
clock (claude-dev, Europe/London) with no offset. Each such value is read here as Europe/London,
NAMED EXPLICITLY (never the host's zone: the host is moving to Sweden), converted to UTC and written
as `isoformat(timespec="seconds")`. A value that already has an offset is skipped, so a second run
changes nothing. A file without the field is left without it.

Each file is one long line ending `,"stored_at":"<19 chars>"}`; the edit is textual on that tail so
no other byte moves, and is checked by parsing old and new and comparing everything else.
Written via a temp file + os.replace, mode 0644, mtime restored.

    polar_stored_at_convert.py <incoming dir>            # dry run: counts only
    polar_stored_at_convert.py <incoming dir> --write
"""
import json, os, re, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

WAS = ZoneInfo("Europe/London")
TAIL = re.compile(r',"stored_at":"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)"\}$')


def convert(naive):
    dt = datetime.strptime(naive, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=WAS, fold=0)
    # A local time inside the autumn fold or the spring gap has no single UTC instant: refuse.
    assert dt.utcoffset() == dt.replace(fold=1).utcoffset(), f"ambiguous local time {naive}"
    utc = dt.astimezone(timezone.utc)
    assert utc.astimezone(WAS).replace(tzinfo=None) == dt.replace(tzinfo=None), f"nonexistent {naive}"
    return utc.isoformat(timespec="seconds")


def main():
    incoming, write = Path(sys.argv[1]), "--write" in sys.argv[2:]
    moved = {}       # seconds shifted -> count
    absent = aware = 0
    for p in sorted(incoming.glob("exercise_*.json")):
        old = p.read_text()
        if old.count('"stored_at"') == 0:
            assert "stored_at" not in json.loads(old)
            absent += 1; continue
        assert old.count('"stored_at":') == 1, f"{p.name}: more than one stored_at"
        m = TAIL.search(old)
        if not m:
            v = json.loads(old)["stored_at"]
            assert datetime.fromisoformat(v).utcoffset() is not None, f"{p.name}: unexpected {v!r}"
            aware += 1; continue
        new_v = convert(m.group(1))
        new = old[:m.start()] + ',"stored_at":"%s"}' % new_v
        a, b = json.loads(old), json.loads(new)
        assert a.pop("stored_at") == m.group(1) and b.pop("stored_at") == new_v and a == b, p.name
        assert list(json.loads(new))[-1] == "stored_at"
        shift = int((datetime.fromisoformat(m.group(1) + "+00:00")
                     - datetime.fromisoformat(new_v)).total_seconds())
        moved[shift] = moved.get(shift, 0) + 1
        if write:
            st = p.stat()
            fd, tmp = tempfile.mkstemp(dir=str(incoming), prefix="." + p.name + ".", suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as f:
                    f.write(new)
                os.chmod(tmp, 0o644)
                os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
                os.replace(tmp, p)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
    print(f"{'converted' if write else 'would convert'} {sum(moved.values())} "
          f"(seconds moved back -> files: {dict(sorted(moved.items()))}); "
          f"already aware {aware}; no field {absent}")


if __name__ == "__main__":
    main()
