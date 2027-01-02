#!/usr/bin/env python3
"""Blood pressure (Apple Health, via the iPhone's HA Companion app) -> private-data/health/bp*.jsonl.

Source: the Companion app's Apple Health sensors sensor.mophone_*blood_pressure_systolic/_diastolic,
"the last recorded reading". The operator's OMRON cuff writes to Apple Health through OMRON connect.
private-config-ha packages/blood_pressure.yaml appends EVERY change of those sensors (app
"moprox.bp") to HA's notif.jsonl, mirrored by Syncthing to ~/ha-notif/notif.jsonl.

Writes (no git: private-data-sync sweeps them):
  bp-samples.jsonl  every sensor change as reported, keyed on (entity, last_updated). Primary record.
  bp.jsonl          derived: one row per reading, systolic and diastolic paired

Limits of the source, kept visible rather than papered over:
- No measurement time exists (home-assistant/iOS issue #5670): `at` is when the phone REPORTED the
  reading, which can be hours after the cuff took it.
- A reading identical to the previous one in both numbers is indistinguishable from an HA restart
  replaying the old value, so it is not counted. Changes within PAIR_S of each other are one reading.
"""
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog  # noqa: E402

SRC = Path.home() / "ha-notif/notif.jsonl"
OUT = Path.home() / "projects/private-data/health"
SAMPLES = OUT / "bp-samples.jsonl"
READINGS = OUT / "bp.jsonl"
APP = "moprox.bp"
PAIR_S = 120
SOURCE = "Apple Health via HA Companion app sensors (OMRON cuff -> OMRON connect -> Health)"


def ts(iso):
    return dt.datetime.fromisoformat(iso).timestamp()


def read_new(src, seen):
    """Samples of APP in `src` not already in `seen`. Malformed lines are reported, not fatal.

    ONE report for the file, not one per line, and the denominator is THIS app's lines -- see
    steps.py read_new(), which had the same head and the same two holes: a line number in the
    context string gives every bad line its own aggregator, so `ALL n of n records unusable` cannot
    be reached at any n and the reason dedup never applies. `mine` excludes a notification that
    merely quotes the app id, which is inside the try and is not a record of this loop."""
    out, mine = [], 0
    skips = errlog.Skips(f"bp.py: unreadable {APP} line in {src}")
    for line in src.read_text().splitlines():
        if APP not in line:
            continue
        try:
            e = json.loads(line)
            if e.get("app") != APP:
                continue
            t = json.loads(e["text"])
            k = (t["entity"], round(ts(t["last_updated"]), 3))
            v = float(t["state"])
        except Exception as exc:  # one bad line must not stop the lane, but it must be seen
            skips.add(exc)
            continue
        mine += 1
        if k in seen:
            continue
        seen.add(k)
        out.append({"entity": t["entity"], "value": v, "last_updated": t["last_updated"],
                    "unit": (t.get("attributes") or {}).get("unit_of_measurement"),
                    "reported": e.get("ts")})
    skips.report(total=mine + skips.n)      # silent when nothing was skipped
    return out


def kind(entity):
    return "systolic" if "systolic" in entity else "diastolic" if "diastolic" in entity else None


def readings(samples):
    cur = {"systolic": None, "diastolic": None}
    out, prev, i = [], None, 0
    samples = sorted(samples, key=lambda s: ts(s["last_updated"]))
    while i < len(samples):
        t0 = ts(samples[i]["last_updated"])
        j, unit = i, None
        while j < len(samples) and ts(samples[j]["last_updated"]) - t0 <= PAIR_S:
            k = kind(samples[j]["entity"])
            if k:
                cur[k] = samples[j]["value"]
                unit = samples[j]["unit"] or unit
            j += 1
        pair = (cur["systolic"], cur["diastolic"])
        if pair != prev and None not in pair:
            out.append({"at": samples[j - 1]["last_updated"], "systolic": pair[0], "diastolic": pair[1],
                        "unit": unit, "source": SOURCE})
        prev = pair
        i = j
    return out


def main():
    if not SRC.exists():
        errlog.die(f"bp.py: HA mirror {SRC} is missing (Syncthing share from HA)")
    old = [json.loads(x) for x in SAMPLES.read_text().splitlines() if x.strip()] if SAMPLES.exists() else []
    seen = {(s["entity"], round(ts(s["last_updated"]), 3)) for s in old}
    new = read_new(SRC, seen)
    if not new and not old:
        print("new_samples=0 readings=0 (no BP sensor reported yet)")
        return
    OUT.mkdir(parents=True, exist_ok=True)
    if new:
        with open(SAMPLES, "a") as f:
            for s in sorted(new, key=lambda s: ts(s["last_updated"])):
                f.write(json.dumps(s) + "\n")
    rows = readings(old + new)
    tmp = READINGS.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    tmp.replace(READINGS)
    print(f"new_samples={len(new)} readings={len(rows)} "
          f"latest={rows[-1]['systolic']:.0f}/{rows[-1]['diastolic']:.0f}@{rows[-1]['at']}" if rows else
          f"new_samples={len(new)} readings=0")


if __name__ == "__main__":
    main()
