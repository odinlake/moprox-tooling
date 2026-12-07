#!/usr/bin/env python3
"""The queue runner's gates, with no agent and no board.

    python3 services/queue/tests/test_queue.py
"""
import json, os, sys, tempfile, time
from pathlib import Path
tmp = Path(tempfile.mkdtemp(prefix="queue-"))
os.environ["QUEUE_STATE_DIR"] = str(tmp)
os.environ["QUEUE_LOCAL_CONF"] = str(tmp / "local.json")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import queue_run as q

c = q.conf("planner")
assert q.model_flags(c) == ["--model", c["model"], "--effort", c["effort"]]
assert q.model_flags({"model": "", "effort": ""}) == []          # empty = the CLI default
(tmp / "local.json").write_text(json.dumps({"planner": {"model": "next-best", "effort": ""}}))
assert q.model_flags(q.conf("planner")) == ["--model", "next-best"]   # a host override, no commit
(tmp / "local.json").unlink()

now, H = 1_000_000.0, 3600
item = lambda id, upd="u1", urgent=False: {"id": id, "updated": upd, "urgent": urgent}
due = lambda items, st: q.planner_due(items, st, c, now)
assert due([item("a")], {"runs": [], "seen": {}})[0]                      # new item, never run
assert not due([item("a")], {"runs": [now - H], "seen": {}})[0]           # inside the gap
assert due([item("a", urgent=True)], {"runs": [now - H], "seen": {}})[0]  # urgent jumps the gap
assert not due([item("a", urgent=True)], {"runs": [now - 60], "seen": {}})[0]
many = [now - (i + 1) * 7 * H / 4 for i in range(3)]
assert not due([item("a")], {"runs": many, "seen": {}})[0]                # daily cap
assert due([item("a", urgent=True)], {"runs": many, "seen": {}})[0]       # urgent has its own cap
# an item the planner kept is not re-read until it changes, or a day passes
assert not due([item("a")], {"runs": [now - 8 * H], "seen": {"a": "u1"}})[0]
assert due([item("a", "u2")], {"runs": [now - 8 * H], "seen": {"a": "u1"}})[0]
assert due([item("a")], {"runs": [now - 25 * H], "seen": {"a": "u1"}})[0]
assert not due([item("a", urgent=True)], {"runs": [now - 2 * H], "seen": {"a": "u1"}})[0]  # urgent, already seen

# Gates that are a multiple of the timer period compare minute SLOTS: two runs of the same slot,
# each anywhere in its minute, are exactly the gate apart. Counted over the whole 60x60 grid, and
# one slot short must refuse over the whole grid too (a deleted gate also clears 3600).
base = 1_000_020 // 60 * 60
def grid(st_of, at=base, cc=c, urgent=False):
    return sum(q.planner_due([item("a", urgent=urgent)], st_of(a), cc, at + b)[0]
               for a in range(60) for b in range(60))
gap = int(c["min_gap_h"] * H)
assert grid(lambda a: {"runs": [base - gap + a], "seen": {}}) == 3600          # min_gap_h, on the slot
assert grid(lambda a: {"runs": [base - gap + 60 + a], "seen": {}}) == 0        # one minute short
cap = lambda a, edge: {"runs": [base - edge + a] + [base - 8 * H * k for k in (1, 2)], "seen": {}}
assert c["max_runs_per_day"] == 3 and gap <= 8 * H
assert grid(lambda a: cap(a, q.DAY)) == 3600                                   # day window, on the slot
assert grid(lambda a: cap(a, q.DAY - 60)) == 0                                 # still three in 24 h
# urgent_min_gap_h is shorter than the period, so the only pairs that reach it are off-grid ones
# (a Persistent=true catch-up, a --force run). It is a whole number of minutes, so it compares slots
# too: on raw seconds the jitter difference held an urgent item for 1770 of these 3600.
assert grid(lambda a: {"runs": [base - 1800 + a], "seen": {}}, urgent=True) == 3600
assert grid(lambda a: {"runs": [base - 1800 + 60 + a], "seen": {}}, urgent=True) == 0

# dev: two failures or stale days go back to the planner, never anywhere else
from datetime import datetime, timezone
iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
t = time.time()
rows = [{"id": "fresh", "owner": "dev", "owner_since": iso(t - 3600)},
        {"id": "stale", "owner": "dev", "owner_since": iso(t - 6 * 86400)},
        {"id": "failed", "owner": "dev", "owner_since": iso(t - 3600)},
        {"id": "his", "owner": "operator"}]
q.board = lambda: rows
sent = []
q.write = lambda **f: sent.append(f) or {"issue": f}
q.save("dev", {"runs": [t] * 99, "attempts": {"failed": 2, "gone": 1}})   # run cap hit: no agent
assert q.run_dev(q.conf("dev"), False, False) == 0
assert sorted(f["id"] for f in sent) == ["failed", "stale"] and all(f["owner"] == "planner" for f in sent)
assert q.load("dev")["attempts"] == {}
# dev's day window is slot-quantised too: 16 runs, the oldest exactly 24 h of slots ago, clear the
# cap whichever second of the minute either run landed in; one minute younger and all 3600 refuse.
import io, contextlib
dc = q.conf("dev")
def dev_grid(edge):
    n = 0
    for a in range(60):
        for b in range(60):
            q.time.time = lambda b=b: base + b
            q.save("dev", {"runs": [base - edge + a] + [base - 1800 * k for k in range(1, dc["max_runs_per_day"])],
                           "attempts": {}})
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert q.run_dev(dc, True, False) == 0
            n += "would work fresh" in out.getvalue()
            assert ("would work" in out.getvalue()) != ("runs in 24 h" in out.getvalue())
    return n
real_time = q.time.time
rows[:] = [{"id": "fresh", "owner": "dev", "owner_since": iso(base - 3600)}]
try:
    assert dev_grid(q.DAY) == 3600
    assert dev_grid(q.DAY - 60) == 0
finally:
    q.time.time = real_time
print("ok: queue gates")
