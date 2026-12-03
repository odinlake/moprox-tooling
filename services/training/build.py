#!/usr/bin/env python3
"""Build public-safe training data for the dashboard from a Polar Flow export.

Two private sources, merged:
  - the bulk Polar Flow export ZIP (history), and
  - live per-exercise files dropped by the Polar fetcher (services/forward/polar_fetch.py) under
    private-data/polar/incoming as {"summary": <accesslink exercise>, "hr": [...]}.
Each running session is classified with the shared analysis library on the FULL per-second HR —
never the downsampled trace. Emits ONE public-safe JSON: per-session physiological type, HR stats,
interval structure, and a downsampled pure-HR trace (no GPS/names). Incoming sessions are deduped
against the export by date (a session that later lands in an export is not double-counted).

A session's `id` is the source's own record id at FULL width: the export's identifier.id, and for
incoming and Fitbit the raw file's stem (exercise_<id>.json), so the coach can open the raw file
from the published id by construction. Do not truncate it: an 8-char prefix put 20 different
sessions onto 10 ids (2026-12-03, i-20261203-191855). It is an opaque record number that resolves
only inside the owner's own Polar/Fitbit login. build() reports any duplicated id at err level.

  POLAR_RAW   dir holding the Polar export *.zip   (default: ../private-data/polar/raw)
  POLAR_IN    dir holding live exercise_*.json      (default: ../private-data/polar/incoming)
  OUT         output JSON path                     (default: ./dist/data/training/sessions.json)
"""
import datetime, glob, json, os, sys, time, zipfile
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from analysis import Athlete, analyse_safe, med10   # the validated engine
import sys as _sys, pathlib as _pl
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1] / "lib"))
import errlog  # noqa: E402  — no silent swallows; see services/lib/errlog.py

RUN_SPORTS = {1, 17}
# The export ships numeric sport ids with NO mapping table, so for a session the export does not
# name (801 of 926 are unnamed) this set alone decides whether the run classifier ever sees it. It
# was wrong on both edges, measured over the whole export:
#   - 83 was in it and is not running. 0 of its 132 sessions carry a runningIndex or a route, the
#     median is 3.47 kph (walking) and the export's own label for it, where it names one, is
#     "Other indoor". It was classified easy/tempo/speed against running LT1/LT2.
#   - 27 was not in it and is. All 11 carry a runningIndex, a GPS route and 9.08 kph median over
#     36-42 min; they are 11 of the 13 route-carrying sessions in the entire 2026 record, and the
#     export names none of them, so nothing but the id spoke for them.
# 27 is not added to the set: has_running_index() below settles it on the evidence instead, which
# also covers the next unnamed id without waiting for someone to notice it. See
# moprox-memory/polar-run-sports-whitelist-wrong.md.
def has_running_index(d):
    """True if Polar attached a runningIndex to this export session.

    Polar derives runningIndex from a running speed+HR recording, so its presence is positive
    evidence of running that survives an unmapped sport id. Its ABSENCE proves nothing and must not
    be read as one: 189 of the 445 id-1 sessions predate the metric, and only 1 of the 97 treadmill
    (id 17) sessions has one, which is why RUN_SPORTS still exists."""
    if d.get("runningIndex") is not None: return True
    return any((ex or {}).get("runningIndex") is not None for ex in (d.get("exercises") or []))

# Run / ride / strength / other is decided in ONE place for every stage: services/training/sport.py.
# Anything matching none is still INGESTED (cat "other") and its sport is logged, so the first
# unrecognised session tells us what it was instead of vanishing — operator instruction 2026-08-27,
# capture everything now and revise the analysis backwards later.
import sport as _sport
sport_kind = _sport.kind
ATHLETE_JSON = os.path.expanduser("~/projects/private-data/agents/coach/athlete.json")
ATH = Athlete.load(ATHLETE_JSON)   # canonical physiology the coach owns (falls back to defaults)
TRACE_POINTS = 120               # classified sessions (detail chart; the rich chart is the Telegram one)
TRACE_POINTS_THIN = 50           # unknown / very short

