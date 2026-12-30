#!/usr/bin/env python3
"""Every ingested exercise with HR reaches the strap's battery clock, whatever the coach posting
gates decide; and a short run on the clock never displaces the date's analysed row.

    python3 services/forward/tests/test_strap_clock.py
"""
import json, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# `import tg` needs telegramify_markdown, which claude-loop lacks; nothing here sends. See
# test_polar_stored_at.py.
import importlib.util as _ilu, types as _types
if _ilu.find_spec("telegramify_markdown") is None:
    sys.modules["telegramify_markdown"] = _types.ModuleType("telegramify_markdown")
import polar_fetch as pf
sh = pf.strap_health

NOW = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
OLD = "2026-12-01T00:00:00Z"
RUN, LIFT = "TREADMILL_RUNNING", "STRENGTH_TRAINING"


def ex(eid, day, sport, n, upload=NOW):
    return {"id": eid, "start_time": day + "T10:00:00", "upload_time": upload, "sport": "OTHER",
            "detailed_sport_info": sport, "duration": "PT%dS" % n,
            "samples": [{"sample_type": "0", "recording_rate": 1, "data": ",".join(["130"] * n)}]}


EXS = [ex("short-lift", "2026-12-20", LIFT, 512),              # below MIN_HR_SECONDS
       ex("backfill", "2026-12-21", LIFT, 1200, upload=OLD),   # outside FRESH_WINDOW_H
       ex("empty-run", "2026-12-22", RUN, 0),                  # no HR: not on the clock
       ex("short-run", "2026-12-23", RUN, 300),                # same date as the real run below
       ex("real-run", "2026-12-23", RUN, 3000)]

with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    pf.INCOMING, pf.SEEN = d / "incoming", d / "seen.json"
    pf.INCOMING.mkdir()
    sh.LOG, sh.BATTERY = d / "log.jsonl", d / "changes.json"
    pf.env = lambda: {"POLAR_ACCESS_TOKEN": "x"}
    by_id = {e["id"]: e for e in EXS}
    pf.api = lambda path, tok: ((200, EXS) if path == "/v3/exercises"
                                else (200, by_id[path.split("/")[-1].split("?")[0]]))
    posted = []
    pf.post_session = lambda e, hr, wb=None, strap_line="": posted.append(e["id"]) or "run"
    pf.main()

    rows = [json.loads(l) for l in sh.LOG.read_text().splitlines()]
    got = [(r["date"], r["minutes"], sh.analysed(r)) for r in rows]
    assert got == [("2026-12-20", 8.5, False), ("2026-12-21", 20.0, False),
                   ("2026-12-23", 5.0, False), ("2026-12-23", 50.0, True)], got
    assert posted == ["real-run"], posted                      # the gates still decide posting
    assert json.loads(pf.SEEN.read_text()) == sorted(by_id)
    _, hours, _ = sh.hours_since_change(rows, [{"date": "2026-12-01", "kind": "pod"}])
    assert hours == 1.4, hours

    pf.SEEN.unlink(); pf.main()                                # a replay adds nothing
    assert len(sh.LOG.read_text().splitlines()) == len(rows)

    # a failing strap still reaches coach's prompt
    line = pf.strap_check(dict(EXS[4], start_time="2026-12-24T10:00:00"),
                          [130.0] * 1500 + [0.0] * 3 + [130.0] * 1500)
    assert "STRAP HEALTH (WATCH)" in line, line
print("PASS")
