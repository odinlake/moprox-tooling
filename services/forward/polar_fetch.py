#!/usr/bin/env python3
"""Polar fetcher: pull new exercises via AccessLink's direct **/v3/exercises** listing.

Why not exercise-transactions: that transaction model silently omits Polar Beat phone sessions
(verified live — it returns 204 while the workout exists). The direct listing returns every
exercise in Flow (device "Polar BEAT" included) and, with ?samples=true, the per-second HR inline.

For each new exercise with >=10 min of per-second HR we run the coach and post a chart + commentary
to Telegram. Every exercise's raw {summary, hr} is stored under private-data/polar/incoming so the
dashboard updater ingests it.

Dedup + no-history-spam: a seen-set (polar-seen.json) tracks processed ids. On a cold start the
90-day back-catalogue is stored raw and marked seen, but only exercises uploaded within
FRESH_WINDOW_H are actually posted — so today's workout posts while 90 days don't flood the DM.
"""
import calendar, json, os, re, sys, tempfile, time, urllib.error, urllib.request
from pathlib import Path
# Import from the tree THIS file runs from. These lines used to name ~/projects/moprox-tooling, the
# shared DEVELOPMENT checkout, so production ran /opt's polar_fetch against month-old dev copies of
# tg/run/convo/analysis. When 0815073 added `import wattbike` the dev tree did not have it yet, and
# every run failed for four hours (2026-09-25 15:20-19:30 BST) until someone happened to pull there.
TREE = [Path(__file__).resolve().parents[1] / d for d in ("agents", "forward", "training", "lib")]
for _d in TREE:
    sys.path.insert(0, str(_d))
import errlog
from arrival import stored_at   # the one arrival clock, shared with technogym_fetch (lib/arrival.py)
# errlog stays OUTSIDE the guard below: it has no dependency of its own, and it is what reports a
# failure of the rest, so it cannot be inside what it reports on.
#
# Why the guard. On 2026-09-25 this file died on EVERY run from 14:20:18Z to 18:30:07Z — ~50
# invocations over 4.2 h — with `ModuleNotFoundError: No module named 'wattbike'` raised at the
# `import wattbike` line. That cause was filed at PRIORITY=6: an uncaught exception reaches journald
# through Python's default excepthook, which writes an un-prefixed traceback to stderr, and journald
# files un-prefixed stderr at info. The only err-level record each death left was systemd's generic
# `Failed to start polar-fetch.service`, which names nothing. logscan raised 5 incidents about the
# episode and every one of them said "logged BELOW err level, so a priority query does not see
# them" — the estate could see that polar-fetch was dead and could not see why.
#
# The sys.path half of THAT episode is already fixed above. This guard is for the next one: these
# seven imports pull in the coach runner, the Wattbike pull, the classifier, Telegram and the
# analysis stack, each with transitive third-party dependencies, and a failure of any of them stops
# Polar ingest completely. `raise` is kept, so the traceback and the non-zero exit are unchanged and
# the unit-failed incident still fires — this only stops the sentence that explains it from being
# filed below the level anything queries. Same idiom as godnattkvart.py and docwatch.py.
#
# The sentence names WHICH LAYER died, because that is the one thing the reader cannot get from the
# traceback's own wording and it decides where they go next: a module of this repo is a bad commit
# to revert, a third-party one is an install missing on this host. It used to say "an intra-tree
# import failed" for both, which is false of exactly the case the paragraph above enumerates — and
# live today on claude-loop, where `import tg` dies on telegramify_markdown (2 red files in
# scripts/run-tests.py). In the tree = findable on the TREE dirs put on sys.path above.
def _import_fault(exc):
    """What to call the import that killed the fetcher: which LAYER the reader should go look at."""
    if isinstance(exc, ImportError):      # the import did not RESOLVE, so `name` IS a module name
        name = getattr(exc, "name", None) or ""
        top = name.split(".")[0]
        if not top:
            return "an import failed"
        if any((d / (top + ".py")).exists() or (d / top / "__init__.py").exists() for d in TREE):
            return "intra-tree import %s failed" % name
        return "third-party dependency %s is not installed on this host" % name
    # Anything else reaching this `except Exception` means the module was FOUND and its own top
    # level raised. Only ImportError's `name` is a module; NameError and AttributeError carry the
    # missing SYMBOL in that same attribute (3.10+), so reading it here reported a typo in one of
    # these seven files as a missing third-party package — wrong layer, and a sentence the shipped
    # one got right. The layer is where the traceback actually ends instead.
    tb, where = exc.__traceback__, ""
    while tb is not None:
        where, tb = tb.tb_frame.f_code.co_filename, tb.tb_next
    for d in TREE:
        if where.startswith(str(d) + os.sep):
            return "intra-tree module %s failed while loading" % Path(where).stem
    return "an import failed"


