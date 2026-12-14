#!/usr/bin/env python3
"""The analyst's adaptive cadence: who can earn it a cycle, and how the level moves.

    python3 services/loop/tests/test_cadence.py

No repo, no network: credits() and replay() are driven with their inputs passed in.
"""
import json, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cadence as c

D = c.DAY
S = 1_800_000_000                       # an arbitrary start
facts = {"ultrahuman-night-rhr-echo": True, "ultrahuman-vo2-tracks-trailing-rhr": True,
         "netflix-booked-as-transport": True, "wattbike-hub-holds-unpulled-rides": True,
         "fitbit-answer-to-an-objection": False}

# --- credits: only judgements, one per fact, coach/valet one per topic a week -----------------
up = {"ultrahuman-night-rhr-echo": (S + D, "coach"),
      "ultrahuman-vo2-tracks-trailing-rhr": (S + 2 * D, "coach"),      # same topic inside 7 d
      "netflix-booked-as-transport": (S + 3 * D, "valet"),
      "not-a-published-fact-at-all": (S + 3 * D, "operator")}
got = c.credits("analyst", S, S + 10 * D, facts=facts, marks=(up, set()))
assert [s for _, s, _ in got] == ["ultrahuman-night-rhr-echo", "netflix-booked-as-transport"], got
# the operator is not topic-capped, and his down beats anyone's up
up2 = dict(up); up2["ultrahuman-vo2-tracks-trailing-rhr"] = (S + 2 * D, "operator")
got = c.credits("analyst", S, S + 10 * D, facts=facts, marks=(up2, {"netflix-booked-as-transport"}))
assert [s for _, s, _ in got] == ["ultrahuman-night-rhr-echo", "ultrahuman-vo2-tracks-trailing-rhr"], got
# nothing before the start date or after now counts
assert c.credits("analyst", S + 5 * D, S + 10 * D, facts=facts, marks=(up, set())) == []
# an answer-fact (flag False) is credited like any other when a judge keeps it: the flag is
# information for landed() only, and audit verdicts are not an input to credits()
up3 = dict(up); up3["fitbit-answer-to-an-objection"] = (S + 4 * D, "coach")
got = c.credits("analyst", S, S + 10 * D, facts=facts, marks=(up3, set()))
assert [s for _, s, _ in got] == ["ultrahuman-night-rhr-echo", "netflix-booked-as-transport",
                                  "fitbit-answer-to-an-objection"], got

# --- landed: information for the Monday sample; answers and own-machinery fixes stay out --------
commits = [(S + D, "forward: fix per fitbit-answer-to-an-objection", ["services/forward/route.py"]),
           (S + 2 * D, "finance: netflix-booked-as-transport", ["services/finance/book.py"]),
           (S + 3 * D, "loop: wattbike-hub-holds-unpulled-rides", ["services/loop/loop.py",
                                                                   "agents/analyst/CLAUDE.md"])]
got = c.landed("analyst", S, S + 10 * D, facts=facts, commits=commits, issues={})
assert got == [(S + 2 * D, "netflix-booked-as-transport")], got

# --- the marks file: unknown writers and marks are refused, not honoured -----------------------
tmp = Path(tempfile.mkdtemp(prefix="cadence-"))
c.MARKS, c.MEMORY = tmp / "marks.jsonl", tmp
(tmp / "netflix-booked-as-transport.md").write_text("x")
c.mark("netflix-booked-as-transport", "up", "valet", now=S)
for bad in (("netflix-booked-as-transport", "up", "analyst"),      # the agent itself
            ("netflix-booked-as-transport", "down", "coach"),      # only the operator marks down
            ("no-such-fact-anywhere", "up", "operator")):
    try:
        c.mark(*bad); raise AssertionError(f"accepted {bad}")
    except ValueError:
        pass
with open(c.MARKS, "a") as fh:                                     # a row written around mark()
    fh.write(json.dumps({"ts": S, "slug": "wattbike-hub-holds-unpulled-rides", "mark": "up",
                         "by": "analyst"}) + "\n")
u, d = c._marks()
assert list(u) == ["netflix-booked-as-transport"] and not d, (u, d)

# --- replay: starts normal, falls to the floor when quiet, rises on two credits, holds, decays --
assert c.replay([], S, S) == (1, S)
assert c.replay([], S, S + 5 * D - 3600)[0] == 1
assert c.replay([], S, S + 5 * D)[0] == 0                          # 5 quiet days: down one
assert c.replay([], S, S + 60 * D)[0] == 0                         # and the floor is a floor
assert c.replay([S + D], S, S + 5 * D)[0] == 1                     # one credit resets the clock
assert c.replay([S + D], S, S + 6 * D)[0] == 0
two = [S + D, S + 2 * D]
assert c.replay(two, S, S + 2 * D)[0] == 2                         # two in 7 days: up one
assert c.replay(two, S, S + 2 * D + 7 * D - 3600)[0] == 2          # held a week after the rise
assert c.replay(two, S, S + 9 * D)[0] == 1
assert c.replay(two, S, S + 14 * D)[0] == 0
# the same two credits do not raise it twice; a third and fourth after the rise do
low = [S + 6 * D, S + 7 * D]                                       # from the floor: up to normal
assert c.replay(low, S, S + 7 * D)[0] == 1
assert c.replay(low + [S + 8 * D], S, S + 8 * D)[0] == 1
assert c.replay(low + [S + 8 * D, S + 9 * D], S, S + 9 * D)[0] == 2
# deterministic: the level at T does not depend on when it is asked
assert c.replay(two, S, S + 9 * D) == c.replay(two, S, S + 9 * D + 1800)

# --- slots: one cycle per slot of the waking day ------------------------------------------------
lt = time.localtime()
midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
h = lambda x: midnight + x * 3600
assert c.slot_start(2, h(3)) is None                               # before 07:00
assert c.slot_start(2, h(7.01)) == h(7) and c.slot_start(2, h(15.4)) == h(7)
assert c.slot_start(2, h(15.6)) == h(15.5)
assert len({c.slot_start(10, h(7 + i + 0.05)) for i in range(17)}) == 10   # 17 hourly wakes, 10 slots
assert len({c.slot_start(4, h(7 + i + 0.05)) for i in range(17)}) == 4

# --- gate: an agent with no entry is never gated; a configured one runs once per slot -----------
c.CONF = tmp / "cadence.json"
c.CONF.write_text(json.dumps({"analyst": {"levels": [2, 4, 10], "start": time.strftime("%Y-%m-%d")}}))
assert c.gate("burndown", []) == (True, "")
(tmp / "journals").mkdir(); (tmp / "journals" / "analyst.jsonl").write_text("")
c.MARKS = tmp / "none.jsonl"
ok, why = c.gate("analyst", [], now=h(8))
assert ok and "level 1 (4/day)" in why, why
ok, why = c.gate("analyst", [h(7.2)], now=h(8))                    # same slot (07:00-11:15)
assert not ok and "skipping" in why, why
assert c.gate("analyst", [h(7.2)], now=h(11.5))[0]                 # next slot
c.CONF.write_text(json.dumps({"analyst": {"levels": [4, 2, 10], "start": "2026-12-14"}}))
try:
    c.conf("analyst"); raise AssertionError("accepted levels that do not rise")
except ValueError:
    pass
print("test_cadence: ok")