def _hr_val(v):
    """One HR sample -> float in (30, 220), else None. The export is not type-clean: values are
    usually floats but at least one block ships a QUOTED "NaN" string, and `30 < v < 220` on a str
    raises TypeError. That block sits on the single id-27 session that has_running_index() now routes
    to the run classifier, so nothing shields the build any more — this coercion is what holds."""
    try: f = float(v)
    except (TypeError, ValueError): return None
    return f if 30 < f < 220 else None      # NaN fails both comparisons, so it is dropped here too

def hr_series(d):
    """The export's HR block, COMPACTED to its valid samples.

    Deliberately not raw, unlike the live path (from_incoming), which keeps dropouts so a lost
    second still counts as a second. The export cannot be read that way: its channels are padded to
    a common length that is not the session's clock -- session 46545790 (2016-03-16) ships 75,088
    values per channel with 566 valid HR, and 10362338 (2015-06-01) 76,779 with 2,615 -- and every
    export session carries `recordingRate: None`, so nothing says what a position means. Keeping
    them raw turns 43.6 min into 1279.7. Measured analyst cycle 747; see
    moprox-memory/polar-dropouts-deleted-from-the-clock.md."""
    ex = (d.get("exercises") or [{}])[0]
    best = []
    for s in (ex.get("samples") or {}).get("samples", []):
        if s.get("type") == "HEART_RATE":
            vals = [f for f in (_hr_val(v) for v in (s.get("values") or [])) if f is not None]
            if len(vals) > len(best): best = vals
    return best

def _round_or_none(v):
    return None if v is None else round(v)

# The warm-up FLOOR and the CLIMB above it — two numbers that answer different questions.
#
# Floor: where HR sits once it has caught up with the pace but before drift has gone anywhere.
# A 60 s MEDIAN centred on minute 4 (athlete's definition, 2026-08-11), replacing the 4-8' mean
# coach had been using. Measured over the 19 easy runs since 25 Jun it is the least noisy of every
# candidate tried — 3.6% day-to-day CV against 3.9% for the old 4-8' mean and 4.1% for a 30 s
# median at the same centre — while agreeing with the old number at r=0.91. The gain over 4-8' is
# that four minutes of window contains drift, so that number was part floor and part drift.
#
# The window length is set by the strap, not by physiology. The failure mode is DROPOUT, not
# spikes (Polar H10, ageing battery), which is why this is a median; and a dropout is ~15 s, so a
# 30 s window can be half-eaten by one. Injected 15 s holds move a 30 s median by 2.0 bpm at the
# 95th percentile and a 60 s median by ~1.0. Do not shorten it below 60 s.
#
# 3:30-4:30 sits inside a constant pace for EVERY session type — easy holds 9 kph from t=0,
# quality days warm up at 8 kph until 5:00 — so one window serves all of them. It does NOT make
# types comparable to each other: those are two different paces. Compare within a type, and within
# a treadmill belt (the belt moves an easy floor by up to 16 bpm).
#
# Climb: settled minus floor — what was left to give after minute 4. Independent of the day's
# baseline (r=-0.07 against pre-run standing HR) where the floor itself is not (r=0.78), so the
# two carry genuinely different information and the dashboard plots both.
FLOOR_WIN = (3.5, 4.5)        # minutes from the start of the recording; median
SETTLED_WIN = (35.0, 45.0)    # mean
WIN_COVERAGE = 0.8            # a window less full than this reports None rather than a partial mean

def window_stat(hr, win, fn):
    """`fn` over a minute-window of the RAW per-second trace (t=0 = recording start), or None.

    Raw, not the engine's trimmed active block: the block starts where HR first crosses an activity
    threshold, which moves t=0 by a different amount every session and would make "minute 4" mean a
    different point in the run each time.
    """
    lo, hi = int(win[0] * 60), int(win[1] * 60)
    seg = [f for f in (_hr_val(v) for v in hr[lo:hi]) if f is not None]
    return round(float(fn(seg)), 1) if len(seg) >= WIN_COVERAGE * (hi - lo) else None

