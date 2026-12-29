#!/usr/bin/env python3
"""strength.py — turn the strength log into the dashboard's strength.json feed.

Deliberately a SIBLING of sessions.json, not a member of it. That array is built entirely around a
per-second HR trace (hr_avg, max5, floor, settled, climb, trace); a resistance session has none of
those, so it would be ~90% nulls with nothing to draw, and it would land in the per-category counts
and skew every aggregate computed over runs and rides.

What is published instead is what resistance work actually has: load, reps, sets, and time.

  strength.py [out_path]      default: ~/.cache/moprox-dashboard-data/training/strength.json
"""
import hashlib, json, os, re, sys, time
from collections import OrderedDict, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog

LOG = Path(os.environ.get("STRENGTH_LOG",
                          Path.home() / "projects/private-data/training/strength.jsonl"))
OUT = Path(os.environ.get("STRENGTH_OUT",
                          Path.home() / ".cache/moprox-dashboard-data/training/strength.json"))


# Every field this module dereferences without a .get(). The gate below used to check `ex` and
# `date` only, while build() and volume() went on to read r["sets"] outright — so a line that was
# perfectly valid JSON but carried a different vocabulary did not lose ITSELF, it lost the whole
# feed. On 2026-09-08 one such line (a treadmill warm-up logged as mins/kph/grade_pct, no sets)
# killed every run of strength.py from 12:52 UTC on, and update.py's non-fatal wrapper meant the
# dashboard just went on serving the previous strength.json — 12 well-formed rows from that day's
# session, including the load confirmation that supersedes an assumed one, invisible with no
# outward sign. The gate now covers exactly what the code requires, and a row that misses it is
# skipped and counted, per this module's own "one bad line must not lose the rest".
#
# `sets` is no longer among them. Requiring it asked "how many sets" as a precondition for reading
# the row AT ALL, so a row that knew what was lifted but not how many times lost the load as well.
# The log's producer is an agent composing free-form JSON and it keeps writing exactly that row —
# an at-home session, or a movement identified after the fact — reaching for vocabulary that did
# not exist (`sets_uncertain: true`, on a row it wrote by hand because strength_note.py rejects a
# set-less append). Measured on the live log 2026-09-14: four such rows, and the cost is not the
# four.
#
# The cost is ATTRIBUTION, not CORPUS MAGNITUDE, and the two readings need keeping apart — a
# previous draft of this comment conflated them in each direction in turn.
#
# Per movement the figure is real and reproduces: replaying the old gate against the same log,
# `heel-raise-bent-knee-SL-loaded` published its best as 10 kg and now publishes 32 kg — 3.2x, the
# dropped 14 Sep row exactly. Across the corpus it is not: feed max published load equalled log max
# load (35 kg) before the change and after, because the corpus max is carried by seated-row and
# lat-pulldown rows that always had `sets` and so were never at risk.
#
# An earlier draft of this paragraph called that equality FORCED — "set every gate-dropped row to
# 999 kg and the old feed's max still reads 35". That is wrong, and wrong in a way worth naming: it
# mutated only ONE operand. The equality is `old feed max == LOG max`, and the mutation moves the
# log side too — 35 == 999 is false, so the comparison breaks. It was a real test of the dropped
# rows, just a WEAK one: it can only fire when a dropped row outweighs the whole corpus, and the
# heaviest dropped row is 32 kg against a 35 kg corpus max. What it established is exactly that, and
# no more. The reason it cannot withdraw the per-movement figure is not that it tests nothing, but
# that a corpus max and a per-movement best are different quantities: 32 kg can vanish from
# `heel-raise-bent-knee-SL-loaded` while seated-row holds the corpus max pinned at 35.
#
# Nor was the 32 kg
# invisible: the dropped row is a CORRECTS/COMPLETES amendment to one that DID carry `sets`, and the
# old feed published that one — `heel-raise-SL-loaded`, 32 kg × 8, 14 Sep, "BIGGEST CALF LOAD YET".
# So: the load was on the panel, under the wrong movement. State it per key or not at all.
#
# What the gate cost is that ATTRIBUTION, and COVERAGE. The 32 kg appeared only under a key whose
# own note says the variant was not stated, while the bent-knee key — the provocative position the
# rehab block is built to watch — stopped at 10 kg, so the feed could not say which tissue took the
# heaviest load. And two whole training dates (2026-09-12, 2026-09-13) with two movements
# (`heel-raise-SL-loaded-home`, `heel-raise-bent-knee-SL-loaded-home`) were absent from the feed
# entirely, taking a whole weekend of loaded rehab with them. Both are fixed by the shorter gate:
# 40 entries / 4 skipped becomes 44 / 0, 6 sessions become 8.
#
# An unknown set count is now what it is: a fact about the row, carried through as the absence of
# `sets`, counted as `sets_unknown` in the feed and marked on the panel. It is not a fault and it
# is not silence. What sets DOES gate is the one thing that genuinely needs it — volume load, below.
REQUIRED = ("ex", "date")


