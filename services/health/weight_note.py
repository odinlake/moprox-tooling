#!/usr/bin/env python3
"""Append one body-weight reading to the operator's weight log (private-data/health/weight.jsonl).

WHY THIS EXISTS
  The log was hand-written by coach and had no sub-day field: `date` is a bare day, and the clock
  went into the note as prose ("logged 06:12") on 26 of its first 30 rows. Anything reading the
  file by field saw every row at midnight (i-20261125-201202). This writer stamps `ts` on every
  row, unconditionally, the way health_note.py does for hints.jsonl.

  `ts` is WHEN THE ROW WAS RECORDED (what "logged HH:MM" meant), full ISO with the zone offset.
  There is no flag to set it. Do not type the clock into --note.

RULES OF USE (see also private-data/health/README.md, "weight.jsonl")
  - --time: GO BY THE CLOCK unless the operator said which weigh-in it was (his standing rule,
    2026-12-08). Leave --time out and a reading logged for today is labelled from the local hour:
    before CLOCK_EVENING_FROM (12:00) `morning`, from it `evening`, and the row carries
    "time_from_clock": true. If he says otherwise, pass --time; if it later turns out wrong, AMEND
    it with --supersedes ROW --time <right one>. A past --date has no clock to go by: pass --time,
    or `unknown` (written as null) if he did not say.
  - Which scale is primary, and what "reference" means, is ONE rule: is_reference() below. The
    HD-395 (`scale: tanita, model: HD-395`) is the PRIMARY series from PRIMARY_SWITCH, 2026-11-26
    21:37 UTC, when the operator retired the Salter (its memory hold, reproduced); the Salter was
    primary before. "reference": true means "not of the series that was primary when the
    WEIGH-IN was taken, leave out of means". A row's side of the switch is its `ts` (recorded
    within minutes of the reading); a row with no ts is before it. A CORRECTION (--supersedes,
    --retract) is the same weigh-in restated, so it takes its side of the switch from the row it
    corrects, not from when it was typed (i-20261208-174127).
      * `--scale` defaults to `tanita`, `--model` to HD-395: a bare call logs the live scale, with
        no "reference".
      * `--model BC-730` (the old Tanita) and `--scale salter` (the retired scale; accepted, with
        a line on stderr) are written with "reference": true.
      * With --supersedes and NEITHER --scale NOR --model, the new row keeps the corrected row's
        scale and model (a row with no `scale` is the Salter): correcting a pre-switch Salter
        reading writes `scale: salter`, no model, no "reference". Passing --scale or --model on
        a correction still wins; that is how a wrong-scale row is fixed. Nothing else is kept:
        --date still defaults to TODAY, so a correction of an earlier day's row must pass --date.
      * Known and accepted: a FIRST-TIME late report of a pre-switch Salter reading (no
        --supersedes, --date before the switch) is still written "reference": true, because its
        only instant is its `ts`.
      * --live and --show print "reference" from the rule, NOT from the file. The 23 HD-395 rows
        recorded between the switch and this change (ts 2026-11-26T21:37:37 .. 2026-12-08T06:26:14,
        the last of them the log's newest row at the time) carry a legacy "reference": true in the
        raw file, from when every Tanita row got one; the views do not show it. They were not
        rewritten: a row's rid is a hash of its content. So "drop the reference and exclude rows"
        is right on --live output and wrong on the raw file (i-20261208-130915).
  - Every Tanita row carries "model", written here without being asked: HD-395 (the current
    Tanita, TANITA_MODELS[0]) unless `--model BC-730` says the old one was used. Do not put the
    model in --note. The Salter's model is not on record: its rows have no "model", and --model
    with the Salter is refused (i-20261126-071240).
  - --approx is for a figure the operator quoted from memory, not a scale reading.
  - --exclude REASON marks a reading that is real but must be left out of means and trends,
    e.g. `--exclude illness` (fever, not eating or drinking normally). REASON is one short
    lowercase token, written as "exclude": "<reason>"; the detail goes in --note. Do not mark
    this in the note's prose ("ILL"): nothing reads that (i-20261125-210927).
  - Append-only. One call, one row. A wrong row is never edited or deleted; it is corrected by a
    later row that NAMES it, the way health_note.py does it:
      --supersedes ROW   this call's reading replaces ROW (wrong kg, wrong --time, wrong date)
      --retract ROW      ROW should not exist at all (a duplicate, a figure he never gave)
    ROW is the `rid` printed when a row is appended, a prefix of it, or the row's `ts`.
    A correction written as prose in --note or in the README is read by nothing.
  - READ the log with `--live` (corrected rows dropped) or `--show` (everything, labelled), not
    with tail/cat: the raw file still holds every superseded row.
  - A clock that contradicts --time is refused, for a reading logged for today: `morning` after
    15:00 or `evening` before noon. That is a question for the operator, not a guess; if he
    confirms, repeat with --reported-late. (2026-12-07: an evening 72.9 sent at 21:36 was logged
    as that morning's, and there was no way to take it back.) "Today" is the RESOLVED date:
    `--date <today>` is refused exactly as no --date is; only a past --date is exempt, and a future
    --date is refused outright, at any hour (i-20261208-090633). A row that
    got past the refusal with --reported-late carries "reported_late": true, so the confirmation
    is readable in --live/--show (i-20261208-080948).
  - "reported_late" marks a CONFIRMATION, not lateness. A past-dated row is a late report by
    construction and never meets the guard: it carries the field only if --reported-late was
    passed with it, and rows written before i-20261208-101102 never do. To find late reports
    among past-dated rows, compare `date` with the day of `ts`; do not read the field's absence
    there as "on time".

  weight_note.py --kg 73.3                      # today; morning/evening from the clock
  weight_note.py --kg 73.4 --time morning
  weight_note.py --kg 73.8 --time morning --model BC-730 --note "same weigh-in, on the old Tanita"
  weight_note.py --kg 72.4 --time morning --exclude illness --note "fever 38 C since yesterday"
  weight_note.py --kg 72.9 --time evening --supersedes 3fa9c1d20b7e --note "was logged as morning"
  weight_note.py --retract 2026-12-07T21:36:56+00:00 --note "duplicate of the evening row"
  weight_note.py --live | tail -5
"""
import argparse, hashlib, json, os, re, sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog

LOG = Path(os.environ.get("WEIGHT_LOG",
                          Path.home() / "projects/private-data/health/weight.jsonl"))

KG_MIN, KG_MAX = 40.0, 150.0

# The same gate as health_note.py's, on the same field, for the log next to it. `agent` is this
# row's only provenance key and took whatever the caller typed; this log has not forked and the
# only reason is that its one documented invocation spells out `--agent coach`, while both logs
# are written by the same session. On 2026-11-25 the coach session started typing its PERSONA name --
# `--agent odinlake-ai-coach`, which is what dev-launch.sh's prompt and agents/coach/CLAUDE.md
# call it -- in place of its agent id, mid-episode and inside one session instance. The live
# illness runs to 14 rows: 3 under `coach` (reading as over on the morning of the 25th) and 11
# under the new spelling (missing the onset row and the 38 C reading), so NEITHER spelling
# returns the episode. moprox-memory/health-hints-writer-identity-forked.
#
# TWO registries, because neither half is this estate's vocabulary on its own and a gate on one
# half is a regression. `private-data/agents/<id>/` is where a NAMED agent has its directory --
# coach, analyst, burndown and nine others. The three shared-context dev sessions are not there:
# moprox-dev@.service exports AGENT_ID=%i, and one|two|three share one working directory and one
# memory dir, so they have no directory of their own (services/sessions/README.md). They are this
# log's 2nd and 3rd most prolific writers -- `one` 16 rows, `two` 8 of 132 -- so a gate reading
# only the directories would refuse the dev sessions their OWN exported id and drop the
# observation. The instances are declared by the unit files beside this script, which is where
# %i comes from.
#
# "unknown" stays legal. It is not a claim about a writer; it is the absence AGENT_ID leaves when
# nobody exported one, exactly as `date_source: unknown` is the absence of a date's provenance,
# and refusing it would cost a hand-run its observation to protect a field nothing reads yet.
# Read from Path.home() and NOT from LOG, which $WEIGHT_LOG moves for the tests: the registry
# is a property of the estate, not of wherever the log was pointed.
WHO = "weight_note"
AGENT_DIRS = Path.home() / "projects/private-data/agents"
SESSION_UNITS = Path(__file__).resolve().parents[1] / "sessions"
UNKNOWN_AGENT = "unknown"

# The first entry is the Tanita in use and the default. When the reference device changes
# again, add the new model at the front: nothing else needs to change.
TANITA_MODELS = ("HD-395", "BC-730")