def downsample(x, n):
    x = np.asarray(x, float)
    if len(x) <= n: return [round(float(v)) for v in x]
    step = len(x) / n
    return [round(float(np.mean(x[int(i*step):max(int(i*step)+1, int((i+1)*step))]))) for i in range(n)]

SPEED_OVERRIDES = os.path.expanduser("~/projects/private-data/training/speed-overrides.json")


def attach_speeds(sessions):
    """Add speeds / n-intervals to each session, and say WHERE each came from.

    Three tiers, and the dashboard renders the weak one differently on purpose:
      operator   - the athlete said so in chat (speed-overrides.json). Authoritative.
      technogym  - the belt's own record of what it was asked to do. Measured.
      est        - nothing corroborates it: the speed is the median of CORROBORATED sessions of the
                   same category, and the rep count is the HR detector's inference.

    An estimate is shown in the same column as a measurement, so it has to announce itself — see
    `spd_src` / `nint_src`, which the table renders in small italic.
    """
    try:
        import technogym_join as TG
    except Exception as exc:
        errlog.err("build.py: technogym_join unavailable — no session will carry belt speeds", exc)
        return
    belts = TG.load_sessions()
    try:
        overrides = json.load(open(SPEED_OVERRIDES)) if os.path.exists(SPEED_OVERRIDES) else {}
    except Exception as exc:
        errlog.err(f"build.py: cannot read {SPEED_OVERRIDES} — operator corrections ignored", exc)
        overrides = {}

    for s in sessions:
        s["spd"], s["spd_src"], s["nint_src"] = None, None, "est"
        # s["nint"] is still the HR-derived rep count here — attach_speeds only overwrites it once
        # a belt session has been accepted, so it is independent evidence at this point.
        b, complaint = TG.choose(belts, _join_clock(s), s.get("trace"), s.get("trace_step_s"),
                                 hr_reps=s.get("nint"), dur_min=s.get("dur_min"))
        if complaint:
            # Either nothing agreed with the HR, or several sessions overlapped and one was chosen.
            # Both are worth saying out loud: a shared gym is how a stranger's workout gets published
            # as yours, and it happens without anything failing.
            errlog.warn("technogym: %s run — %s" % (s.get("date", "")[:10], complaint))
        if b:
            info = TG.summarise(b)
            if info and info["speeds"]:
                s["spd"], s["spd_src"] = info["speeds"], "technogym"
                s["wk_s"], s["rc_s"] = info.get("work_s"), info.get("rec_s")
                if info["reps"]:
                    s["nint"], s["nint_src"] = info["reps"], "technogym"
        o = overrides.get(s.get("date", "")[:19]) or overrides.get(s.get("date", "")[:10])
        if o:                                    # the athlete outranks the machine
            if o.get("speeds"): s["spd"], s["spd_src"] = o["speeds"], "operator"
            if o.get("reps"):   s["nint"], s["nint_src"] = int(o["reps"]), "operator"

    # Fill the gaps from what the corroborated sessions of the same category actually ran.
    by_cat = {}
    for s in sessions:
        if s.get("spd_src") in ("technogym", "operator") and s.get("spd"):
            by_cat.setdefault(s["cat"], []).append(s["spd"])
    prior = {c: max(set(v), key=v.count) for c, v in by_cat.items()}      # most common label
    for s in sessions:
        if not s.get("spd") and prior.get(s["cat"]):
            s["spd"], s["spd_src"] = prior[s["cat"]], "est"


def _keep_utc_off(s, off):
    """Carry the record's own UTC offset (minutes east) on the session as `_utc_off_min`.

    INTERNAL: attach_speeds reads it to hand the belt join an aware clock, and build() strips it
    before publishing — the feed is public and a per-session offset says which country it was run
    in. `date` itself stays naive local wall-clock (the dedup, gap-fill and sort all want that).
    0 is a real offset (GMT), so the test is on type, not truthiness; a source with no offset
    leaves the key absent and the join falls back to technogym_join.POLAR_LOCAL_TZ."""
    if s and isinstance(off, (int, float)) and not isinstance(off, bool):
        s["_utc_off_min"] = int(off)