# Every key in which this log says something about a set of resistance work. A row that carries NONE
# of them was never a strength entry, so "it is missing `sets`" is not a defect in it.
#
# This log holds two other things, both written deliberately and both growing. Cardio, as the
# warm-up that opens a resistance session: `treadmill-walk`, mins/kph/grade_pct. And free-standing
# session prose, attached to a movement name or to a marker of its own: an AMENDMENT to a rep count,
# an ORDER CORRECTION, a `jog-to-gym` disclosure, an `HR-TRACE-CAVEAT` addressed to whoever reads the
# Polar recording. Measured on the live log 2026-09-11: 7 rows of 40, on 3 separate dates, 3 of them
# written in the preceding 24 h. All 7 carry none of MEASURES; all 33 real entries carry `sets`. The
# split is clean on the whole corpus, which is why it is drawn on vocabulary and not on `ex`.
#
# Counting them as malformed put `row missing sets` at priority 4 on EVERY dashboard-update run —
# every 2 minutes, for ever, with a count that only goes up (3 -> 5 -> 6 -> 7 over 2026-09-10..11) —
# and it is one of the two lines holding the log-errors incident on that unit open. It is the shape
# lanes.json retired the amex-alert-detail lane for: a check asserting something nobody expects to be
# true again. Worse, it buries the case the warn exists for, because a genuinely malformed strength
# row now arrives as n+1 in a line that was already there.
#
# So they are separated, not silenced: counted as `notes`, published in the feed beside `skipped`,
# and stated on stdout on every run. A row that DOES speak strength and still misses `sets` is
# malformed, and warns exactly as before.
MEASURES = ("sets", "reps", "kg", "secs", "rir")