# The instant the operator retired the Salter and the HD-395 became the primary series. The first
# HD-395-only row is ts 2026-11-26T21:37:37+00:00; the last paired morning is 06:19:32 that day.
PRIMARY_SWITCH = datetime(2026, 11, 26, 21, 37, tzinfo=timezone.utc)
PRIMARY_MODEL = TANITA_MODELS[0]


def is_reference(row, rows):
    """True if `row` is NOT of the series that was primary when its weigh-in was taken.

    The one place this is decided: the writer stores "reference" from it and --live/--show print
    it from it, whatever the raw row says. The instant is the row's `ts`, EXCEPT for a correction:
    a row with `supersedes` is the same weigh-in restated, so it takes the `ts` of the root of its
    supersedes chain in `rows` (the log), not the moment the correction was typed
    (i-20261208-174127). Scale and model are always read from the row itself. Compared as aware
    datetimes. No `ts` (the first hand-written rows) is before the switch. A `ts` that is present
    but unusable is reported at err and read as before the switch, like the rows that have none.
    """
    after = False
    ts = reading_ts(row, rows)
    if ts is not None:
        try:
            after = datetime.fromisoformat(ts) >= PRIMARY_SWITCH
        except (TypeError, ValueError) as e:      # not ISO, or no zone offset to compare with
            errlog.err(f"{WHO}: ts {ts!r} is not an offset-aware ISO time; row read as recorded "
                       "before the primary-scale switch", e)
    if row.get("scale") == "tanita":
        return not (after and row.get("model") == PRIMARY_MODEL)
    return after                                  # the Salter, or a row from before `scale`


def reading_ts(row, rows):
    """The `ts` that stands for when `row`'s weigh-in was taken: its own, or, for a correction,
    that of the root of its `supersedes` chain. A link that names no row or several, or a cycle,
    is not followed at all: the row's own ts is used (retracted_by() is what reports such a link
    at err, on every read)."""
    cur, seen = row, {rid(row)}
    while cur.get("supersedes") is not None:
        hit = [t for t in resolve(cur["supersedes"], rows) if rid(t) != rid(cur)]
        if len(hit) != 1 or rid(hit[0]) in seen:
            return row.get("ts")
        cur = hit[0]
        seen.add(rid(cur))
    return cur.get("ts")


