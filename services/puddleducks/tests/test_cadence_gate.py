#!/usr/bin/env python3
"""The courtesy-reminder cadence gate must release ON the firing it falls due at, never one later.

    python3 services/puddleducks/tests/test_cadence_gate.py

REMIND_EVERY_S (48 h) is an exact multiple of the gap between two same-arm firings of
puddleducks-watch.timer, so on raw seconds the gate was decided by where in each run its instant
was taken -- and the two are taken at different points: `last_courtesy_alert` is stamped after the
Telegram send, the gate is read before the portal scrape that precedes it. The grid below is the
timer's declared AccuracySec (300 s) plus the observed scrape (45..168 s), both ways.

The two OnCalendar arms are 11.5 h / 12.5 h apart, so any grid coarser than the firing merges them:
a reminder sent at 19:40 would be released at the 08:10 firing 36.5 h later. L3 holds that line.
"""
import datetime
import importlib.util
import os
import re
import sys
import types
from pathlib import Path

SVC = Path(__file__).resolve().parents[2]
os.environ["TZ"] = "UTC"              # the OnCalendar lines name no zone; the host runs UTC
import time                           # noqa: E402  — after TZ, before tzset
time.tzset()

for name in ("webscout", "tg"):       # imported at module scope; neither is reached here
    sys.modules.setdefault(name, types.ModuleType(name))
sys.path.insert(0, str(SVC / "lib"))
sys.path.insert(0, str(SVC / "forward"))
spec = importlib.util.spec_from_file_location(
    "puddleducks_watch", SVC / "puddleducks/puddleducks_watch.py")
pd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pd)

LAGS = range(0, 481, 30)              # how far past its firing either instant was taken
GAP = pd.REMIND_EVERY_S
bad = []


def ts(s):
    return datetime.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=datetime.timezone.utc).timestamp()


def due(now, last):
    """The gate as main() computes it."""
    return (pd.firing(now) - pd.firing(last)) >= GAP if last else True


def grid(label, sent, when, want):
    got = sum(bool(due(ts(when) + b, ts(sent) + a)) for a in LAGS for b in LAGS)
    n = len(LAGS) ** 2
    ok = got == (n if want else 0)
    print("%-62s %s (%d/%d released)" % (label, "ok" if ok else "FAIL", got, n))
    if not ok:
        bad.append(label)


# L1  sent at the 08:10 arm: release at its own 48 h firing, refuse at the one before
grid("L1  08:10 + 48 h releases", "2026-11-30 08:10:00", "2026-12-02 08:10:00", True)
grid("L1b 08:10 + 35.5 h refuses", "2026-11-30 08:10:00", "2026-12-01 19:40:00", False)
# L2  and the gate is still a gate at close range
grid("L2  08:10 + 11.5 h refuses", "2026-11-30 08:10:00", "2026-11-30 19:40:00", False)
# L3  THE TWO ARMS STAY APART: a day-wide or coarser grid releases L3 and fails it
grid("L3  19:40 + 36.5 h refuses (the arms are 11.5/12.5 h apart)",
     "2026-11-30 19:40:00", "2026-12-02 08:10:00", False)
grid("L3b 19:40 + 48 h releases", "2026-11-30 19:40:00", "2026-12-02 19:40:00", True)
# L4  an empty cadence state is always due: nothing is ever gated off a zero stamp
if not due(ts("2026-12-02 08:10:00"), 0):
    bad.append("L4 an empty state must be due")
print("%-62s %s" % ("L4  an empty cadence state is due", "ok" if not bad or bad[-1][:2] != "L4"
                    else "FAIL"))

# L5  the constants must still be the ones systemd uses, or every grid above tests a fiction
spec_txt = (SVC / "puddleducks/puddleducks-watch.timer").read_text()
lattice = sorted((int(h), int(m)) for h, m in
                 re.findall(r"^OnCalendar=.*?(\d{2}):(\d{2}):\d{2}\s*$", spec_txt, re.M))
acc = re.search(r"^AccuracySec=(\d+)min\s*$", spec_txt, re.M)
for label, ok, got in (
        ("L5  FIRINGS matches the .timer's OnCalendar lines", lattice == sorted(pd.FIRINGS), lattice),
        ("L5b 48 h is an exact multiple of a same-arm gap", GAP % 86400 == 0, GAP),
        ("L5c the grid covers the declared AccuracySec", bool(acc) and int(acc.group(1)) * 60
         <= max(LAGS), acc.group(1) + "min" if acc else None)):
    print("%-62s %s (%s)" % (label, "ok" if ok else "FAIL", got))
    if not ok:
        bad.append(label)

print("FAIL: " + "; ".join(bad) if bad else "PASS")
sys.exit(1 if bad else 0)