def _join_clock(s):
    """The session start as the belt join should read it: aware when the source gave an offset."""
    date, m = s.get("date", ""), s.get("_utc_off_min")
    if m is None or len(date) < 19:
        return date
    hh, mm = divmod(abs(m), 60)
    return "%s%s%02d:%02d" % (date[:19], "-" if m < 0 else "+", hh, mm)


def make_generic_session(hr, sport, date, sid, sess_id, cat, source="polar"):
    """A non-running session as a public-safe record, WITHOUT the run classifier.

    Deliberately does not call analyse_safe(): its session types (easy/tempo/vo2max) are cut against
    running LT1/LT2, and cycling HR sits ~5-10 bpm lower at the same relative effort, so a genuine
    bike VO2max set would be labelled "tempo" and the dashboard would carry a confident wrong answer.
    What is kept is sport-neutral and re-derivable: the trace and the plain HR statistics. When we
    know what these sessions actually look like, they can be reclassified from the stored raw."""
    # `hr` is the RAW trace. Dropouts leave the duration and the window clock, never the statistics:
    # len(hr) is seconds recorded, `clean` is what was actually measured.
    clean = [h for h in (_hr_val(v) for v in hr) if h is not None]
    if len(clean) < 60: return None
    arr = np.clip(np.asarray(clean, float), 40, 210)
    # 5-min max = highest 5-minute rolling MEAN, same definition the run path uses, computed here
    # directly because we are not going through the engine.
    max5 = None
    if len(arr) >= 300:
        c = np.cumsum(np.insert(arr, 0, 0.0))
        max5 = round(float(np.max((c[300:] - c[:-300]) / 300.0)))
    floor = window_stat(hr, FLOOR_WIN, np.median)
    settled = window_stat(hr, SETTLED_WIN, np.mean)
    return dict(
        id=str(sess_id), date=(date or "")[:19], sport=sid, cat=cat, source=source,
        dur_min=round(len(hr) / 60.0, 1), hr_avg=round(float(np.mean(arr))),
        hr_max=round(float(np.max(arr))), max5=max5, med10=_round_or_none(med10(clean)),
        floor=floor, settled=settled,
        climb=(round(settled - floor, 1) if floor is not None and settled is not None else None),
        nint=0, above_lt2=False, clamp=False, reps=[],
        trace=downsample(arr, TRACE_POINTS), trace_step_s=round(len(arr) / min(len(arr), TRACE_POINTS)))


def make_session(hr, sport, date, sid, sess_id, source="polar"):
    """Classify one running session's per-second HR into the public-safe dashboard record, or None.

    `hr` is the RAW per-second trace with dropouts IN PLACE. The classifier gets the clean samples
    and the real elapsed duration -- exactly what the live path (polar_fetch.post_session) already
    passes -- and window_stat gets the raw trace its t=0 contract asks for."""
    clean = [h for h in (_hr_val(v) for v in hr) if h is not None]
    if len(clean) < 60: return None
    try: res = analyse_safe(clean, len(hr) / 60.0, ATH, sport)
    except Exception: return None
    cls = res["classification"]
    block = np.clip(np.asarray(res["block"], float), 40, 210)     # display-clean the trace only
    cat = cls.session_type
    m5 = res.get("five_min_max")
    max5 = round(float(m5)) if m5 == m5 else round(float(np.nanmax(block)))   # m5!=m5 => NaN
    reps = []
    if cat in ("speed", "vo2max") and len(res.get("peaks_min", [])):
        blen = max(1.0, len(block))
        troughs = list(zip(res.get("troughs_min", []), res.get("troughs_hr", [])))
        # work_s was hardcoded to 0, so every rep in the dashboard read "0s" — a whole column of
        # zeros that looked like a data outage. The engine has estimated bout durations all along;
        # they just were never carried through. NOTE this is an HR-shaped estimate (time spent in the
        # upper part of each peak-trough cycle) and runs ~100 s against the belt's 60 s target reps:
        # the two measure different things, and where the belt is present it is the better answer.
        bouts = list(res.get("bout_s") or [])
        for i, (pm, ph) in enumerate(zip(res["peaks_min"], res["peaks_hr"])):
            before = [th for tm, th in troughs if tm < pm]
            reps.append({"t": round(pm * 60.0 / blen, 3), "peak": round(float(ph)),
                         # None, not the trace minimum: "recovery" means the dip the athlete came
                         # UP from, so for the first rep there is nothing to report — falling back to
                         # min(block) reported the warm-up baseline as if it were a recovery.
                         "trough": round(float(before[-1])) if before else None,
                         "work_s": int(round(bouts[i])) if i < len(bouts) else None})
    tp = TRACE_POINTS if cat in ("easy", "tempo", "speed", "vo2max", "trail_easy") else TRACE_POINTS_THIN
    floor = window_stat(hr, FLOOR_WIN, np.median)
    settled = window_stat(hr, SETTLED_WIN, np.mean)
    return dict(
        id=str(sess_id), date=(date or "")[:19], sport=sid, cat=cat, source=source,
        dur_min=round(len(hr) / 60.0, 1), hr_avg=round(float(np.mean(block))),
        hr_max=round(float(np.max(block))), max5=max5, med10=_round_or_none(med10(clean)),
        floor=floor, settled=settled,
        climb=(round(settled - floor, 1) if floor is not None and settled is not None else None),
        nint=cls.n_work_bouts,
        above_lt2=bool(cls.above_lt2), clamp=bool(cls.hr_clamp_suspected), reps=reps,
        trace=downsample(block, tp), trace_step_s=round(len(block) / min(len(block), tp)))