def iso_date(s):
    try:
        d = date.fromisoformat(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{s!r} is not a YYYY-MM-DD date")
    # A weigh-in is never dated after the day it is logged: without this bound a future --date
    # is "not today", so it walked past the clock guard unmarked (i-20261208-090633).
    if d > date.today():
        raise argparse.ArgumentTypeError(
            f"{s} is in the future; a weigh-in cannot be. Give the day it was TAKEN")
    return d.isoformat()


def kg(s):
    """A plausible adult body weight. A typo (734, 7.34) is refused, not logged."""
    try:
        v = float(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{s!r} is not a number")
    if not KG_MIN <= v <= KG_MAX:      # also rejects nan
        raise argparse.ArgumentTypeError(f"{s} kg is outside {KG_MIN:g}-{KG_MAX:g}")
    return v


def reason(s):
    """One short lowercase token (illness, travel, ...). Free text belongs in --note."""
    if not re.fullmatch(r"[a-z][a-z-]{1,19}", s):
        raise argparse.ArgumentTypeError(
            f"{s!r} is not a reason token (lowercase letters and '-', 2-20 chars, e.g. illness); "
            "put the detail in --note")
    return s


RETRACTED = "retracted"
LATE_MORNING_FROM, EARLY_EVENING_BEFORE = 15, 12
# With no --time, a reading logged today is `morning` before this hour and `evening` from it.
CLOCK_EVENING_FROM = 12


def rid(r):
    """This row's identity: first 12 hex of the sha256 of its canonical JSON (as health_note.py)."""
    return hashlib.sha256(json.dumps(r, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()[:12]


def log_rows():
    """The log as parsed rows. An unparseable line is skipped, at err, never silently."""
    if not LOG.exists():
        return []
    rows = []
    for line in LOG.read_text().splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError as e:
            errlog.err(f"{WHO}: unparseable line in {LOG}, skipped", e)
    return rows


def resolve(ref, rows):
    """Every row `ref` names: by rid, by an rid prefix, or by `ts`. Ambiguity is returned."""
    if not isinstance(ref, str) or not ref.strip():
        return []
    ref = ref.strip()
    return ([r for r in rows if rid(r).startswith(ref)]
            or [r for r in rows if r.get("ts") == ref])


def retracted_by(rows):
    """{rid of a corrected row: rid of the row correcting it}. A `supersedes` that names no row,
    or several, corrects NOTHING and says so at err: dropping the wrong rows is worse than
    leaving two that disagree in plain sight."""
    out = {}
    for r in rows:
        ref = r.get("supersedes")
        if ref is None:
            continue
        hit = [t for t in resolve(ref, rows) if rid(t) != rid(r)]
        if len(hit) != 1:
            errlog.err("%s: supersedes %r names %d rows, so nothing was corrected"
                       % (WHO, ref, len(hit)), ValueError(json.dumps(r, ensure_ascii=False)[:200]))
            continue
        out[rid(hit[0])] = rid(r)
    return out


def show(live):
    """Print the log as JSONL, every row carrying its `rid`.

    --show labels: a corrected row carries `superseded_by`, and nothing is dropped.
    --live drops: corrected rows and the tombstones --retract wrote are left out, so what
    remains is one row per real weigh-in. Rows with `exclude`/`reference` are still there:
    whether to count those is the reader's call, per README.

    `reference` is printed from is_reference(), not from the file: the HD-395 rows written while
    every Tanita row was flagged are the primary series and print without it. A correction prints
    the side of the switch of the row it corrects. `rid` is of the RAW
    row, so ids and `supersedes` links are the file's.
    """
    rows = log_rows()
    gone = retracted_by(rows)
    for r in rows:
        out = dict(r, rid=rid(r))
        if out["rid"] in gone:
            if live:
                continue
            out["superseded_by"] = gone[out["rid"]]
        if is_reference(r, rows):
            out["reference"] = True
        else:
            out.pop("reference", None)
        if live and r.get("exclude") == RETRACTED:
            continue
        print(json.dumps(out, ensure_ascii=False))
    return 0


def one_row(ap, flag, ref, rows):
    """The single live row `ref` names in `rows`, or a refusal that lists what it could have meant."""
    hit = resolve(ref, rows)
    if not hit:
        ap.error("%s %s names no row in %s (see --show for ids)" % (flag, ref, LOG))
    if len(hit) > 1:
        ap.error("%s %s names %d rows; give one of these ids instead:\n%s"
                 % (flag, ref, len(hit), "\n".join(
                     "  %s  %s %s %s kg" % (rid(r), r.get("date"), r.get("time"), r.get("kg"))
                     for r in hit)))
    gone = retracted_by(rows)
    if rid(hit[0]) in gone:
        ap.error("%s %s: that row is already corrected by %s" % (flag, ref, gone[rid(hit[0])]))
    return hit[0]


def append(rec):
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write(line)
    except OSError as e:
        errlog.die(f"weight_note: could not append to {LOG}; the reading was NOT logged", e)
    print(line, end="")
    sup = rec.get("supersedes")
    print("id %s  %s" % (rid(rec), "(corrects %s)" % sup if sup
                         else "- pass to --supersedes or --retract to correct"), file=sys.stderr)
    return 0


def known_agents():
    """This estate's agent ids: the agents/ directories, plus the moprox-dev@ instance ids.

    [] if EITHER registry comes up empty. A half-read vocabulary is not a vocabulary -- with the
    directories alone the dev sessions are strangers, with the units alone every named agent is --
    and refusing a legitimate id costs the observation. The caller reports that case at err.

    Deliberately duplicated in weight_note.py rather than shared, for the same reason rid() is
    duplicated from strength.py: it is two directory listings, and the alternative is a new module
    under lib/ that six long-lived daemons import at module scope. Extract at a third writer.
    """
    try:
        named = {p.name for p in AGENT_DIRS.iterdir() if p.is_dir()}
    except OSError:
        named = set()
    # moprox-dev@<i>.conf, moprox-dev-cycle@<i>.timer: the instance sits between the @ and the
    # suffix, and a template (`moprox-dev@.service`) leaves it empty.
    insts = {f.name.split("@", 1)[1].rsplit(".", 1)[0]
             for f in SESSION_UNITS.glob("moprox-dev*@*.*")}
    insts.discard("")
    if not named or not insts:
        return []
    return sorted(named | insts)


def check_agent(ap, agent):
    """Refuse an `agent` this estate has no id for. Nothing is appended on a refusal.

    Unvalidatable is not the same as valid. If the vocabulary cannot be read the observation is
    still worth more than its provenance, so the row IS written -- but that reaches the journal at
    err, because a provenance key that quietly stopped being checked is how this field forked in
    the first place.
    """
    if agent == UNKNOWN_AGENT:
        return
    known = known_agents()
    if not known:
        errlog.err("%s: cannot read this estate's agent ids (%s + %s), so --agent %r was written "
                   "UNCHECKED" % (WHO, AGENT_DIRS, SESSION_UNITS, agent))
        return
    if agent not in known:
        ap.error("--agent %s is not an agent id of this estate (%s).\nPass your AGENT_ID, not the "
                 "persona name a prompt gave you; omitting --agent uses AGENT_ID=%s."
                 % (agent, ", ".join(known), os.environ.get("AGENT_ID", UNKNOWN_AGENT)))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--kg", type=kg)
    ap.add_argument("--time", choices=["morning", "evening", "unknown"],
                    help="which weigh-in this is. DEFAULT: go by the clock for a reading logged "
                         "today (before 12:00 morning, from 12:00 evening; the row gets "
                         "time_from_clock: true). Pass it only when the operator said otherwise; "
                         "amend a wrong one with --supersedes ROW --time X. Required with a past "
                         "--date. 'unknown' writes null")
    # The docstring body never reaches --help (description= takes its FIRST LINE only), and
    # --help is what README.md points a caller at, so the rule has to be said here too.
    ap.add_argument("--scale", choices=["salter", "tanita"],
                    help="default tanita: the HD-395, the primary series since 2026-11-26. "
                         "salter is the RETIRED scale: still accepted, written with "
                         "reference: true (left out of means). With --supersedes and neither "
                         "--scale nor --model, the corrected row's scale and model are kept")
    ap.add_argument("--model", choices=TANITA_MODELS,
                    help=f"which Tanita; default {TANITA_MODELS[0]}, the current one. BC-730 rows "
                         "are written with reference: true. Not with --scale salter")
    ap.add_argument("--date", type=iso_date,
                    help="day of the weigh-in (YYYY-MM-DD); default today, local time")
    ap.add_argument("--approx", action="store_true",
                    help="a remembered or rounded figure, not a scale reading")
    ap.add_argument("--exclude", type=reason, metavar="REASON",
                    help="this reading is real but must be left out of means and trends, "
                         "e.g. illness (fever, not eating or drinking normally)")
    ap.add_argument("--note", default="", help="context only; the clock belongs in ts, not here")
    ap.add_argument("--agent", default=os.environ.get("AGENT_ID", UNKNOWN_AGENT),
                    help="which agent wrote this, by its estate AGENT_ID and not by its persona "
                         "name; checked against the agent directories in private-data and the "
                         "moprox-dev@ instances")
    ap.add_argument("--supersedes", metavar="ROW",
                    help="this reading REPLACES the row ROW (its rid, an rid prefix, or its ts): "
                         "use it to fix a wrong kg, --time or --date. It keeps ROW's scale and model "
                         "unless --scale/--model is passed, and ROW's side of the 2026-11-26 "
                         "scale switch (reference) always; --date is NOT kept")
    ap.add_argument("--retract", metavar="ROW",
                    help="ROW should not exist; takes no --kg/--time. Say why in --note")
    ap.add_argument("--reported-late", action="store_true",
                    help="the operator CONFIRMED this --time although the clock disagrees "
                         "(a morning reading he only sent in the afternoon); also written on a "
                         "past --date row when passed, never on a same-day row the clock agrees "
                         "with")
    ap.add_argument("--show", action="store_true",
                    help="print every row with its rid; corrected rows carry superseded_by")
    ap.add_argument("--live", action="store_true",
                    help="print the log with corrected and retracted rows dropped: read this")
    a = ap.parse_args()
    if a.show or a.live:
        return show(a.live)
    check_agent(ap, a.agent)
    now = datetime.now().astimezone()

    if a.retract is not None:
        if a.kg is not None or a.time or a.supersedes:
            ap.error("--retract takes no --kg/--time/--supersedes; to replace a row with a "
                     "corrected reading use --supersedes")
        if not a.note.strip():
            ap.error("--retract needs --note saying why the row is wrong")
        rows = log_rows()
        t = one_row(ap, "--retract", a.retract, rows)
        # A copy of the target marked exclude, so a reader that only knows "drop exclude rows"
        # does not count the tombstone as a second weigh-in. `reference` is NOT copied with the
        # rest: it is DERIVED, so is_reference() has to decide it again -- exactly as the append
        # path below does, and on the TARGET's side of the switch (the tombstone names it in
        # `supersedes`), not on that of the new `ts` (i-20261208-174127). Copying it writes a row whose stored
        # flag the live rule denies, which is the class the one-rule change landed to stop
        # writing: retracting any of the 23 legacy-flagged HD-395 rows made a 24th (i-20261208-130915).
        rec = dict(t, ts=now.isoformat(timespec="seconds"), agent=a.agent,
                   exclude=RETRACTED, supersedes=rid(t), note=a.note)
        rec.pop("reference", None)
        if is_reference(rec, rows):
            rec["reference"] = True
        return append(rec)

    if a.kg is None:
        ap.error("--kg is required (or --retract ROW, --show, --live)")
    rows = log_rows()
    target = one_row(ap, "--supersedes", a.supersedes, rows) if a.supersedes is not None else None
    sup = rid(target) if target is not None else None
    hour = int(os.environ.get("WEIGHT_NOTE_HOUR", now.hour))      # the env is for the tests
    # Keyed on the resolved DATE, not on whether --date was typed: `--date <today>` used to walk
    # straight past this (i-20261208-080948).
    today = date.today().isoformat()
    day = a.date or today
    from_clock = a.time is None
    if from_clock:
        if day != today:
            ap.error("--time is required with a past or future --date: the clock only knows "
                     "today. Use --time unknown if the operator did not say")
        a.time = "morning" if hour < CLOCK_EVENING_FROM else "evening"
    contradicted = day == today and (
        (a.time == "morning" and hour >= LATE_MORNING_FROM)
        or (a.time == "evening" and hour < EARLY_EVENING_BEFORE))
    if contradicted and not a.reported_late:
        ap.error("--time %s for today, but it is %02d:xx here. Nothing was logged. Do not guess: "
                 "ASK the operator which weigh-in this is. If it really is a %s reading he is "
                 "only reporting now, repeat with --reported-late; if it was taken on an "
                 "EARLIER day, give that day as --date (today's date changes nothing)."
                 % (a.time, hour, a.time))
    if a.model and a.scale == "salter":
        ap.error("--model names a Tanita and cannot go with --scale salter; "
                 "the Salter's model is not on record")

    rec = {"ts": now.isoformat(timespec="seconds"),
           "date": day,
           "time": None if a.time == "unknown" else a.time}
    if from_clock:
        rec["time_from_clock"] = True
    # Same-day: only reachable with --reported-late, the operator confirmed it against the clock.
    # Past-dated: no guard ran, the row is late by construction, and an explicit --reported-late
    # used to be dropped without a word; it is written so the confirmation is readable
    # (i-20261208-101102). Same-day with a clock that agrees: the flag still records nothing.
    if contradicted or (a.reported_late and day != today):
        rec["reported_late"] = True
    # A correction that names neither --scale nor --model is the same weigh-in on the same
    # device: it keeps the corrected row's scale and model (no `scale` at all is the Salter, from
    # before the field). Otherwise what was passed, and for the rest the live scale.
    if target is not None and a.scale is None and a.model is None:
        scale, model = target.get("scale") or "salter", target.get("model")
    else:
        scale = a.scale or "tanita"
        model = (a.model or TANITA_MODELS[0]) if scale == "tanita" else None
    rec.update({"kg": a.kg, "approx": a.approx, "source": "operator", "agent": a.agent,
                "scale": scale})
    if model is not None:
        rec["model"] = model
    if sup:
        rec["supersedes"] = sup       # set before is_reference(), which follows it to the target
    if is_reference(rec, rows):
        rec["reference"] = True
    rec.pop("supersedes", None)       # and re-added below, where the field has always sat
    if a.exclude:
        rec["exclude"] = a.exclude
    if sup:
        rec["supersedes"] = sup
    rec["note"] = a.note
    append(rec)
    if scale == "salter" and rec.get("reference"):      # not a corrected pre-switch Salter row
        print("note: the Salter was retired on 2026-11-26; this row was written with "
              "reference: true (not the primary series)."
              + (" The live scale is the default: omit --scale" if a.scale else ""),
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