try:
    from run import run_agent
    import strap_health          # is the chest-strap battery going? (see its docstring)
    import wattbike              # ride data pull, started early and joined before coach
    import sport                 # run | ride | strength | other: one classifier for every stage
    import tg
    import convo
    from analysis import Athlete, analyse_safe
except Exception as e:
    errlog.err("polar_fetch: %s — the fetcher cannot run at all" % _import_fault(e), e)
    raise

POLAR_ENV = Path.home() / ".config/claude-dev/polar.env"
INCOMING  = Path.home() / "projects/private-data/polar/incoming"
SEEN      = Path.home() / ".local/share/moprox/polar-seen.json"
MIN_HR_SECONDS = 600          # 10 min — the coach gate
FRESH_WINDOW_H = 6            # only post exercises uploaded within this many hours (no history spam)
BASE = "https://www.polaraccesslink.com"
ATHLETE_JSON = Path.home() / "projects/private-data/agents/coach/athlete.json"
ATH = Athlete.load(ATHLETE_JSON)   # canonical physiology the coach owns (falls back to defaults)

def env():
    d = {}
    for ln in POLAR_ENV.read_text().splitlines():
        if "=" in ln and not ln.startswith("#"):
            k, v = ln.split("=", 1); d[k] = v.strip()
    return d

def api(path, tok):
    url = path if path.startswith("http") else BASE + path
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + tok, "Accept": "application/json"})
    try:
        r = urllib.request.urlopen(req, timeout=40)
        return r.status, (json.load(r) if r.status == 200 else None)
    except urllib.error.HTTPError as e:
        return e.code, None

def declared_seconds(ex):
    """How long POLAR says the session was (ISO-8601 `PT#H#M#S`), which is independent of how many
    HR samples arrived — the only number here that is. Returns None when the field is absent or
    unparseable, never a guess: its one use is deciding whether a short HR series means a short
    session or a lost one, and a guessed length would answer that question with nothing behind it."""
    m = re.fullmatch(r"P(?:(\d+)D)?T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?",
                     str(ex.get("duration") or ""))
    if not m or not any(m.groups()):
        return None
    d, h, mi, s = m.groups()
    return int(d or 0) * 86400 + int(h or 0) * 3600 + int(mi or 0) * 60 + float(s or 0)

def hr_from(ex):
    """Per-second HR from an exercise's inline samples (sample_type 0, recording_rate 1)."""
    for smp in ex.get("samples") or []:
        if str(smp.get("sample_type")) == "0" and int(smp.get("recording_rate") or 1) == 1:
            return [float(v) for v in (smp.get("data") or "").split(",") if v and v != "null"]
    return []

def load_seen():
    try: return set(json.loads(SEEN.read_text()))
    except Exception: return set()

def save_seen(s):
    SEEN.parent.mkdir(parents=True, exist_ok=True)
    SEEN.write_text(json.dumps(sorted(s)))

# AccessLink sample_type -> a name we can read two years from now. Only 0 (HR) has ever appeared
# here, because the athlete records with a chest strap and no other sensors — but a bike with a
# power meter or cadence sensor would start filling the rest in, and a stored file that names them
# is one that needs no migration when it does. Unknown types are kept under their raw integer
# rather than dropped: capture first, understand later.
SAMPLE_NAMES = {"0": "hr", "1": "cadence", "2": "altitude", "3": "power", "4": "speed",
                "5": "distance", "6": "temperature", "7": "moving_type", "8": "rr"}

def samples_by_name(ex):
    """Every sample series the exercise carries, keyed by name. Recording rate is kept alongside,
    because a 5 s series and a 1 s series are not interchangeable and the difference is invisible
    once the numbers are in a list."""
    out = {}
    for smp in ex.get("samples") or []:
        st = str(smp.get("sample_type"))
        name = SAMPLE_NAMES.get(st, "type_%s" % st)
        vals = [None if (v == "" or v == "null") else float(v)
                for v in (smp.get("data") or "").split(",")] if smp.get("data") else []
        out.setdefault(name, []).append({"rate_s": int(smp.get("recording_rate") or 1),
                                         "n": len(vals), "data": vals})
    return out