def _stem_id(fp):
    """The id of a raw exercise_<id>.json is its file stem: what a reader of the published id opens."""
    return os.path.basename(fp)[len("exercise_"):-len(".json")]


def duplicate_ids(sessions):
    """{id: [date, ...]} for every id carried by more than one session."""
    dates = {}
    for s in sessions: dates.setdefault(s.get("id"), []).append(s.get("date", ""))
    return {i: d for i, d in dates.items() if len(d) > 1}


def from_export(raw_dir):
    zips = sorted(glob.glob(os.path.join(raw_dir, "*.zip")))
    if not zips: return []
    out = []
    with zipfile.ZipFile(zips[-1]) as z:
        for nm in z.namelist():
            if "training-session_" not in nm or not nm.endswith(".json"): continue
            try: d = json.loads(z.read(nm))
            except Exception as _e:
                errlog.skip("build.py: session json", _e)
                continue
            try: sid = int((d.get("sport") or {}).get("id"))
            except Exception as _e:
                errlog.skip("build.py: sport id", _e)
                continue
            label = "%s %s" % (d.get("name") or "", (d.get("sport") or {}).get("name") or "")
            kind = "run" if (sid in RUN_SPORTS or has_running_index(d)) else sport_kind(label)
            args = (hr_series(d), label, d.get("startTime", ""), sid,
                    (d.get("identifier") or {}).get("id", ""))
            if kind == "run":
                s = make_session(*args)
            else:
                if kind == "other":
                    print("build: export session sport id %s (%r) ingested as 'other'" % (sid, label.strip()))
                s = make_generic_session(*args, cat=kind)
            _keep_utc_off(s, d.get("timezoneOffsetMinutes"))     # on 196/926, all from 2016-11-24 on
            if s: out.append(s)
    return out

def from_incoming(in_dir):
    """Live exercise_*.json from the Polar fetcher: {"summary": <accesslink exercise>, "hr": [...]}."""
    out = []
    for fp in sorted(glob.glob(os.path.join(in_dir, "exercise_*.json"))):
        try: d = json.loads(open(fp).read())
        except Exception as _e:
            errlog.skip("build.py: exercise json", _e)
            continue
        ex = d.get("summary") or {}
        sport = "%s %s" % (ex.get("sport") or "", ex.get("detailed_sport_info") or "")
        kind = sport_kind(sport)
        date = ex.get("start_time") or ex.get("start-time") or ""   # /v3/exercises vs transaction shape
        hr = list(d.get("hr") or [])     # RAW: dropouts are seconds that elapsed; the makers filter
        if kind == "run":
            s = make_session(hr, sport, date, 1, _stem_id(fp))
        else:
            if kind == "other":
                # Not a silent drop: name it, so the first unfamiliar sport is a fact we can act on.
                print("build: ingesting non-run session as 'other' (sport=%r)" % sport.strip())
            s = make_generic_session(hr, sport, date, 1, _stem_id(fp), kind)
        _keep_utc_off(s, ex.get("start_time_utc_offset"))
        if s: out.append(s)
    return out

