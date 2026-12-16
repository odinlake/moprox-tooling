#!/usr/bin/env python3
"""The issue block must carry each open issue's latest note, and say that body and note are clipped.

    python3 services/loop/tests/test_issues_block.py

Until 2026-12-15 open_issues() rendered title, next_step and a 400-char head of the body, and never
the `note` field (i-20261215-160831). On this board the note is where the current state lives
("KEEP. Waiting for ...", "Landed as ..."), so burndown saw the original framing and none of the
decisions since. The API serves the LATEST event's note whole, and notes open with the verdict, so
the block takes the note's head, not its tail.
"""
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
import loop

LONG = "KEEP. Waiting for the release. " + "x" * 900
ROWS = [
    {"id": "i-1", "owner": "dev", "title": "first", "body": "the original framing",
     "note": "DONE on this issue's stated terms.", "by": "planner"},
    {"id": "i-2", "owner": "planner", "title": "second", "body": "b" * 1000,
     "note": LONG, "by": ""},
    {"id": "i-3", "owner": "dev", "title": "third", "body": "no note here", "note": "", "by": "x"},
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
    with mock.patch("urllib.request.urlopen", return_value=Resp({"issues": rows})):
        return loop.open_issues()


bad = []


def check(label, ok, got=""):
    print("%-58s %s %s" % (label, "ok" if ok else "FAIL", got))
    if not ok:
        bad.append(label)


b = render(ROWS)
lines = b.splitlines()
check("N1  a note shows, with its author",
      "    latest note (by planner): DONE on this issue's stated terms." in lines)
n2 = [ln for ln in lines if ln.startswith("    latest note: KEEP.")]
check("N2  an empty `by` leaves the (by ...) out", len(n2) == 1)
check("N2b a note over 600 chars is cut to 600, head kept",
      bool(n2) and len(n2[0]) == len("    latest note: ") + 600 and n2[0].endswith("…"),
      len(n2[0]) if n2 else "")
i3 = b.split("[i-3]")[1]
check("N3  an issue with no note has no note line", "latest note" not in i3)
check("N4  the closing sentence is there",
      "Body and note above are shown only in part (the first 400 and 600 characters)" in b
      and "get_issue(id) serves both in full" in b)
# ANTI-VACUITY: the fields the old block read must still be there
check("N5  the body is still a 400-char head",
      "    " + "b" * 399 + "…" in lines)
check("N5b the ownership text is unchanged",
      "An issue with owner=operator is NOT yours to close" in b)

check("N6  the empty-board text is unchanged", render([]) ==
      "\n\nOPEN ISSUES: none on the board. That is a real answer, not a missing one: "
      "the board was read and it is empty. Work from your ledger, from the incident "
      "queue, or from the findings block below.")
with mock.patch("urllib.request.urlopen", side_effect=OSError("down")), \
     mock.patch.object(loop, "err", lambda *a, **k: None):
    u = loop.open_issues()
check("N7  the unreadable-board text is unchanged", u ==
      "\n\nOPEN ISSUES: UNAVAILABLE this cycle. The board could not be read "
      "(OSError: down). This is not a statement that the "
      "board is empty; treat it as unknown and work from your ledger instead.")

print("\n%s" % ("FAIL: " + "; ".join(bad) if bad else "PASS"))
sys.exit(1 if bad else 0)
