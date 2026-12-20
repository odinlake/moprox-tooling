#!/usr/bin/env python3
"""market_alert's HY spread: FRED refused falls back to ALFRED, and a failed fetch warns only when
the last good reading is over 24 h old, then at most once per 6 h. No network: _get is stubbed.

    python3 services/forward/tests/test_hy_fallback.py

Since 2026-12-18 FRED's CDN answers about half our requests with 403; a warning per 20-min run made
~72 incident lines a day for a check that was in fact getting a reading every hour or two.
"""
import importlib.util, sys, types
from pathlib import Path

SVC = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SVC / "forward"))
# See test_interval_gates.py: `import tg` needs telegramify_markdown, absent on claude-loop.
if importlib.util.find_spec("telegramify_markdown") is None:
    sys.modules["telegramify_markdown"] = types.ModuleType("telegramify_markdown")

spec = importlib.util.spec_from_file_location("market_alert", SVC / "forward/market_alert.py")
ma = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ma)

CSV = "observation_date,BAMLH0A0HYM2\n" + "".join(f"2026-12-{d:02d},{3.0 + d / 100:.2f}\n" for d in range(1, 18))
calls, warns = [], []
up = {"fred.stlouisfed.org": True, "alfred.stlouisfed.org": True}


def fake_get(url, timeout=20, headers=None):
    host = url.split("/")[2]
    calls.append(host)
    if not up[host]:
        raise OSError("HTTP Error 403: Forbidden")
    return CSV


ma._get = fake_get
ma.quote = lambda sym: None
ma.errlog.warn = lambda ctx, exc=None: warns.append(ctx)
NOW = [1796472000.0]                  # 2026-12-05T12:00:00Z, on the 20-min grid
ma.time = types.SimpleNamespace(time=lambda: NOW[0], strftime=ma.time.strftime, gmtime=ma.time.gmtime)
bad = []


def check(label, ok):
    print(("ok   " if ok else "FAIL ") + label)
    if not ok:
        bad.append(label)


# 1. FRED refuses, ALFRED answers: a reading, stamped, no warning.
up["fred.stlouisfed.org"] = False
state = {}
ma.checks(state)
check("FRED 403 -> ALFRED asked", calls == ["fred.stlouisfed.org", "alfred.stlouisfed.org"])
check("reading stamped", state.get("_hy_checked") == NOW[0])
check("no warning", warns == [])
check("hy_spread parses ALFRED's rows", ma.hy_spread() == (3.17, 3.12, "2026-12-17"))

# 2. Both refuse, last reading 7 h old (due under the 6 h gate): no warning, nothing stamped.
up["alfred.stlouisfed.org"] = False
state = {"_hy_checked": NOW[0] - 7 * 3600}
ma.checks(state)
check("7-h-old reading, both down: no warning", warns == [])
check("failure not stamped", state["_hy_checked"] == NOW[0] - 7 * 3600 and "_hy_warned" not in state)

# 3. Both refuse, last reading 25 h old: exactly one warning over 6 h of 20-min runs, then another.
start = NOW[0]
state = {"_hy_checked": start - 25 * 3600}
for i in range(18):                    # 18 runs = 6 h
    NOW[0] = start + i * 1200
    ma.checks(state)
check("25 h stale: one warning in 6 h", len(warns) == 1)
NOW[0] = start + 18 * 1200
ma.checks(state)
check("and the next one 6 h later", len(warns) == 2)

# 4. Recovery: a good fetch stamps, and the warning stops.
up["alfred.stlouisfed.org"] = True
NOW[0] += 1200
ma.checks(state)
check("recovered: stamped, no new warning", state["_hy_checked"] == NOW[0] and len(warns) == 2)

# 5. No reading in the state at all -- a fresh host, or a state file reread as {} after a truncated
# write. The first refusal must be quiet (that is what case 2 buys), and the warning must still
# arrive once the check has really been blind for 24 h, dated from that first refusal.
up["fred.stlouisfed.org"] = up["alfred.stlouisfed.org"] = False
warns.clear()
start = NOW[0]
state = {}
ma.checks(state)
check("no reading yet: first refusal is quiet", warns == [] and "_hy_warned" not in state)
NOW[0] = start + 25 * 3600
ma.checks(state)
check("no reading yet: blind 25 h warns, dated from the first refusal",
      len(warns) == 1 and "for 25 h" in warns[0])

print("FAIL: " + ", ".join(bad) if bad else "PASS")
sys.exit(1 if bad else 0)