def from_apple_health(csv_path):
    """Inferred sessions from an Apple Health HR CSV (inferior devices; kept as 'unknown')."""
    if not csv_path or not os.path.exists(csv_path): return []
    try:
        import apple_health
        ss = apple_health.sessions(csv_path)
        for s in ss: s["source"] = "apple_health"        # keep provenance explicit
        return ss
    except Exception as e:
        print("apple-health: %s" % e); return []

def from_fitbit(fitbit_dir):
    """Deliberate Fitbit workouts, pre-extracted as {"summary": <exercise>, "hr": [1 Hz bpm]} by the
    Drive extractor. HR was reconstructed from the Fitbit intraday export, so these classify exactly
    like Polar runs. Running only; tagged source=fitbit. Fills the 2022-23 device gap (pre-Polar)."""
    out = []
    for fp in sorted(glob.glob(os.path.join(fitbit_dir or "", "exercise_*.json"))):
        try: d = json.loads(open(fp).read())
        except Exception as _e:
            errlog.skip("build.py: fitbit json", _e)
            continue
        ex = d.get("summary") or {}
        hr = list(d.get("hr") or [])     # RAW, as from_incoming; make_session filters
        # The Fitbit log window often runs long past the effort. Trim to the ELEVATED interval — the
        # first..last second at running HR — so duration matches real work, not the idle lead/tail.
        # Indices are into the RAW trace, so the start shift below counts dropout seconds too.
        elev = [i for i, h in enumerate(hr) if (_hr_val(h) or 0) >= 100]
        if not elev: continue
        hr = hr[elev[0]:elev[-1] + 1]
        start = ex.get("start_time", "")
        if start and elev[0]:                            # shift start to when the effort actually began
            try: start = (datetime.datetime.fromisoformat(start) + datetime.timedelta(seconds=elev[0])).strftime("%Y-%m-%dT%H:%M:%S")
            except Exception as _e:
                errlog.skip("build.py: start shift", _e)
                pass
        s = make_session(hr, ex.get("activityName") or "Run", start, 1, _stem_id(fp), source="fitbit")
        # Drop "forgot to stop the tracker" logs (near-resting HR): a real run averages well above 95.
        if s and s["hr_avg"] >= 95: out.append(s)
    return out

