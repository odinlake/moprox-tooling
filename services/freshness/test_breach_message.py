#!/usr/bin/env python3
"""breach_message(): a breach record is at most RECORD_MAX chars and says where the whole note is.

    python3 services/freshness/test_breach_message.py

logview serves at most 8000 chars of any row, and the ultrahuman lane's note alone is past that, so
its record lost its tail on every logview surface with nothing saying where the rest was
(i-20261206-151937). The record is now bounded where it is built. What must hold: every shipped
lane's record fits; a note that fits is emitted exactly as before; a note that does not is cut on
whitespace, never the detail, and ends with a marker whose counts are true.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check

results = []


def case(name, got, want):
    ok = got == want
    results.append(ok)
    print(("ok   " if ok else "FAIL ") + f"{name}: got {got!r} want {want!r}")


MARK = re.compile(r' …\[note cut: (\d+) of (\d+) chars; whole note: moprox-tooling '
                  r'services/freshness/lanes\.json, lane "([^"]+)"\]$')
DETAIL = ("newest record is 99.9 h old (limit 44 h), at 2026-11-20T21:01:32+00:00 " * 6)[:400]
MAX = check.RECORD_MAX

case("RECORD_MAX stays under logview's 8000", MAX < 8000, True)
# The other side of that bound, and the reason it is a pair: slack under the transport is note text
# logview would have served and this emitter discards instead. At the 6000 this shipped with, the
# ultrahuman record carried 2003 FEWER note chars than the unbounded record logview truncated.
case("RECORD_MAX wastes little of that 8000", 8000 - MAX <= 200, True)

lanes = json.loads(check.LANES.read_text())
lanes = lanes["lanes"] if isinstance(lanes, dict) else lanes
case("lanes.json has lanes with notes", sum(1 for l in lanes if l.get("note")) > 0, True)

cut_lanes = []
for l in lanes:
    msg = check.breach_message(l, DETAIL)
    head = f"lane {l['name']} STALE: {DETAIL}"
    note = l.get("note")
    case(f"{l['name']}: fits", len(msg) <= MAX, True)
    case(f"{l['name']}: leads with the whole detail", msg.startswith(head), True)
    if not note:
        case(f"{l['name']}: no note, bare detail line", msg, head)
    elif len(head) + 3 + len(note) <= MAX:
        case(f"{l['name']}: note fits, record unchanged", msg == f"{head} | {note}", True)
    else:
        cut_lanes.append(l["name"])
        m = MARK.search(msg)
        case(f"{l['name']}: ends with the marker", bool(m), True)
        if m:
            shown, total, name = int(m.group(1)), int(m.group(2)), m.group(3)
            body = msg[len(head) + 3:m.start()]
            case(f"{l['name']}: marker total is len(note)", total, len(note))
            case(f"{l['name']}: marker names the lane", name, l["name"])
            case(f"{l['name']}: marker shown is the note text shown", shown, len(body))
            case(f"{l['name']}: what is shown is the note's head", note.startswith(body), True)
            case(f"{l['name']}: cut on whitespace", note[len(body)].isspace(), True)
            case(f"{l['name']}: cut uses the room (within one word of the bound)",
                 len(msg) > MAX - 60, True)
case("ultrahuman is cut", "ultrahuman" in cut_lanes, True)

# --- synthetic: exact boundary, no note, no whitespace, a detail that fills the record
head = "lane t STALE: d"
fit = "x" * (MAX - len(head) - 3)
case("exactly RECORD_MAX is unchanged", check.breach_message({"name": "t", "note": fit}, "d"),
     f"{head} | {fit}")
over = check.breach_message({"name": "t", "note": fit + "x"}, "d")
case("one char over, no whitespace: hard cut, fits", (len(over) <= MAX, bool(MARK.search(over))),
     (True, True))
case("one char over: within the widest marker of the bound", len(over) >= MAX - 4, True)
words = check.breach_message({"name": "t", "note": "word " * 2000}, "d")
m = MARK.search(words)
case("words: fits and ends on a whole word",
     (len(words) <= MAX, words[:m.start()].endswith("word"), int(m.group(2))), (True, True, 10000))
case("no note key: bare detail", check.breach_message({"name": "t"}, "d"), head)
case("empty note: bare detail", check.breach_message({"name": "t", "note": ""}, "d"), head)
huge = "D" * (MAX + 500)
got = check.breach_message({"name": "t", "note": "n" * 9000}, huge)
m = MARK.search(got)
case("a detail past the bound is never cut; the note gives way entirely",
     (got.startswith(f"lane t STALE: {huge} …[note cut: 0 of 9000"), bool(m)), (True, True))
case("a short note after a huge detail is still pointed at, not dropped silently",
     bool(MARK.search(check.breach_message({"name": "t", "note": "short"}, huge))), True)

print(f"{sum(results)}/{len(results)} ok")
sys.exit(0 if all(results) else 1)