def store_raw(ex, hr):
    """Store EVERY exercise, every sport, whole. `hr` stays a top-level key for the readers that
    already expect it; `samples` is the lossless view. Operator instruction 2026-08-27: capture
    everything now so the analysis can be revised backwards later.

    Built in a temporary file beside the target and moved in with os.replace(), which is atomic, so
    the destination only ever holds a whole exercise. Writing in place truncated the file FIRST and
    then refilled it over several write() syscalls (these are 45-60 kB), and this function is
    re-entered for the SAME exercise on every retry -- 5ebbBM6B was re-fetched and re-stored through
    an 11 h credential outage on 2026-09-07 -- so the window was not rare, and it sat open on a
    file git tracks. Two readers are in it: private-data-sync runs `git add -A` on this tree every
    15 min and would commit whatever prefix was on disk, and a crash or restart mid-write left that
    prefix as the ONLY copy, destroying an exercise Polar's 90-day listing may no longer serve.
    A failed write is re-raised unchanged, and the temporary is removed first because the same
    sweeper would otherwise commit the debris. Staging and then copying BACK over the destination
    would re-open the same window: the move must be the rename, not a second write.

    `stored_at` is the instant the exercise FIRST entered the archive, UTC with +00:00, from
    lib/arrival.py (the convention is in its docstring). A re-store on retry keeps the first value;
    until 2026-12-04 this wrote the host's naive local clock and restamped it every time."""
    INCOMING.mkdir(parents=True, exist_ok=True)
    fid = re.sub(r"[^A-Za-z0-9_-]", "_", str(ex.get("id") or ex.get("start_time", "ex"))[:40])
    dest = INCOMING / ("exercise_%s.json" % fid)
    rec = {"summary": ex, "hr": hr, "samples": samples_by_name(ex)}
    at = stored_at(dest)         # read BEFORE the temp file exists and before dest is replaced
    if at is not None:
        rec["stored_at"] = at    # last key, so the file tail keeps its shape
    fd, tmp = tempfile.mkstemp(dir=str(INCOMING), prefix="." + dest.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(rec, f, separators=(",", ":"))
        os.chmod(tmp, 0o644)     # write_text() made these world-readable; mkstemp() makes them 0600
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise

def upload_age_h(ex):
    up = (ex.get("upload_time") or "")[:19]            # e.g. 2026-06-24T11:40:40 (Z/UTC)
    try: return (time.time() - calendar.timegm(time.strptime(up, "%Y-%m-%dT%H:%M:%S"))) / 3600.0
    except Exception: return 0.0

# What kind of session is this? Decided in ONE place for every stage: services/training/sport.py.
def sport_kind(ex):
    """'run' | 'ride' | 'strength' | 'other' — 'other' is ingested too, never dropped."""
    return sport.kind(sport.ex_label(ex))

# What coach must be told when the session is not a run. athlete.json's LT1 / LT2 / max are RUNNING
# numbers; cycling HR runs roughly 5-10 bpm lower for the same relative effort, so applying them to
# a ride under-reads every intensity. The caveat quotes them from the loaded ATH (see caveat()
# below), never as typed digits: a literal here would keep stating the old numbers, attributed to
# athlete.json, after coach edits that file. The ATTRIBUTION follows the load too (%(phys_from)s),
# because ATH is the generic defaults whenever that file cannot be read and those defaults are a
# snapshot of it — so quoting the values alone said "athlete.json" just as confidently when the
# file was absent or corrupt. We do not have cycling thresholds yet and are
# not inventing them — coach is told to report what is measurable and to name what it would need.
RIDE_CAVEAT = """

THIS IS NOT A RUN — sport is %(sport)s.
- LT1 %(lt1)g, LT2 %(lt2)g, max %(max)g (%(phys_from)s) are RUNNING physiology. Cycling HR runs ~5-10 bpm LOWER at
  the same relative effort, so those thresholds UNDER-read a ride. Do NOT apply them as zones and do
  NOT report a running session type (easy/tempo/vo2max) for this session.
- The computed classification above is the RUN classifier's output and is included only so you can
  see what it said. Treat it as unreliable for this sport.
- Report what IS measurable and sport-neutral: duration, HR range, 5-min max, drift, recovery shape,
  and comparison with this athlete's OTHER sessions of the SAME sport if any exist.
- Say plainly what you would need to read rides properly (a cycling threshold set, and power/cadence
  which Polar only receives if the bike is paired as a sensor). Do not guess it into existence.
- No cycling baseline exists yet, so early rides are a baseline being built, not a performance to
  judge. Say so rather than filling the gap with running-shaped conclusions.
"""

# Strength arrives from Polar as sport OTHER / detailed STRENGTH_TRAINING. Its HR is set-and-rest,
# not a steady effort, so running zones and the run classifier say nothing about it. The movements
# themselves live in the resistance log (private-data/training/strength.jsonl, via strength_note.py),
# which has the sets and loads the HR trace cannot show.
STRENGTH_CAVEAT = """

THIS IS A STRENGTH SESSION — Polar sport %(sport)s.
- Do NOT apply running thresholds as zones or report a running session type; the computed
  classification above is the RUN classifier's output, shown only for completeness. Ignore it.
- The HR trace is intervals of sets and rests. Read it as cardiovascular load only: duration, HR range,
  how high the set peaks went and how fast HR fell between sets.
- The actual work (exercises, sets, reps, kg) is in the resistance log,
  ~/projects/private-data/training/strength.jsonl (logged with strength_note.py). Use today's rows if
  there are any; if there are none, say so and ask Mikael what he did, rather than guessing from HR.
- Chart it with your block chart (lib/fits.py plot_blocks), not an endurance chart.
- Compare with his OTHER strength sessions, not with runs.
"""

# Anything the estate does not recognise yet: say what Polar called it and stay sport-neutral.
OTHER_CAVEAT = """

THIS IS NOT A RUN, and the estate does not recognise the sport — Polar calls it %(sport)s.
- Running thresholds and the run classifier do not apply; the computed classification above is shown
  only for completeness. Report what is sport-neutral: duration, HR range, 5-min max, recovery shape.
- Name the sport as Polar did, and say if this sport needs its own handling in the estate.
"""

CAVEAT = {"ride": RIDE_CAVEAT, "strength": STRENGTH_CAVEAT, "other": OTHER_CAVEAT}

def caveat(kind, label, ath=None):
    """The non-run caveat for `kind`, with the sport label and the physiology athlete.json holds
    NOW (ATH, as loaded at start-up) rendered in. One named-placeholder dict for every template.

    `phys_from` attributes those three numbers, per key, because `ath` may not have come from
    athlete.json at all: Athlete.load falls back to defaults that are a 2026-06-24 snapshot of that
    file, so the values cannot say on their own. Without it the ride caveat named the file as the
    source in all five states of it — live, edited, half-written, corrupt, absent — and the
    sentence coach received was byte-identical in the last three to a successful load
    (moprox-memory/ride-caveat-ath-render-fallback-residual). A half-written file is the case worth
    naming per key: it renders a mixture, one value the file supplied and two from the defaults."""
    ath = ath or ATH
    quoted = {"lt1": "LT1", "lt2": "LT2", "max": "max"}     # placeholder -> how it reads in the text
    absent = [shown for k, shown in quoted.items() if f"{k}_hr" not in ath.sourced]
    if not absent:
        phys_from = "from athlete.json"
    elif len(absent) == len(quoted):
        phys_from = ("NOT from athlete.json — it supplied none of them, so these are the analysis "
                     "engine's generic defaults, not his measured thresholds")
    else:
        tail = ("those are the analysis engine's generic defaults, not his measured thresholds"
                if len(absent) > 1 else
                "that is the analysis engine's generic default, not his measured threshold")
        phys_from = ("from athlete.json except %s, which it did not supply — %s"
                     % (" and ".join(absent), tail))
    return CAVEAT[kind] % {"sport": label, "lt1": ath.lt1_hr, "lt2": ath.lt2_hr, "max": ath.max_hr,
                           "phys_from": phys_from}

def strap_check(ex, hr):
    """Put this session on the strap's battery clock; return the line coach must relay, or "".

    Called from main() for EVERY ingested exercise, ahead of the posting gates: the clock counts
    use, and whether a session is worth a post says nothing about whether it drained the cell. Run
    from inside post_session, MIN_HR_SECONDS and FRESH_WINDOW_H silently set the clock's denominator
    (moprox-memory/strap-clock-fed-by-the-posting-gate.md).

    A session with no HR at all is left out: whether it drains the cell is not known, and an empty
    trace is not a clean one. The gate in main() is what reports it."""
    if not hr:
        return ""
    # A dropout second is not physiology, and coach must not fit a curve through it or explain it as
    # fatigue. See services/training/strap_health.py for what the trace can and cannot show (it
    # detects the failure; it does not promise to predict it). It needs the sport because it only
    # judges a run.
    try:
        _, level, msg = strap_health.record(ex.get("start_time") or "", hr, sport.ex_label(ex))
        if level != "ok":
            return ("\n\nSTRAP HEALTH (%s): %s\nSay this to Mikael IN THE POST — one clear "
                    "line, at the top if the level is 'replace', and do NOT read the affected "
                    "seconds as physiology.\n" % (level.upper(), msg))
    except Exception as e:
        errlog.err("polar_fetch: strap health check", e)     # never blocks the session read
    return ""

def post_session(ex, hr, wb=None, strap_line=""):
    """A new workout came in. Coach OWNS the post: it builds its OWN light-mode chart and sends ONE
    Telegram message — the chart with the read written into its caption (its firm standing rule; no
    separate chart, no separate text). The pipeline no longer draws a chart or sends any commentary
    of its own; it just hands coach the computed analysis + the recent conversation (so coach applies
    the latest feedback) and lets the expert do the rest.

    The ONE exception is the receipt below. Coach still owns the session post; this is an
    acknowledgement, not commentary, and must never grow into a second opinion."""
    dur_min = len(hr) / 60.0
    clean = [h for h in hr if 30 < h < 220]
    # Immediate receipt. Coach takes 3-7 min to produce its read (charting-library work can push the
    # tail out), during which a synced session otherwise sits completely silent. Plain and factual —
    # no classification, no numbers coach is about to interpret — so it reads as "received, working
    # on it" and cannot be mistaken for the read itself. Tagged #polar (operator, 2026-08-14: every
    # message carries a handle): a DIFFERENT handle from #coach serves that same separation better
    # than no handle did, since an untagged message is the one nobody can attribute at all.
    # Best-effort: a Telegram failure here must never stop the handoff to coach.
    try:
        # The estate's own word when it knows the sport, else what Polar called it: "strength
        # training", never the bare "other" (operator, 2026-09-30).
        name = sport.display(ex)
        if clean:
            tg.send("Got %.0f min %s session, HR %d to %d. Pinging coach…"
                    % (dur_min, name, min(clean), max(clean)), agent="polar")
        else:
            tg.send("Got %.0f min %s session. Pinging coach…" % (dur_min, name), agent="polar")
    except Exception as e:
        print("polar: receipt failed (continuing to coach): %s" % e)
    res = analyse_safe(clean, dur_min, ATH, ex.get("sport") or "")
    cls = res["classification"]; m5 = res.get("five_min_max")
    fid = re.sub(r"[^A-Za-z0-9_-]", "_", str(ex.get("id") or ex.get("start_time", "ex"))[:40])
    kind = sport_kind(ex)
    summary = {"exercise_id": ex.get("id"), "raw_file": str(INCOMING / ("exercise_%s.json" % fid)),
               "sport": ex.get("sport") or "", "polar_sport": sport.polar_label(ex), "sport_kind": kind,
               # For a non-run the run classifier's label is not a finding, so it is reported as
               # what it is rather than promoted into the `cat` field readers trust.
               "cat": cls.session_type if kind == "run" else kind,
               "run_classifier_said": cls.session_type if kind != "run" else None,
               "date": (ex.get("start_time") or "")[:19],
               "dur_min": round(dur_min, 1), "n_work_bouts": cls.n_work_bouts,
               "five_min_max": round(float(m5)) if m5 == m5 else None,
               "above_lt2": bool(cls.above_lt2), "clamp": bool(cls.hr_clamp_suspected)}
    # Join the Wattbike pull started back in main(). It has been running in parallel through the
    # strap check, the receipt and the analysis, so by now it has usually already landed and this
    # costs nothing. Bounded either way: if the Hub is being slow, coach goes ahead without it
    # rather than sitting on a finished read (operator, 2026-09-25). Returns "" for a non-ride.
    wb_line = wattbike.join_line(wb)
    prompt = (
        "A new training session just came in. Computed classification (a hint — the raw per-second HR "
        "is in `raw_file` as {summary, hr}; recompute/refit from it as you see fit, you're the "
        "expert):\n%s\n\n"
        "Post it to Mikael the way you always do: build your light-mode chart per your standing "
        "per-type spec and send it YOURSELF (tg.send_photo) as ONE message with the whole read "
        "written into the caption. That single chart-with-caption post IS the entire reply — no "
        "separate chart, no separate text, no preamble or follow-up. Reuse and maintain your own "
        "charting library (see your CLAUDE.md), not throwaway /tmp scripts. Apply anything relevant "
        "from the recent conversation below.%s%s\n\nRecent conversation:\n%s"
        % (json.dumps(summary), strap_line + wb_line,
           "" if kind == "run" else caveat(kind, sport.polar_label(ex)),
           convo.transcript(16)))
    run_agent("coach", prompt, timeout=600)   # coach sends its own single post; nothing else is sent
    return cls.session_type if kind == "run" else kind

def main():
    tok = env()["POLAR_ACCESS_TOKEN"]
    st, lst = api("/v3/exercises", tok)
    if st != 200 or lst is None:
        # The listing answering NO is the other way a run ingests nothing, and it was the quiet
        # one. The guard at the bottom of this file covers the path where api() *raises* -- a
        # transport fault, which escapes as URLError because api() catches HTTPError only -- and
        # that path also exits non-zero, so systemd files "Failed to start" at err and the incident
        # queue gets a unit-failed. This branch is its opposite: the API answered, it answered no,
        # the process exits 0, and nothing above info level records that a run ingested nothing.
        #
        # Measured on claude-dev 2026-09-23: this listing returned 503 on 33 consecutive runs from
        # 05:05:00Z to 07:45:07Z -- 2.67 h, 313 s max inter-arrival against a 5 min timer, so no
        # run missed, and 0 successful listings inside the span. All 33 printed this sentence at
        # PRIORITY=6. The box's err-level lines that day: 10, none naming polar; logscan raisings:
        # 2, neither this unit. 16.5x the runs and 10.4x the duration of the DNS episode that got
        # the guard below, filed nowhere. 2.67 h is also 44.5% of FRESH_WINDOW_H, the window whose
        # expiry drops a workout from the posting path.
        errlog.err("polar: /v3/exercises returned %s -- no exercise was ingested this run" % st)
        return
    seen = load_seen(); posted = 0
    print("polar: %d exercises listed; %d seen" % (len(lst), len(seen)))
    for summ in lst:
        eid = str(summ.get("id") or "")
        if not eid or eid in seen: continue
        st2, ex = api("/v3/exercises/%s?samples=true" % eid, tok)
        if st2 != 200 or not ex:
            print("polar: fetch %s -> %s" % (eid, st2)); continue
        # EARLIEST possible start: the instant we know this is a ride, and before any of the work
        # below. It runs in parallel with the raw store, the gates, the receipt, the strap check and
        # the analysis, and is joined inside post_session just before coach is invoked. Started even
        # for sessions that will not be posted (backfills, sub-gate rides): the data is worth having
        # regardless, and the fetcher skips what it already holds.
        wb = wattbike.start() if sport_kind(ex) == "ride" else None
        hr = hr_from(ex); store_raw(ex, hr)
        strap_line = strap_check(ex, hr)     # before the gates: they decide posting, not use
        mins = len(hr) / 60.0
        # seen is added at each TERMINAL outcome only. It used to be set next to store_raw, above,
        # which meant a workout whose post threw was recorded as handled and never retried or
        # posted again — a transient Telegram failure turned into permanent, silent loss of the
        # session. Deciding not to post is terminal; failing to post is not.
        if len(hr) < MIN_HR_SECONDS:
            # Two different facts used to print the same sentence, at info, and that sentence
            # describes the HR SERIES ("%.0f min HR") while reading as if it described the session.
            # Measured on the live raw store 2026-10-01 (69 exercises): 68 carry HR for >=98% of the
            # duration Polar declares for them, and the one that does not is exercise 5ZMRgqeA — a
            # RUNNING session declared PT2883S, i.e. 48 min, with ZERO HR samples. It was reported
            # as "stored, 0 min HR — below coach gate" and added to `seen`, so a 48-minute run left
            # the pipeline with no post, no receipt, no strap-health record and nothing above info,
            # looking in the journal exactly like 0KbQm6G1 the next day — a real 463 s session whose
            # 465 samples are complete and which belongs below the gate. One is a short workout; the
            # other is a lost one, and the gate is the last place either is mentioned.
            #
            # Only for sessions this run was otherwise about to post: the backfill branch below is
            # info for everything, so erring here on a 90-day cold start would be a burst about
            # losses nobody could have acted on. Terminal either way, so this is one line per
            # exercise, ever.
            declared = declared_seconds(ex)
            if (declared is not None and declared >= MIN_HR_SECONDS
                    and upload_age_h(ex) <= FRESH_WINDOW_H):
                errlog.err("polar: %s is a %.0f min %s session carrying only %d s of HR — nothing "
                           "to read, so no post and no retry; raw is stored, the samples are not "
                           "coming (check the strap, and the watch's recording rate)"
                           % (eid, declared / 60.0, ex.get("sport") or "unknown sport", len(hr)))
            else:
                print("polar: %s stored, %.0f min HR — below coach gate" % (eid, mins))
            seen.add(eid); continue
        if upload_age_h(ex) > FRESH_WINDOW_H:
            print("polar: %s stored (backfill) — not posting" % eid)
            seen.add(eid); continue
        try:
            cat = post_session(ex, hr, wb, strap_line); posted += 1
            print("polar: POSTED %s (%s, %s, %.0f min)" % (eid, ex.get("sport"), cat, mins))
            seen.add(eid)
        except Exception as e:
            # Left OUT of seen so the next run retries. Note the retry is still subject to
            # FRESH_WINDOW_H above, so a failure that outlives the window stops being postable —
            # the raw data is kept either way, and this err is now the thing that says so.
            errlog.err("polar: posting exercise %s failed — left unposted, will retry next run" % eid, e)
    save_seen(seen)
    # The pull started in the loop above is joined inside post_session on the posting path and
    # NOWHERE else: it is a daemon thread, and three of the four exits (below the HR gate, a
    # backfill, post_session raising) return with it alive, so the interpreter kills it where it
    # stood and the ride's per-revolution data never lands -- while `seen`, just saved, has
    # already recorded two of those rides as handled, so no later run starts a pull for them
    # either. Costs this run nothing it was not already going to spend: start() is single-flight
    # so there is one thread, and the wait draws on the same WATTBIKE_JOIN_S budget join_line()
    # drew on, so the posting path is unchanged and a hung pull is waited for once, not twice.
    wattbike.drain()
    print("polar: done; posted %d" % posted)

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # The import guard at the top of this file covers the imports and nothing else, and its own
        # comment says it "is for the next one". The next one did not come through an import.
        #
        # Measured on claude-dev 2026-10-27: a DNS episode on this box — `Temporary failure in name
        # resolution` in eight units between 01:29:51Z and 02:49:41Z — killed this unit on both of
        # the runs it had inside it, 01:32:10Z and 01:37:10Z. `urlopen` raised `URLError` in api(),
        # which catches HTTPError only, correctly, since a name-resolution failure is not an HTTP
        # answer; it escaped main() uncaught from the `api("/v3/exercises", tok)` on its first line.
        # Python's default excepthook wrote the traceback to stderr with no `<N>` prefix, so journald
        # filed every one of the 60 rows that invocation left under this unit at PRIORITY=6 — a
        # `priority=5` query over the unit returns nothing it wrote — and the only err-level record
        # either death left was init.scope's generic "Failed to start polar-fetch.service".
        #
        # docwatch.service is the control, and it is a live one: it died in the SAME outage four
        # minutes earlier, 01:31:07Z, on the same unresolvable-name fault, and because it has this
        # guard it left `docwatch: died before it finished filing: TransportError: Unable to find
        # the server at oauth2.googleapis.com` at err. A transient outage, an expired token and a
        # Polar API change are three different repairs; a `priority=3` query could tell them apart
        # for docwatch that night and could not for this file.
        #
        # `raise` is kept, so the traceback and the non-zero exit are unchanged and the unit-failed
        # incident still fires — this only stops the sentence that explains it from being filed
        # below the level anything queries. Same idiom as docwatch.py and godnattkvart.py.
        errlog.err("polar_fetch: the run died before it finished — Polar ingest did not complete "
                   "and the seen-set was not saved", e)
        raise