def build(raw_dir, out_path, in_dir=None, ah_csv=None, fitbit_dir=None):
    sessions = from_export(raw_dir)
    seen = {s["date"][:16] for s in sessions}        # dedup incoming vs export by minute-stamp
    for s in (from_incoming(in_dir) if in_dir else []):
        if s["date"][:16] not in seen:
            sessions.append(s); seen.add(s["date"][:16])
    # Gap-fillers only fill where a better source has NOTHING within 45 min. Priority: Polar > Fitbit
    # (real tracked workout, HR reconstructed) > Apple Health (inferred). Fitbit before AH so it wins.
    starts = [datetime.datetime.fromisoformat(s["date"]) for s in sessions]
    spans = [(e, e + datetime.timedelta(minutes=s.get("dur_min") or 0)) for s, e in zip(sessions, starts)]
    for s in from_fitbit(fitbit_dir) + from_apple_health(ah_csv):
        st = datetime.datetime.fromisoformat(s["date"])
        if any(abs((st - e).total_seconds()) < 2700 for e in starts): continue
        # Claim the proximity slot BEFORE the interval test below, exactly where the start-only rule
        # used to claim it. That rule admitted this candidate, so it shielded every later candidate
        # within 45 min of it; if an interval refusal removed it from `starts` too, the next candidate
        # would stop being shielded and could be ADMITTED where it used to be rejected. Keeping the
        # sequence of `starts` identical to the start-only rule's is what makes this an added refusal.
        starts.append(st)
        # Start separation does not imply disjointness: 115 of the 180 built sessions inside the belt
        # lane's span are longer than 2700 s (longest 16746 s), so a candidate 2701 s after a long
        # session's start can have no built start within tolerance and still lie wholly inside it.
        # Measured in moprox-memory/gapfill-remedy-admits-eight-second-blocks §3.
        en = st + datetime.timedelta(minutes=s.get("dur_min") or 0)
        if any(st < b and a < en for a, b in spans):
            # Expected filtering, not a fault, so it reports at info like the rest of build's summary
            # -- but it reports, because a silently dropped candidate is indistinguishable from one
            # the better source already had.
            print(f"gapfill: drop {s.get('source', '?')} {s['date']} ({s.get('dur_min')} min) - inside a recorded session")
            continue
        sessions.append(s); spans.append((st, en))
    # The classifier is only calibrated for 2026+. Everything earlier is labelled "other" until it can
    # be reviewed by hand — the physiological types (easy/tempo/…) are not trusted pre-2026.
    for s in sessions:
        if s.get("cat") == "unknown": s["cat"] = "other"     # fold the classifier's catch-all into 'other'
        # Only the RUN classifier's labels are untrusted pre-2026; ride and strength come from the
        # sport name (sport.py), which is as good in 2019 as today, so they keep their category.
        if s["date"][:4].isdigit() and int(s["date"][:4]) < 2026 and s.get("cat") not in ("ride", "strength"):
            s["cat"] = "other"; s["reps"] = []
    if not sessions: sys.exit(f"no sessions from export ({raw_dir}) or incoming ({in_dir})")
    attach_speeds(sessions)
    sessions.sort(key=lambda s: s["date"], reverse=True)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    # Stripped HERE and not in attach_speeds, which returns early when technogym_join fails to
    # import: the offset must never reach the public feed. See _keep_utc_off.
    for s in sessions: s.pop("_utc_off_min", None)
    # Readers join on `id` (the coach's find-by-id, the session-structures.json key, the raw file
    # name). A duplicate is reported and the feed still written: a shared key is latent harm, a
    # missing dashboard is live harm.
    dups = duplicate_ids(sessions)
    if dups:
        errlog.err("build.py: %d session id(s) are not unique, id-keyed readers resolve to one of them: %s" % (
            len(dups), "; ".join("%s (%s)" % (i, ", ".join(d)) for i, d in sorted(dups.items(), key=lambda kv: str(kv[0])))))
    json.dump({"generated": int(time.time()), "count": len(sessions),
               "lt1": ATH.lt1_hr, "lt2": ATH.lt2_hr,     # thresholds so the dashboard can draw them
               "sessions": sessions},
              open(out_path, "w"), separators=(",", ":"))
    by = {}; src = {}
    for s in sessions:
        by[s["cat"]] = by.get(s["cat"], 0) + 1
        src[s.get("source", "polar")] = src.get(s.get("source", "polar"), 0) + 1
    print(f"wrote {len(sessions)} sessions ({len({s.get('id') for s in sessions})} distinct ids) -> {out_path}")
    print("  cat:  " + "  ".join(f"{k}:{v}" for k, v in sorted(by.items())))
    print("  src:  " + "  ".join(f"{k}:{v}" for k, v in sorted(src.items())))

if __name__ == "__main__":
    raw = os.environ.get("POLAR_RAW", os.path.expanduser("~/projects/private-data/polar/raw"))
    inc = os.environ.get("POLAR_IN", os.path.expanduser("~/projects/private-data/polar/incoming"))
    ah  = os.environ.get("APPLE_HEALTH") or next(iter(sorted(
            glob.glob(os.path.expanduser("~/projects/private-data/apple-health/*.csv")))[-1:]), None)
    fit = os.environ.get("FITBIT", os.path.expanduser("~/projects/private-data/fitbit"))
    out = os.environ.get("OUT", "dist/data/training/sessions.json")
    build(raw, out, inc, ah, fit)
