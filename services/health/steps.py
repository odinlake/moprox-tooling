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

Backfill: a one-off private-config-ha package dumped HA's recorder (2026-12-19) to
~/ha-notif/steps-backfill.jsonl. Its raw states (HA keeps ~10 days) join steps-samples.jsonl with
origin "ha-recorder", the same resolution as live samples. Its statistics (hourly, kept forever,
from 2026-10-07; 5-min for ~10 days) are HA's own aggregation, kept verbatim in
steps-ha-statistics.jsonl and used for a day only when no raw reading beats them. Re-reading the
dump is idempotent.

A reading is the count for the day of its own last_updated in Europe/London: the app computes
"today" when it pushes. The day's figure is the count at the phone's last report that day: a floor,
not a total, since steps after it are lost. `last_report` says when that was (local HH:MM).
partial=true marks today (still counting) and any past day last reported before 12:00 local.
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
STATS = OUT / "steps-ha-statistics.jsonl"
BACKFILL = Path.home() / "ha-notif/steps-backfill.jsonl"
STEPS = "sensor.mophone_steps"
DAILY = OUT / "steps.jsonl"
APP = "moprox.steps"
TZ = ZoneInfo("Europe/London")
SOURCE = "iphone-pedometer via HA sensor.mophone_steps"
# A count last reported before midday cannot be a day's total. 12 sits in the gap of the observed
# distribution (2026-12-21, 50 past days: local hours 08, 08, 11, then nothing below 12).
EARLY_STOP_HOUR = 12


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def key(iso):
    """Dedupe key: the instant, so a live sample and the recorder's copy of it collide."""
    return round(dt.datetime.fromisoformat(iso).timestamp(), 3)


