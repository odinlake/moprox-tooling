#!/usr/bin/env python3
"""iPhone step count -> private-data/health/steps*.jsonl.

Source: Home Assistant's `sensor.mophone_steps`, which the HA Companion app on the operator's iPhone
fills from the phone's own pedometer (CoreMotion). It is the phone's count only: not Apple Health's
merged total, so steps taken with the phone left behind are missing. A package in private-config-ha
(packages/steps.yaml) appends EVERY update of it (no sampling) as a line with app "moprox.steps" to HA's
notif.jsonl, which Syncthing mirrors to ~/ha-notif/notif.jsonl. SSH into HA is withdrawn by design,
so that file is the only way the reading reaches us.

Writes (no git: private-data-sync sweeps them):
  steps-samples.jsonl  every reading the phone pushed, at source resolution, keyed on the sensor's
                       last_updated (append-only). This is the primary record.
  steps.jsonl          a derived per-day convenience view, rebuilt from the samples each run

A reading is the count for the day of its own last_updated in Europe/London: the app computes
"today" when it pushes. The day's figure is the largest reading of that day. The newest day is
still running, so its row carries partial=true.
"""
import datetime as dt
import json
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog  # noqa: E402

SRC = Path.home() / "ha-notif/notif.jsonl"
OUT = Path.home() / "projects/private-data/health"
SAMPLES = OUT / "steps-samples.jsonl"
DAILY = OUT / "steps.jsonl"
APP = "moprox.steps"
TZ = ZoneInfo("Europe/London")
SOURCE = "iphone-pedometer via HA sensor.mophone_steps"


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def read_new(src, seen):
    """Samples in `src` whose last_updated is not in `seen`. Malformed lines are reported, not fatal."""
    out, bad = [], 0
    for n, line in enumerate(src.read_text().splitlines(), 1):
        if APP not in line:
            continue
        try:
            e = json.loads(line)
            if e.get("app") != APP:
                continue
            t = json.loads(e["text"])
            lu = t["last_updated"]
            steps = _num(t["steps"])
            dt.datetime.fromisoformat(lu)
        except Exception as exc:  # one bad line must not stop the lane, but it must be seen
            bad += 1
            errlog.skip(f"steps.py: unreadable {APP} line {n} in {src}", exc)
            continue
        if lu in seen or steps is None:
            continue
        seen.add(lu)
        out.append({
            "last_updated": lu,
            "sampled": e.get("ts"),
            "steps": int(steps),
            "distance": _num(t.get("distance")),
            "distance_unit": t.get("distance_unit"),
            "floors_ascended": _num(t.get("floors_ascended")),
            "floors_descended": _num(t.get("floors_descended")),
            "update_trigger": t.get("update_trigger"),
            "attributes": t.get("attributes") or {},
        })
    return out, bad


def daily(samples, today):
    best, count = {}, {}
    for s in samples:
        d = dt.datetime.fromisoformat(s["last_updated"]).astimezone(TZ).date().isoformat()
        count[d] = count.get(d, 0) + 1
        if d not in best or s["steps"] > best[d]["steps"]:
            best[d] = s
    return [{"date": d, "steps": best[d]["steps"], "distance": best[d]["distance"],
             "distance_unit": best[d]["distance_unit"], "floors_ascended": best[d]["floors_ascended"],
             "at": best[d]["last_updated"], "n": count[d], "partial": d >= today, "source": SOURCE}
            for d in sorted(best)]


def main():
    if not SRC.exists():
        errlog.die(f"steps.py: HA mirror {SRC} is missing (Syncthing share from HA)")
    OUT.mkdir(parents=True, exist_ok=True)
    old = [json.loads(x) for x in SAMPLES.read_text().splitlines() if x.strip()] if SAMPLES.exists() else []
    seen = {s["last_updated"] for s in old}
    new, bad = read_new(SRC, seen)
    if new:
        with open(SAMPLES, "a") as f:
            for s in sorted(new, key=lambda s: s["last_updated"]):
                f.write(json.dumps(s) + "\n")
    allsamples = old + new
    today = dt.datetime.now(TZ).date().isoformat()
    rows = daily(allsamples, today)
    tmp = DAILY.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    tmp.replace(DAILY)
    last = rows[-1] if rows else None
    print(f"new_samples={len(new)} bad={bad} days={len(rows)} "
          f"latest={last['date'] + ':' + str(last['steps']) if last else 'none'}")


if __name__ == "__main__":
    main()
