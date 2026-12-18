#!/usr/bin/env python3
"""The two interval gates that are an exact multiple of their own timer's period must release ON
the boundary firing and never one firing short, wherever inside the timer's RandomizedDelaySec
window either run happened to start.

    python3 services/forward/tests/test_interval_gates.py

market_alert.hy_due (6 h under *:00/20, delay 60 s, start lag measured 2..87 s) and
axis-count.repeat_due (24 h under hourly, delay 120 s, lag measured 1..147 s). Each is driven over
the full grid of (lag of the run that stamped, lag of the later run), 0..179 s both ways. On raw
seconds both refused about half the boundary cells and waited a whole further period.
"""
import importlib.util, sys
from pathlib import Path

SVC = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SVC / "forward"))

# Neither test sends or formats a Telegram message, but `import tg` (reached through market_alert /
# polar_fetch) imports telegramify_markdown at top level, and claude-loop deliberately lacks it. Stub
# it ONLY when absent, so this test runs there; where it is installed the real module is used. An
# absent install on claude-dev is caught by polar-fetch.timer / market-alert.timer, not by this test.
import importlib.util as _ilu, types as _types
if _ilu.find_spec("telegramify_markdown") is None:
    sys.modules["telegramify_markdown"] = _types.ModuleType("telegramify_markdown")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ma = load("market_alert", SVC / "forward/market_alert.py")
ac = load("axis_count", SVC / "sessions/axis-count.py")
BASE = 1796472000                     # 2026-12-05T12:00:00Z, on both grids
assert BASE % 3600 == 0
bad = []


def drive(label, due, period, gate):
    assert gate % period == 0, label
    at = short = 0
    for a in range(180):
        for b in range(180):
            # the stamp is taken up to a second after the run that wrote it started
            at += bool(due(BASE + gate + b + 0.5, BASE + a + 0.9))
            short += bool(due(BASE + gate - period + b + 0.5, BASE + a + 0.9))
    print(f"{label}: at the boundary {at}/32400 released, one period short {short}/32400")
    if at != 32400 or short != 0:
        bad.append(label)


drive("market_alert.hy_due", ma.hy_due, ma.TIMER_S, ma.HY_EVERY_S)
drive("axis-count.repeat_due", ac.repeat_due, ac.TIMER_S, int(ac.REPEAT_H * 3600))
if not ma.hy_due(BASE, 0) or not ac.repeat_due(BASE, 0):
    bad.append("an empty state must be due")
print("FAIL: " + ", ".join(bad) if bad else "PASS")
sys.exit(1 if bad else 0)