def read_new(src, seen):
    """Samples in `src` whose last_updated is not in `seen`. Malformed lines are reported, not fatal.

    ONE report for the file, not one per line. errlog keys its aggregator on the CONTEXT string, so
    the line number this head used to carry gave every bad line an aggregator of its own: N copies
    of `skipped 1 unusable record(s)`, the reason dedup defeated, and `ALL n of n records unusable`
    -- the only thing that tells a stray corrupt line from a channel this lane can no longer read at
    all -- unreachable at any n, because that branch needs n >= total and each aggregator held n=1
    with total unset. The locator goes with it, which is the price: the reason is the actionable
    half and the count reaches stdout as `bad=`.

    The denominator is THIS app's lines. Every other line of the shared mirror is skipped before the
    try and was never a record of this loop; counted against all of them (5.5k notifications) a
    wholly unreadable steps channel would still read as a warning. `mine` excludes a notification
    that merely quotes the app id, so the fraction is of lines that really are ours."""
    out, bad, mine = [], 0, 0
    skips = errlog.Skips(f"steps.py: unreadable {APP} line in {src}")
    for line in src.read_text().splitlines():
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
            skips.add(exc)
            continue
        mine += 1
        if steps is None or key(lu) in seen:
            continue
        seen.add(key(lu))
        out.append({
            "origin": "ha-live",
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
    skips.report(total=mine + bad)      # silent when nothing was skipped
    return out, bad


def _iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()


def read_backfill(path, seen):
    """(new raw samples, statistics rows) from the recorder dump. Raw states of the companion
    sensors are attached as their latest value at or before each step reading."""
    rows = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    for r in rows:
        if r.get("kind") == "error":
            errlog.die(f"steps.py: the HA recorder dump in {path} failed on HA: {r.get('trace')}")
    if not any(r.get("kind") == "done" for r in rows):
        errlog.die(f"steps.py: recorder dump {path} has no 'done' row: truncated")
    series = {}
    for r in rows:
        if r.get("kind") == "state":
            series.setdefault(r["entity"], []).append((r["last_updated_ts"], r["state"]))
    for v in series.values():
        v.sort()

    def at(entity, ts):
        best = None
        for t, v in series.get(entity, []):
            if t > ts + 1:  # companions are pushed in the same update, a moment apart
                break
            best = v
        return best

    new = []
    for ts, st in series.get(STEPS, []):
        n = _num(st)
        lu = _iso(ts)
        if n is None or key(lu) in seen:
            continue
        seen.add(key(lu))
        new.append({"origin": "ha-recorder", "last_updated": lu, "sampled": None, "steps": int(n),
                    "distance": _num(at("sensor.mophone_distance", ts)), "distance_unit": "m",
                    "floors_ascended": _num(at("sensor.mophone_floors_ascended", ts)),
                    "floors_descended": _num(at("sensor.mophone_floors_descended", ts)),
                    "update_trigger": at("sensor.mophone_last_update_trigger", ts), "attributes": {}})
    stats = [{"table": r["kind"], "entity": r["entity"], "start": _iso(r["start_ts"]),
              "state": r["state"], "sum": r["sum"]}
             for r in rows if r.get("kind") in ("statistics", "statistics_short_term")]
    return new, stats


def _day(iso):
    return dt.datetime.fromisoformat(iso).astimezone(TZ).date().isoformat()


def _changed(seq):
    """Keep (iso, value, item) entries whose value differs from the previous one.

    HA holds the last count until the phone next reports, and a restart or a 5-min/hourly statistic
    replays it with a fresh timestamp. A repeat is therefore not a report: without this filter the
    first hours after midnight carry yesterday's total, and a day with no report at all inherits
    it (seen 2026-12-12..15). A real first report of a day differs, because the count resets."""
    out, last = [], None
    for iso, v, item in seq:
        if v != last:
            out.append((iso, v, item))
        last = v
    return out


def daily(samples, today, stats=()):
    """Day figure = the largest running count REPORTED that day (repeats dropped, see _changed),
    i.e. the count at the last report: a floor, not a full day's total. `last_report` is the local
    time of that report (for ha-* rows, the start of the statistic period it fell in). `partial` is
    true for today and for a past day whose last report came before EARLY_STOP_HOUR local.
    Raw readings first; HA statistics fill days with no raw reading (before ~10 days ago). Days
    with no report get no row: unknown, not zero and not yesterday's figure. Not `sum`: HA misses
    the midnight reset when a day's first report exceeds the previous total (2026-12-11)."""
    rows, count = {}, {}
    seq = sorted(((s["last_updated"], s["steps"], s) for s in samples), key=lambda x: key(x[0]))
    for iso, v, s in _changed(seq):
        d = _day(iso)
        count[d] = count.get(d, 0) + 1
        if d not in rows or v > rows[d]["steps"]:
            rows[d] = {"date": d, "steps": v, "distance": s["distance"],
                       "distance_unit": s["distance_unit"], "floors_ascended": s["floors_ascended"],
                       "at": iso, "basis": "samples"}
    for d, r in rows.items():
        r["n"] = count[d]
    basis = {"statistics_short_term": "ha-5min", "statistics": "ha-hourly"}
    # The companion sensors are in the same statistics snapshot, period for period, so a stats row
    # can carry distance/floors too -- the same join read_backfill does for the recorder's raw
    # states. Without it every pre-samples day reads as absent data (steps.jsonl 2026-10-07..12-08).
    comp = {(st["table"], st["entity"], st["start"]): _num(st["state"]) for st in stats}
    for table in ("statistics_short_term", "statistics"):
        seq = sorted((st["start"], int(_num(st["state"])), st) for st in stats
                     if st["table"] == table and st["entity"] == STEPS and _num(st["state"]) is not None)
        found = _changed(seq)
        if table == "statistics_short_term":
            # Its first row is where HA's ~10-day retention window starts, not a report: it shows
            # whatever count was held then (2026-12-09 inherited 12-08's 11467).
            found = found[1:]
        for iso, v, st in found:
            d = _day(iso)
            r = rows.get(d)
            if r is None or (r["basis"] != "samples" and v > r["steps"]):
                dist = comp.get((table, "sensor.mophone_distance", iso))
                rows[d] = {"date": d, "steps": v, "distance": dist,
                           "distance_unit": None if dist is None else "m",
                           "floors_ascended": comp.get((table, "sensor.mophone_floors_ascended", iso)),
                           "at": iso, "n": 0, "basis": basis[table]}
    out = []
    for d in sorted(rows):
        r = rows[d]
        last = dt.datetime.fromisoformat(r["at"]).astimezone(TZ)
        r["last_report"] = last.strftime("%H:%M")
        r["partial"] = d >= today or last.hour < EARLY_STOP_HOUR
        r["source"] = SOURCE
        out.append(r)
    return out


def main():
    if not SRC.exists():
        errlog.die(f"steps.py: HA mirror {SRC} is missing (Syncthing share from HA)")
    OUT.mkdir(parents=True, exist_ok=True)
    old = [json.loads(x) for x in SAMPLES.read_text().splitlines() if x.strip()] if SAMPLES.exists() else []
    seen = {key(s["last_updated"]) for s in old}
    new, bad = read_new(SRC, seen)
    stats = [json.loads(x) for x in STATS.read_text().splitlines() if x.strip()] if STATS.exists() else []
    if BACKFILL.exists():
        bnew, bstats = read_backfill(BACKFILL, seen)
        new += bnew
        have = {(x["table"], x["entity"], x["start"]) for x in stats}
        add = [x for x in bstats if (x["table"], x["entity"], x["start"]) not in have]
        if add:
            stats = sorted(stats + add, key=lambda x: (x["table"], x["entity"], x["start"]))
            tmp = STATS.with_suffix(".tmp")
            tmp.write_text("".join(json.dumps(x) + "\n" for x in stats))
            tmp.replace(STATS)
    if new:
        allsamples = sorted(old + new, key=lambda s: key(s["last_updated"]))
        tmp = SAMPLES.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(s) + "\n" for s in allsamples))
        tmp.replace(SAMPLES)
    else:
        allsamples = old
    today = dt.datetime.now(TZ).date().isoformat()
    rows = daily(allsamples, today, stats)
    tmp = DAILY.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    tmp.replace(DAILY)
    last = rows[-1] if rows else None
    print(f"new_samples={len(new)} bad={bad} days={len(rows)} stats={len(stats)} "
          f"latest={last['date'] + ':' + str(last['steps']) if last else 'none'}")


if __name__ == "__main__":
    main()
