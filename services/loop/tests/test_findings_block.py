#!/usr/bin/env python3
"""The findings block must name every number it drops, and say that what drops does not return.

    python3 services/loop/tests/test_findings_block.py

The block is the newest 30 unanswered rows of the journal's last 200. Its header used to read
"showing 30 of 147" and its docstring called it the burndown's backlog, so 117 findings were
counted into a denominator and dropped unnamed, and the rows older than the 200-line read were not
mentioned at all. Decided 2026-12-06 (i-20261206-071101): the tail is correct, the board is the
backlog, and the block has to say so. So the selection is asserted unchanged and the wording is
asserted to carry four counts and the exit.

A 260-row journal, so the read drops 60; five answered slugs inside the window and one outside it,
so `hidden` must count only what was read. A 12-row journal as the control: no older rows, and the
header must not say "0 older".
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
import loop

FAILS = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + (f": {detail}" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def render(n_rows, led, slugless=(), factkeyed=()):
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "journals").mkdir()
        (Path(d) / "journals" / "analyst.jsonl").write_text("".join(
            json.dumps({"ts": f"T{i:03d}",
                        ("subject" if i in slugless else "fact" if i in factkeyed else "slug"):
                        f"slug-{i:03d}", "note": f"note {i}"}) + "\n"
            for i in range(n_rows)))
        old, loop.MEMORY = loop.MEMORY, Path(d)
        try:
            return loop.recent_findings(led)
        finally:
            loop.MEMORY = old


def slugs(out):
    return [ln.split()[2].rstrip(":") for ln in out.splitlines() if ln.startswith("- ")]


# 260 rows: 0..59 never read, 60..259 read. Answered: 259, 258 (accepted), 250, 100, 61 (tried),
# and 10, which is outside the read and must not be counted as hidden.
LED = {"accepted": [{"source": "memory:slug-259"}, {"source": "memory:slug-258"},
                    {"source": "issue:i-1"}],
       "tried": [{"source": "memory:slug-250"}, {"source": "memory:slug-100"},
                 {"source": "memory:slug-061"}, {"source": "memory:slug-010"}]}
out = render(260, LED)
head = next((ln for ln in out.splitlines() if ln.startswith("RECENT FINDINGS")), "")
want = [f"slug-{i:03d}" for i in range(60, 260) if i not in (259, 258, 250, 100, 61)][-30:]
check("30 rows rendered", len(slugs(out)) == 30, str(len(slugs(out))))
check("they are the newest unanswered, newest last", slugs(out) == want, str(slugs(out)))
check("header: shown and unanswered", "the newest 30 of 195 unanswered" in head, head)
check("header: rows read", "last 200 rows" in head, head)
check("header: hidden counts only what was read", "5 answered by you and hidden" in head, head)
check("header: older rows not read", "60 older rows not read" in head, head)
check("says it does not return", "does not return" in out, out[-700:])
check("says to file an issue", "file one (owner=dev or owner=planner)" in out, out[-700:])
check("still says to read the file", "READ THE FILE" in out)
check("no duration in the harness text", "week" not in out and " days" not in out)

short = render(12, {})
head = next((ln for ln in short.splitlines() if ln.startswith("RECENT FINDINGS")), "")
check("short: all 12 rendered in order", slugs(short) == [f"slug-{i:03d}" for i in range(12)])
check("short: header counts", "the newest 12 of 12 unanswered in the journal's last 12 rows; "
      "0 answered by you and hidden" in head, head)
check("short: no '0 older'", "0 older" not in head and "no older rows" in head, head)

# A row keyed `fact` instead of `slug` (one live row, 2026-10-18) is read as its slug, the way
# reconcile.canon() reads it (i-20261206-090926): rendered, hideable when answered, never warned.
fk = render(12, {"tried": [{"source": "memory:slug-009"}]}, factkeyed=(5, 9))
head = next((ln for ln in fk.splitlines() if ln.startswith("RECENT FINDINGS")), "")
check("fact-keyed: rendered in place", slugs(fk) == [f"slug-{i:03d}" for i in range(12) if i != 9],
      str(slugs(fk)))
check("fact-keyed: header counts, nothing unusable", "the newest 11 of 11 unanswered in the "
      "journal's last 12 rows; 1 answered by you and hidden" in head and "unusable" not in head,
      head)

# A row with no slug at all was dropped by a bare continue, so the header's counts summed to one
# fewer than the rows read (i-20261206-081130). Rows 5 and 9 are slug-less in a 12-row journal,
# all read: 10 + 0 + 2 must make 12.
odd = render(12, {}, slugless=(5, 9))
head = next((ln for ln in odd.splitlines() if ln.startswith("RECENT FINDINGS")), "")
check("slug-less: not rendered", len(slugs(odd)) == 10, str(slugs(odd)))
check("slug-less: counted in the header", "the newest 10 of 10 unanswered in the journal's last 12 "
      "rows; 0 answered by you and hidden; 2 unusable (unparseable or no slug) and skipped" in head,
      head)
check("no skips: header does not mention them", "unusable" not in short, short[:300])

check("all answered: empty block", render(3, {"tried": [{"source": f"memory:slug-{i:03d}"}
                                                       for i in range(3)]}) == "")

if FAILS:
    sys.exit(f"{len(FAILS)} FAILED: {FAILS}")
print("all passed")
