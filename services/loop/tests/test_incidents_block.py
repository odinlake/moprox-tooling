#!/usr/bin/env python3
"""The incident block must carry each row's triage verdict, and must not assert the queue is untriaged.

    python3 services/loop/tests/test_incidents_block.py

The block read six of the API row's nineteen fields and then said "nobody has triaged them" — true
when it landed 2026-08-14, false from 2026-10-28 when incident_triage.py began recording a verdict
per key (moprox-memory/incident-block-drops-the-verdict). An ack does not hold on a lane that
re-breaches hourly: the row comes back with `acked` false, `acked_at` set and `recurred_after_ack`
true, and logview's scorer adds 2 for that recurrence, so the promoted rows are exactly the
dispositioned ones.

Two acked rows, not one, so a rendered verdict cannot be one row's accident; one untriaged row as
the control, because the mark must distinguish rather than decorate. The counts in the closing
sentence are checked both ways round: a queue where nothing is acked must still read correctly.
"""
import json
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
import loop

NOW = 1796500000.0                      # fixed: the rendered ages are part of what is asserted
ACKED_H, OLD_D = 4.3, 3.0
ROWS = [
    {"score": 13, "host": "claude-dev", "unit": "lane-polar", "kind": "lane-stale", "count": 105,
     "age_hours": 0.1, "ack_verdict": "noise", "acked": False, "recurred_after_ack": True,
     "acked_at": int((NOW - ACKED_H * 3600) * 1e6)},
    {"score": 11, "host": "monitoring", "unit": "logscan-x.service", "kind": "log-errors",
     "count": 7, "age_hours": 60.0, "ack_verdict": "fixed", "acked": True,
     "recurred_after_ack": False, "acked_at": int((NOW - OLD_D * 86400) * 1e6)},
    {"score": 11, "host": "claude-dev", "unit": "lane-statements-amex", "kind": "lane-stale",
     "count": 171, "age_hours": 0.2, "ack_verdict": "", "acked": False,
     "recurred_after_ack": False, "acked_at": 0},
]


class Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def render(rows):
    with mock.patch("time.time", return_value=NOW), \
         mock.patch("urllib.request.urlopen", return_value=Resp({"incidents": rows})):
        return loop.open_incidents()


bad = []


def check(label, ok, got=""):
    print("%-58s %s %s" % (label, "ok" if ok else "FAIL", got))
    if not ok:
        bad.append(label)


b = render(ROWS)
check("L1  the acked lane's verdict is named", 'triaged "noise"' in b)
check("L1b and its age, from acked_at's microseconds", "%.0f h ago, recurred since" % ACKED_H in b,
      "%.0f h" % ACKED_H)
check("L2  the second verdict is named too", 'triaged "fixed"' in b)
check("L2b an ack that has NOT recurred says so", b.count("recurred since") == 1,
      b.count("recurred since"))
check("L2c a >48 h ack renders in days", "%.0f d ago" % OLD_D in b)
check("L3  the untriaged row carries no mark",
      [ln for ln in b.splitlines() if "statements-amex" in ln][0].count("triaged") == 0)
check("L4  the blanket negative is gone", "nobody has triaged them" not in b)
check("L4b the closing sentence counts the dispositioned rows", "2 of 3 carry a verdict" in b)
# ANTI-VACUITY: the fields the old block did read must still be there, or L1-L4 pass on a stub
check("L5  the rendered row is otherwise unchanged",
      "- [13] claude-dev/lane-polar (lane-stale) x105, last 0 h ago" in b)
check("L5b and the 48 h age boundary still switches to days", "last 2 d ago" in b)

# A queue nobody has touched must not claim anybody did — the count sentence both ways round
c = render([dict(ROWS[2])])
check("L6  an untriaged queue says nobody has looked", "nobody has looked at any of these yet" in c)
check("L6b and names no verdict", "triaged" not in c)

print("\n%s" % ("FAIL: " + "; ".join(bad) if bad else "PASS"))
sys.exit(1 if bad else 0)