# A row's NAME, and the reason it is not `ts`.
#
# This log is append-only and corrects itself by appending: a later row that replaces an earlier one
# and says so in its `note` — "supersedes the 'not stated' row above", "CORRECTS/COMPLETES the
# earlier 32 kg row". Nothing read that prose, so both halves reached the panel as work done: on
# 2026-09-14 one lift published under two movement keys, each claiming 32 kg, 8 movements counted
# for 7 (moprox-memory/strength-log-supersession-unread). The retraction needs a field, and the
# field needs to name a row.
#
# `ts` does not name a row. It is stamped at second resolution by a writer whose own docstring
# advertises concurrent use, so 27 of the live log's 58 rows share a timestamp with at least one
# other — ten groups, the widest seven rows across. Today's real correction is the worst case:
# 2026-09-15T13:10:08 carries BOTH the assumed 3x30 s side-plank that the 13:40 row retracts AND
# the 3x70 kg seated-calf-raise, the heaviest load in the log. A ts-keyed retraction deletes both
# and reports one number, so the loss is indistinguishable from the retraction working. (ts, ex) is
# no better: the log already holds two such pairs.
#
# So a row is named by its own content. That is unique across all 58 live rows — and across their
# 8-character prefixes — it adds no field to any row and rewrites no file, and it names rows written
# long before this function existed. Two rows that hash alike are the same record field for field,
# which is the one case where "which of these did you mean" has no answer; both the reader below
# and the writer refuse it rather than pick.
def rid(r):
    """This row's identity: first 12 hex of the sha256 of its canonical JSON."""
    return hashlib.sha256(json.dumps(r, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()[:12]


def resolve(ref, rows):
    """Every row in `rows` that `ref` names — by rid, by an rid prefix, or by `ts`.

    `ts` is accepted because it is what a human or an agent reading the log has in front of it, and
    on 31 of 58 live rows it IS unambiguous. Ambiguity is not resolved here; it is returned, so the
    caller has to decide what to do with more than one hit. Every caller refuses.

    A ref that is not a string names nothing, and says so by returning nothing. This function is
    TOTAL over whatever a JSON row can hold, because the thing on the other side of it is a
    free-form log: its producer is an agent composing JSON by hand, and the vocabulary it reaches
    for when a field does not exist yet is a bare `true` — the live log already carries two,
    `sets_uncertain` and `date_uncertain`, from that same producer. An earlier draft did
    `(ref or "").strip()`, which is a string operation wearing a None-guard, and a hand-written
    `"supersedes": true` took AttributeError out through entries() and killed the whole feed:
    update.py's non-fatal wrapper then goes on serving the previous strength.json, so one row in a
    vocabulary nobody had defined yet costs every row in the file, silently. That is the exact
    one-bad-line-loses-the-rest failure this module's gate comment was written about, and it is not
    permitted to come back in through the retraction path. The refusal still has to be LOUD — it is
    superseded() that says so, at err, naming the row.
    """
    if not isinstance(ref, str):
        return []
    ref = ref.strip()
    if not ref:
        return []
    return ([r for r in rows if rid(r).startswith(ref)]
            or [r for r in rows if r.get("ts") == ref])


def superseded(rows):
    """{rid of a retracted row: rid of the row that retracted it}.

    Keyed on the RETRACTED row, so `rid(r) in superseded(rows)` is the same drop test it always
    was. The value is who retracted it, and it is carried because the writer's --show has to label
    the file with it: resolving every reference a second time over there would be a second answer
    to "which row is this", and row identity is one function or it is a retraction that deletes the
    wrong row.

    A retracted row stays in the file — it is history, and the correction is only legible next to
    it — and leaves the feed: the session's set total, the movement's history, its best and its n.

    A ref that names no row, or more than one, retracts NOTHING and reaches the journal at err.
    Guessing is how the ts-keyed version lost the 70 kg row: a reader that deletes two when it was
    told one, and publishes a count that looks the same either way, has turned a correction into
    data loss with no outward sign. Refusing leaves the double-count this field exists to fix,
    which is the defect it was already living with — loudly, and with both rows still on the panel
    where the athlete can see the disagreement.

    A ref of the wrong TYPE is reported as its own thing rather than folded into "names 0 rows",
    because the two send the operator to different places: "names 0 rows" means the id was wrong,
    and this means the field was never an id. Both are one row's error and neither is the file's.
    """
    out = {}
    for r in rows:
        ref = r.get("supersedes")
        if ref is None:
            continue
        if not isinstance(ref, str):
            errlog.err("strength.py: supersedes is %s, not a row id, so nothing was retracted"
                       % type(ref).__name__,
                       ValueError(json.dumps(r, ensure_ascii=False)[:200]))
            continue
        hit = [t for t in resolve(ref, rows) if rid(t) != rid(r)]
        if len(hit) != 1:
            errlog.err("strength.py: supersedes %r names %d rows, so nothing was retracted"
                       % (ref, len(hit)),
                       ValueError(json.dumps(r, ensure_ascii=False)[:200]))
            continue
        out[rid(hit[0])] = rid(r)
    return out


def entries(live=None):
    """(rows, skipped, notes, retracted). Rows that do not satisfy REQUIRED are dropped, not fatal.

    `live`, if given, is a list that receives every parsed row the athlete's corrections left
    standing, in the same (date, ts) order and BEFORE the MEASURES/REQUIRED gate and per_set() —
    raw, as written. progress() needs exactly that and nothing narrower: see its comment."""
    if not LOG.exists():
        return [], 0, 0, 0
    parsed, skipped = [], 0
    for line in LOG.read_text().splitlines():
        if not line.strip():
            continue
        try:
            parsed.append(json.loads(line))
        except ValueError as e:
            errlog.skip("strength.py: log line", e)      # one bad line must not lose the rest
            skipped += 1
    # Resolved over the WHOLE file before anything is classified, because a retraction may name a
    # row this feed is not the reader for — a cardio warm-up, a prose amendment — and a `supersedes`
    # that silently missed such a row would be the dangling-ref case, reported as an error, for a
    # row that is sitting right there.
    gone = superseded(parsed)
    if live is not None:
        live.extend(sorted((r for r in parsed if rid(r) not in gone),
                           key=lambda r: (str(r.get("date", "")), str(r.get("ts", "")))))
    out, notes, retracted = [], 0, 0
    for r in parsed:
        if rid(r) in gone:
            retracted += 1
            continue
        # Asked FIRST, and on its own. It used to hang off `missing`, which worked only while
        # `sets` was required — every prose row misses `sets`, so every prose row reached it. With
        # the gate down to ex+date a prose row misses nothing, so nested it would never be asked
        # and all 7 of them would be admitted as entries. "Does this row speak strength at all" is
        # a question about vocabulary, not about which fields are absent, and it stands alone.
        if all(r.get(k) is None for k in MEASURES):
            notes += 1              # cardio or prose: not an entry, and not an error either
            continue
        missing = [k for k in REQUIRED if r.get(k) is None]
        if missing:
            # Named, not counted-in-silence: this is how a writer using the wrong vocabulary gets
            # noticed instead of being rounded off.
            errlog.skip("strength.py: row missing %s" % ",".join(missing),
                        ValueError(json.dumps(r, ensure_ascii=False)[:200]))
            skipped += 1
            continue
        out.append(per_set(r))
    return sorted(out, key=lambda r: (r["date"], r.get("ts", ""))), skipped, notes, retracted


def per_set(r):
    """A row whose `reps` is a LIST, one count per set, as coach logs an uneven session: 3 sets of
    10, 10, 8 is `"sets": 3, "reps": [10, 10, 8]`. Everything downstream (volume, "best", the panel)
    reads `reps` as one number, and `float([10, 10, 8])` killed the whole feed from 2026-09-21 until
    this (26 failed runs by 2026-09-30, panel frozen). So the list is kept as `reps_sets`, `reps`
    becomes the TOP set (what "best" compares) and `sets` the list length if it was absent. Applied
    after supersession, which names rows by their raw content, so no row's id changes.

    `clean_reps` is that same list under the name the log gives it for the two pulling lifts, where
    the athlete declared clean reps the measure ("Use CLEAN reps as the pulldown and row measure
    from now on"). 11 of the log's 166 rows carry it as their ONLY rep count, all weighted, all with
    `sets` — so they passed the gate, and then volume() and both of build()'s tables, which ask for
    `reps`, found no rep count at all: 11,735.0 volume-load units withheld, 12.0% of the total, and
    both lifts' current best published as a load with no reps (`45 kg x ?`). The chart read every
    one of them, because _reps() already knows the name. Promoted here rather than special-cased at
    each reader, so there is one place the log's vocabulary is resolved.

    Preferred OVER `reps` where a row carries both, which is the order _reps() uses and the order
    the log declares. Two rows are like that (28 Sep row and pulldown, `reps: 10` beside
    `clean_reps: [10, 10, 8]`/`[10, 10, 6]`), and on those the preference replaces sets x TOP set
    with the sets actually done — 1120.0 for 1200.0 and 910.0 for 1050.0, so the session total falls
    220.0 — which is the correction the paragraph above says this function exists to make, not a new
    reading. Net over the log: +11,515.0.

    `reps_approx` is NOT promoted. It is the third key _reps() reads and the log holds one row of it
    (30 Sep calf raise, 110 kg x [15, 13, 13], 4,510.0 units), but it is an estimate, and the
    panel's two tables render a rep count in the same column and the same face as a measured one.
    Giving it the `.est` treatment index.html already gives an assumed LOAD is the other half, and
    it is a change to a different file; until it has one, that row stays out rather than being
    published as if it had been counted.

    `kg` is the SAME shape on the load axis, and it arrived on 2026-11-04: a first barbell bench
    logged `"sets": 3, "reps": 10, "kg": [40, 45, 45]` — one load per set, the top two sets taken
    after set 1 left reps in reserve. One row of 203, and it exited this module 1 for the whole
    corpus (`float()` on a list, out of volume() through build()), so update.py's non-fatal wrapper
    went on serving a strength.json stamped 366 s BEFORE it: the panel froze with no outward sign,
    for the second time, on the second field. Resolved here rather than guarded at the readers for a
    measured reason — guarding volume() alone revives the feed TODAY and re-kills it the next time
    that movement is logged with a scalar load, because build()'s `best` compares `(kg, reps)`
    tuples and a one-row movement never reaches the comparison. The list is the measurement, so it
    says how many sets there were by its own length when the row did not."""
    if r.get("clean_reps") is not None:
        r = dict(r, reps=r["clean_reps"])
    kg = r.get("kg")
    if isinstance(kg, list):
        loads = [float(x) for x in kg if x is not None]
        if loads:
            # `kg` becomes the TOP set, which is what "best" compares and the same reading `reps`
            # gets below; the list stays as `kg_sets`, which is what volume() needs to price it.
            r = dict(r, kg_sets=[int(x) if x == int(x) else x for x in loads],
                     kg=int(max(loads)) if max(loads) == int(max(loads)) else max(loads),
                     sets=r.get("sets") or len(loads))
        else:
            r = dict(r, kg=None)
    reps = r.get("reps")
    if not isinstance(reps, list):
        return r
    counts = [float(x) for x in reps if x is not None]
    if not counts:
        return dict(r, reps=None)
    return dict(r, reps_sets=[int(x) if x == int(x) else x for x in counts],
                reps=int(max(counts)) if max(counts) == int(max(counts)) else max(counts),
                sets=r.get("sets") or len(counts))


# Where a load CAME FROM, alongside the load itself. The log is a number plus prose, and the prose
# is where "I lifted this" and "the plan said this and nobody wrote down what was actually on the
# bar" have been living. On the only session the lane holds, three of seven rows say the latter —
# 72.5% of the session's volume and half its movement bests — and the panel printed them in the same
# column, in the same face, as the rows that were observed. `note` is not a field a renderer can act
# on; this is. Same shape and same job as `spd_src` on the runs feed.
# The log does not write that phrase the same way twice. 28 Aug says "load ASSUMED from
# prescription, not stated"; 8 Sep says "LOAD STILL ASSUMED from prescription: operator did not
# state the pin position" and "LOAD STILL ASSUMED: pin position not stated". A fixed two-word
# substring caught the first vocabulary and missed the second, and the miss does not fall back to
# "unknown" — it falls back to "stated", so an unparsed note ASSERTS the load was observed. That is
# the wrong direction to fail in, and it is what shipped: on the 8 Sep session the panel published
# seated-row 35 kg as the athlete's best with no mark on it while the row itself said the pin
# position was never stated.
#
# The invariant across every assumed row is "load ... assumed" inside ONE clause. Matching the bare
# word `assumed` would be wider and wrong in the other direction: the same session's db-chest-press
# row reads "CONFIRMED 16 kg on dumbbells (supersedes the 28 Aug ASSUMED figure)" — the one load the
# athlete did confirm — and would be relabelled a guess. `[\w\s]*` spans words but not punctuation,
# which is what keeps those apart.
#
# This is still a parser over prose, and the durable fix is upstream: a writer that sets `kg_src`
# outright, which kg_src() already prefers. It is the fallback that had to stop lying.
ASSUMED_NOTE = re.compile(r"\bload\b[\w\s]*\bassumed\b")


def kg_src(r):
    """"stated" | "assumed", or None when the row carries no load to attribute.

    An explicit `kg_src` on the row wins, so a writer that learns to say it outright never has to be
    parsed for; the note is the fallback for the rows already logged.
    """
    if load(r) is None:
        return None
    return r.get("kg_src") or ("assumed" if ASSUMED_NOTE.search((r.get("note") or "").lower())
                               else "stated")


# An explicit `kg: 0` is how this log spells "no external load", and it is not a load of zero.
# volume() below already commits to that reading in prose — bodyweight returns None rather than a
# zero — but every "is there a load" question was asked as `kg is None`, which is a different
# question, and the difference broke exactly the rows the contract was written for. The log spells
# one movement class both ways and the two spellings came out as two kinds: heel-raise-unloaded,
# logged with no `kg` at all, published kind "bodyweight" with a best of "10 reps", while
# heel-raise-bent-knee-DL — same calf-rehab block, note says "bodyweight" — carried `kg: 0` and
# published kind "weighted", kg_src "stated", volume 0.0, and a best the panel renders as "0 kg × 15".
# Measured on the live log 2026-09-11: four of the four rows logged that way, the whole of the
# current calf-rehab progression, and the coach's own note says the next rung is external load — so
# the first real dumbbell would extend a progression line from a zero nobody ever lifted.
# The writer is an agent composing free-form JSON and both spellings will keep arriving. The reader
# is where they have to mean the same thing.
def load(r):
    """The external load in kg, or None when the row carries none — absent or an explicit zero."""
    kg = r.get("kg")
    return None if kg is None or kg == 0 else kg


def volume(r):
    """sets x reps x kg, or None. Weighted movements only — an index, not kilos moved: 30 kg of
    pulldown is not 30 kg of squat, so it is comparable against itself over time and nothing else.
    Bodyweight and timed movements deliberately return None rather than a zero that would drag a
    session total down and look like a bad week.

    A `kg_sets` row is priced SET BY SET, at the load each set was actually done at. That is not a
    new reading, it is the one this function already commits to one line down: a `reps_sets` row is
    "the reps actually done, not sets x top set", i.e. sum over sets of reps_i x kg, and the only
    generalisation of it that holds when kg varies too is sum over sets of reps_i x kg_i. All three
    branches are the same formula; the two below are kept verbatim because for a row with no list
    they are that formula already, and leaving the arithmetic untouched is how the 202 rows that
    predate this keep their published volume to the digit. On the 2026-11-04 bench row the
    difference is 1300.0 against the 1350.0 that sets x reps x TOP set would publish — 3.8% of that
    session, and it would be the only figure on the panel asserting a load nobody lifted on set 1.

    Lists of unequal length are a row that contradicts itself about how many sets it holds, and that
    is not a volume this function can guess: it returns None, so the row keeps its load and its
    place on the panel and the session's total says `has_unweighted` instead of a made-up number."""
    kg = load(r)
    if kg is None or r.get("reps") is None or r.get("sets") is None:
        return None
    ks = r.get("kg_sets")
    if ks:                                  # per-set loads: each set at the load it was done at
        reps = r.get("reps_sets") or [r["reps"]] * len(ks)
        if len(reps) != len(ks):
            return None
        return round(sum(float(n) * float(k) for n, k in zip(reps, ks)), 1)
    if r.get("reps_sets"):                  # uneven sets: the reps actually done, not sets x top set
        return round(sum(r["reps_sets"]) * float(kg), 1)
    return round(float(r["sets"]) * float(r["reps"]) * float(kg), 1)


# Per-lift progress: the small-multiples chart on the dashboard's Strength panel, one panel per lift.
# The design is the coach's (agents/coach/lib/strength.py, approved by the athlete 2026-10-06) and
# the rules here are that prototype's, computed once so the browser only draws.
#
# Why an estimated 1RM and not the load: on a held weight the reps rise for weeks (row, pulldown,
# OHP flat on kg while the reps climbed), and a load line reads that as a stall. Epley folds reps
# into one number on the kg axis. Epley assumes sets to failure and his mostly stop short, so the
# absolute values UNDER-read — the panel says "trend, not a true max", and so does this.
#
# Read from the RAW live rows (entries(live=...)), not from the gated, per_set()-normalised ones,
# for two measured reasons. (1) A sets_detail row — the 18 Sep OHP ramp, the 2 Oct squat with the
# accidental 70 kg x5 — carries none of MEASURES (its load lives inside the list), so the gate
# counts it as a note and the movement history never sees it. Those two days are the first OHP
# point and the squat outlier. (2) per_set() turns a per-set rep list into its TOP set, which is
# right for "best" and wrong here: the 30 Sep OHP [10, 10, 7] is a 9-rep effort, not a 10-rep one.
# Superseded rows are already gone from `live`, so a correction applies here as everywhere else.
#
# (lift, title, predecessor, predecessor label, predecessor kg scale, unit). Order = the weights day.
# The predecessor is the lift this one replaced, drawn grey in the same panel so the lineage reads;
# the DB shoulder press is doubled because it was two dumbbells, against one barbell.
PROGRESS = (
    ("db-chest-press", "DB chest press (per dumbbell)", None, None, 1.0, "kg"),
    ("back-squat", "Back squat", "goblet-squat", "goblet squat", 1.0, "kg"),
    ("standing-barbell-calf-raise", "Standing calf raise", None, None, 1.0, "kg"),
    ("barbell-overhead-press", "Overhead press", "db-shoulder-press", "DB press, both hands", 2.0, "kg"),
    ("seated-row", "Seated row", None, None, 1.0, "kg"),
    ("rack-pull", "Rack pull", None, None, 1.0, "kg"),
    ("db-one-arm-row", "One-arm DB row (per dumbbell)", None, None, 1.0, "kg"),
    ("leg-curl-technogym-isotonic", "Leg curl", None, None, 1.0, "kg"),
    ("lat-pulldown", "Lat pulldown", None, None, 1.0, "kg"),
    ("pallof-press", "Pallof press (each side)", None, None, 1.0, "kg"),
    ("plank", "Plank", None, None, 1.0, "s"),
)
# The same movement on a different machine: one panel, its own line (operator 2026-12-29: "both
# kinds of leg curl should show in the same chart. Just make sure something distinguishes them").
# The loads are NOT comparable across machines (35 kg on the Technogym unit, 26 kg on the Friskis
# plate stack), so the lines are never joined and the panel's % is left out: each line reads
# against itself only. lift -> (its own label, ((variant key, variant label), ...)).
VARIANTS = {
    "leg-curl-technogym-isotonic": ("Technogym (UK)", (("leg-curl-mechanical", "Friskis seated stack"),)),
}
# A sets_detail set this far below a working set's reps is not the working set: the 2 Oct squat
# opened 70 kg x5 by plate miscalculation. Drawn apart, at its own Epley estimate, never joined.
OUTLIER_REPS = 8


def epley(kg, reps):
    return kg * (1.0 + reps / 30.0)


def _num(v, what):
    """A float, or ValueError naming the field. bool is refused: this log's writer reaches for a bare
    `true` when it lacks a field (see resolve()), and float(True) is a plausible 1.0."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError("%s is %r, not a number" % (what, v))
    return float(v)


def _reps(r):
    """Reps for one row: clean_reps, else reps, else reps_approx; a per-set list is its MEAN (the
    effort across the sets, not the best one). None when the row holds no count at all."""
    for k in ("clean_reps", "reps", "reps_approx"):
        v = r.get(k)
        if v is None:
            continue
        if isinstance(v, list):
            xs = [_num(x, k) for x in v if x is not None]
            if xs:
                return sum(xs) / len(xs)
            continue
        return _num(v, k)
    return None


def _bad(bad, r, e):
    """Skip-and-count one unreadable row, once however many panels trip on it (a sets_detail row is
    read for both its day point and its outliers)."""
    if rid(r) in bad:
        return
    bad.add(rid(r))
    errlog.skip("strength.py: progress row unreadable",
                ValueError("%s: %s" % (e, json.dumps(r, ensure_ascii=False)[:200])))


def _day_points(rows, ex, scale, unit, bad):
    """One point per date for `ex`. Rows of a day merge in log order: the last load wins, and a later
    row with reps but no load (an amendment) still supplies the count. A row that will not parse is
    skipped and counted in `bad`, not allowed to take the day or the feed with it."""
    days = OrderedDict()
    for r in rows:
        # A dateless row is the gate's to count (REQUIRED); here it simply has no day to land on.
        if r.get("ex") == ex and r.get("date") is not None:
            days.setdefault(r["date"], []).append(r)
    out = []
    for d, rs in days.items():
        kg = reps = secs = None
        for r in rs:
            # Parsed whole, then committed: a row that fails half-way contributes nothing, rather
            # than its load without its reps.
            try:
                if unit == "s":
                    if r.get("secs") is not None:
                        secs = _num(r["secs"], "secs")
                    continue
                k, n = None, _reps(r)
                sd = r.get("sets_detail")
                if sd:
                    last = sd[-1]                    # the last set is the working set
                    k = _num(last["kg"], "sets_detail kg")
                    n = _num(last["reps"], "sets_detail reps") if last.get("reps") else None
                elif load(r) is not None:
                    k = _num(load(r), "kg")
            except (ValueError, TypeError, KeyError, IndexError) as e:
                _bad(bad, r, e)
                continue
            if k is not None:
                kg = k
            if n is not None:
                reps = n
        if unit == "s":
            if secs is not None:
                out.append({"date": d, "secs": secs})
            continue
        if kg is None:
            continue
        kg *= scale
        p = {"date": d, "kg": round(kg, 2)}
        if reps:                                   # no count -> the load step shows, no e1RM point
            p["reps"] = round(reps, 2)
            p["e1rm"] = round(epley(kg, reps), 1)
        out.append(p)
    return out


def _outliers(rows, ex, bad):
    seen, out = set(), []
    for r in rows:
        if r.get("ex") != ex or not r.get("sets_detail") or r.get("date") is None:
            continue
        try:
            for st in r["sets_detail"]:
                kg = _num(st["kg"], "sets_detail kg")
                n = st.get("reps")
                if n is None or kg <= 0:
                    continue
                n = _num(n, "sets_detail reps")
                key = (r["date"], kg, n)            # the 18 Sep OHP ramp is logged twice, verbatim
                if n < OUTLIER_REPS and key not in seen:
                    seen.add(key)
                    out.append({"date": r["date"], "kg": kg, "reps": n, "e1rm": round(epley(kg, n), 1)})
        except (ValueError, TypeError, KeyError) as e:
            _bad(bad, r, e)
    return out


def progress(rows):
    """({lift: panel}, rows skipped). Lifts with nothing logged are left out, not drawn empty."""
    bad, out = set(), {}
    for ex, title, pre, pre_label, pre_scale, unit in PROGRESS:
        pts = _day_points(rows, ex, 1.0, unit, bad)
        if not pts:
            continue
        p = {"title": title, "unit": unit, "points": pts, "predecessor": None,
             "outliers": [], "clean_from": None, "change_pct": None}
        key = "secs" if unit == "s" else "e1rm"
        v = [x[key] for x in pts if x.get(key) is not None]
        if len(v) >= 2 and v[0]:
            p["change_pct"] = round(100.0 * (v[-1] - v[0]) / v[0], 1)
        if unit == "kg":
            p["outliers"] = _outliers(rows, ex, bad)
            # The rep definition tightened on this date (clean reps only), so a dip right after it
            # is the ruler changing, not strength lost. The panel marks it.
            cr = [str(r["date"]) for r in rows if r.get("ex") == ex and r.get("clean_reps")
                  and r.get("date") is not None]
            p["clean_from"] = min(cr) if cr else None
            if pre:
                pp = [x for x in _day_points(rows, pre, pre_scale, unit, bad) if x.get("e1rm")]
                if pp:
                    p["predecessor"] = {"ex": pre, "label": pre_label, "scale": pre_scale,
                                        "points": pp}
        if ex in VARIANTS:
            label, others = VARIANTS[ex]
            vs = [{"ex": k, "label": lab, "points": _day_points(rows, k, 1.0, unit, bad)}
                  for k, lab in others]
            vs = [x for x in vs if x["points"]]
            if vs:
                p["label"], p["variants"], p["change_pct"] = label, vs, None
        out[ex] = p
    return out, len(bad)


def build():
    live = []
    rows, skipped, notes, retracted = entries(live)
    by_date = OrderedDict()
    movements = defaultdict(list)

    for r in rows:
        d = r["date"]
        s = by_date.setdefault(d, {"date": d, "entries": [], "sets": 0,
                                   "volume_load": 0.0, "has_unweighted": False,
                                   # The session's set total is a sum over rows, so a row with no
                                   # set count makes it a FLOOR, not the total. Said here so the
                                   # panel can mark it rather than publish a short number bare.
                                   "sets_partial": False})
        v = volume(r)
        src = kg_src(r)
        e = {"ex": r["ex"]}
        # `band` is the RESISTANCE on an accessory done against a rubber band, and for those rows it
        # is the only load there is: the log's 2026-09-15 entry says "Record the colour each time so
        # resistance progression is trackable", and 2026-09-25 states the measurement rule outright
        # — "Measure = band colour + setup + reps to the burn". It was absent from both whitelists
        # below, so of those three components only `reps` reached the panel: the colour was dropped
        # here and survived into the artifact as English inside `note`, which nothing renders.
        # Measured on the live log 2026-11-21: 5 rows carry it, 3 of them entries (2026-09-15 green,
        # 09-23 and 09-25 yellow), and deleting the key from all 5 — or rewriting every value to a
        # nonsense colour — left the rebuilt feed BYTE-IDENTICAL. It is deliberately NOT in MEASURES:
        # the 09-29 row is "Unmeasured by agreement ... band colour logged only", i.e. the colour
        # alone does not make a row a strength entry, and promoting it there would reclassify that
        # row and 09-15's first half out of `notes`. This publishes what the row holds; it does not
        # change which rows are entries. Not priced in kilograms and never multiplied into `volume`:
        # colour-to-tension mapping differs by brand, so it is a relative marker and the log says so.
        for k in ("sets", "reps", "reps_sets", "kg", "kg_sets", "secs", "rir", "band", "note"):
            val = load(r) if k == "kg" else r.get(k)
            if val is not None:
                e[k] = val
        if src:
            e["kg_src"] = src
        if v is not None:
            e["volume"] = v
            s["volume_load"] += v
        else:
            s["has_unweighted"] = True
        s["entries"].append(e)
        if r.get("sets") is None:
            s["sets_partial"] = True
        else:
            s["sets"] += int(r["sets"])

        m = {"date": d}
        # Same key on the movement row, because `best` is picked from these and a banded accessory
        # has neither `kg` nor `secs`: it falls to the reps tie-break, so band-foot-inversion's best
        # published as "18 reps" with no colour on it — and the log's own 09-25 note says the yellow
        # band "alone is too light", i.e. two sessions at the same rep count are not comparable
        # unless the colour travels with them.
        for k in ("sets", "reps", "reps_sets", "kg", "kg_sets", "secs", "rir", "band"):
            val = load(r) if k == "kg" else r.get(k)
            if val is not None:
                m[k] = val
        if src:
            m["kg_src"] = src
        if v is not None:
            m["volume"] = v
        movements[r["ex"]].append(m)

    sessions = []
    for d, s in by_date.items():
        s["volume_load"] = round(s["volume_load"], 1) or None
        s["movements"] = len({e["ex"] for e in s["entries"]})
        sessions.append(s)
    sessions.sort(key=lambda s: s["date"], reverse=True)

    # Per movement: the progression line, plus the current best, which is the number the athlete
    # actually looks for. "Best" is top load, tie-broken by reps — 30x10 beats 30x8. An assumed load
    # can and does win that comparison against a stated one on the same day, so `best` carries its
    # own `kg_src` through from the row and the panel has to show it.
    mv = {}
    for ex, hist in movements.items():
        hist.sort(key=lambda h: h["date"])
        weighted = [h for h in hist if h.get("kg") is not None]
        timed = [h for h in hist if h.get("secs") is not None]
        best = None
        if weighted:
            best = max(weighted, key=lambda h: (h["kg"], h.get("reps") or 0))
        elif timed:
            best = max(timed, key=lambda h: h["secs"])
        elif hist:
            best = max(hist, key=lambda h: h.get("reps") or 0)
        mv[ex] = {"history": hist, "best": best, "n": len(hist),
                  "kind": "weighted" if weighted else ("timed" if timed else "bodyweight"),
                  "last": hist[-1] if hist else None}

    prog, prog_bad = progress(live)
    return {"generated": int(time.time()),
            "count": len(sessions),
            "entries": len(rows),
            # In the feed, not only in the journal: a panel that quietly shows fewer rows than the
            # log holds is the thing this module just failed at. 0 is the normal case.
            "skipped": skipped,
            # Rows the log holds that this feed is not the reader for — cardio warm-ups and session
            # prose. Published for the same reason `skipped` is: the count is the only thing that
            # says the panel is showing fewer rows than the log. Unlike `skipped`, it is expected
            # to be non-zero, which is exactly why it must not be reported as a fault.
            "notes": notes,
            # Rows that are ON the panel but whose set count the log does not hold. Unlike
            # `skipped` nothing is withheld, and unlike `notes` they are strength entries — but
            # their volume load is absent and their session's set total is a floor, so the count
            # is published for the same reason the other two are: the feed says what it does not
            # know rather than letting a short number pass for a complete one.
            "sets_unknown": sum(1 for r in rows if r.get("sets") is None),
            # Rows the log holds and the athlete's own correction took off the panel. Published
            # beside `skipped` and `notes` for the same reason they are: this feed says what it is
            # not showing. Distinct from both — nothing is wrong with a retracted row, and it is a
            # strength entry, it has simply been replaced by a later one.
            "superseded": retracted,
            # Stated in the feed so the UI can label it honestly rather than implying kilograms.
            "volume_note": "volume load = sets x reps x kg; an index comparable only against itself",
            "sessions": sessions,
            "movements": mv,
            # Per-lift estimated-1RM series for the panel's small multiples; see PROGRESS.
            "progress": prog,
            "progress_note": "line = est. 1-rep max from weight x reps (Epley; trend, not a true max)",
            # Rows a progress panel could not read, counted for the same reason `skipped` is.
            # Those rows still reach the tables above if they pass the gate; this is the chart's count.
            "progress_skipped": prog_bad}


def main(argv):
    out = Path(argv[0]) if argv else OUT
    data = build()
    out.parent.mkdir(parents=True, exist_ok=True)
    json.dump(data, open(out, "w"), separators=(",", ":"))
    print("strength: %d session(s), %d entries, %d movement(s), %d skipped, %d note/cardio row(s),"
          " %d with no set count, %d superseded, %d progress panel(s) (%d row(s) unreadable) -> %s"
          % (data["count"], data["entries"], len(data["movements"]), data["skipped"],
             data["notes"], data["sets_unknown"], data["superseded"], len(data["progress"]),
             data["progress_skipped"], out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
