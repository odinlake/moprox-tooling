#!/usr/bin/env python3
"""check.py — is each data lane fresh, and is what arrived any good?

The incident queue is fed by systemd unit failures, which only ever sees units that FAIL. This
covers the other class: the unit exits 0, the timer is green, and the data is quietly wrong. A
breach here logs a journal record carrying the sink's MSGID_LANE_STALE, so it aggregates into the
same queue as a unit failure — one incident per lane, deduped by UNIT=lane-<name> — with no changes
needed on the sink side.

Exit status is 0 even when lanes are stale: the breach IS the output, and failing the unit as well
would raise a second, duplicate incident for the checker itself. A non-zero exit here means the
checker is broken, which is a different thing and should look different.

    check.py            evaluate; log breaches ONLY when running as freshness.service
    check.py --dry      evaluate and print; log nothing
    check.py --live     evaluate and log breaches whatever unit this is — deliberate, and it puts
                        records in the operator's queue that nothing downstream can tell from real

A breach raised by hand is a real incident at the sink: see `may_raise` for the two times that has
happened and why the default is now the unit check rather than the operator's memory.
"""
import glob as globmod
import json, os, re, socket, subprocess, sys, time
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog

LANES = Path(__file__).resolve().parent / "lanes.json"
MSGID_LANE_STALE = "6d0a9d7d5f1c4a3b8e2c74f0a1b93e55"     # must match logview/server.py
OWN_UNIT = "freshness.service"                            # must match freshness.service
HOUR = 3600.0
# The whole MESSAGE of a breach record, in characters. logview serves at most 8000 chars of any
# row (moprox-homelab services/logview/server.py, MAX_MSG) and its truncation marker says how long
# the record was but not where the rest is, so the emitter stays under that transport and cuts the
# lane NOTE itself, with a pointer to lanes.json. Issue i-20261206-151937.
# Every char between this and that 8000 is note text logview WOULD have served and this cuts
# anyway, so the margin is 100 and not the 2000 it shipped with. At 6000 the one lane the bound
# changes (ultrahuman, note 9303) carried 5886 note chars where the unbounded record reached
# logview with 7889 — 2003 chars WORSE than no bound at all, and those 2003 held the note's only
# mentions of the field the lane reads, of its 44 h limit, and of the sentence saying the rule
# above them is superseded. The 100 is the price of what this repo cannot read: whether the
# transport's bound is inclusive, and LOGVIEW_MAX_MSG (unset, so 8000 is live) being lowered a
# little. Nothing else bounds the record below the transport — it reaches journald in one datagram,
# whose ceiling on claude-dev is a 212992-byte sndbuf.
# The READERS cut lower, though, and from the record's first char. logview's incident row serves a
# lane-stale record's whole DETAIL: everything up to the first ` | `, capped at 1000 chars, and
# when the detail is under 300, the first 300 chars of the record, so the start of the note too
# (moprox-homelab services/logview/server.py _row_message(); i-20261210-201056). incident_triage
# reads the first 600 chars of that row and incident_digest the first 100. So a detail no longer
# has to fit 300, and it could not be held to it: its width is data (file names, file counts, the
# interior gaps) plus what main() appends. Of those appends `[expected_stale ended D]` (34 chars)
# and `[raised alone: ...]` are of fixed width, but the fold's `; also covers lane X: ...` is X's
# WHOLE detail and is not. What still holds: the important clause goes first and a detail stays
# short, for the digest's 100 and triage's 600, and nothing appended to a detail quotes free text
# or instructions. Those live in the lane note and lanes.json (i-20261210-141415).
# SEPARATORS. ` | ` belongs to breach_message() alone: the FIRST ` | ` in a record is the
# detail|note boundary, so no detail may contain it. `; ` is fold_implied's (`; also covers lane
# ...`), the item separator inside a clause, and a fixed-prose rider on the clause before it
# (json_newest's `; nothing has regenerated it`, json_stamp's `; the file's mtime is younger and
# says nothing`) — wording that is byte-identical whatever the numbers are, so there is no second
# measurement there for a reader to split off. A check that reports more than one clause in one
# detail joins them with DETAIL_SEP, which nothing else emits (i-20261210-191423: filename_period
# joined its two clauses with ` | `, and a reader splitting statements-halifax's row on the first
# one measured a 171-char detail where it was 319). The test for a clause is that it varies
# independently of the clause before it: jsonl_newest's floor report and json_dir_newest's hollow
# count both do, and both used `; ` until 2026-12-13.
RECORD_MAX = 7900
DETAIL_SEP = " // "

# The furthest ahead an `expected_stale` pause may end. The point of the end date is that a pause
# expires on its own, and shape validation alone does not get that: `2027-01-10` mistyped one
# character as `2927-01-10` is a well-formed date 900 years out, which would silence the lane for
# the rest of the estate's life with no err and no second look. 90 days is 2.7x the longest gap the
# operator has declared (2026-12-08..2027-01-10, 33 d, the house move). Priced against the typo
# class it is for: the 34 single-digit slips of the live value's YEAR or MONTH that land in the
# future reach 63..2556729 days out, and this bound refuses 33 of them — the one it admits is
# 01->02, at 63 days, which is still a pause that expires. The 11 day-digit slips (33..52 d out)
# all pass, correctly: they are not pauses with no end. See expected_stale().
PAUSE_MAX_DAYS = 90

# Estate services sit on 10.10.10.0/24, which `no_proxy` names in CIDR form. curl parses that and
# goes direct; urllib.request.proxy_bypass does NOT parse CIDR, so a bare urlopen to an estate IP
# is routed into the proxy at 10.10.10.2:3128 and answered 403 — which reads exactly like an auth
# failure or an outage and would make this checker cry stale about a healthy lane. Same idiom as
# services/metrics/collect.py. See moprox-memory/localnews-lane-stalled-and-unwatched.md.
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def expand(pattern):
    return sorted(globmod.glob(os.path.expanduser(pattern)))


def parse_ts(v):
    """Accept ISO8601 (with or without offset), YYYY-MM-DD, or an epoch number. None if unusable."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v if v < 1e11 else v / 1000.0)
    s = str(v).strip()
    # Technogym writes `2026-10-06 12:11:45 +01:00` — a space before the offset, which is not
    # ISO 8601. The 3.13 we run on accepts it, so this is hygiene against an interpreter that does
    # not rather than a fix for an observed break; UNVERIFIED on any other version. It is here and
    # not in one caller because every lane reading a vendor clock wants it, and the failure mode it
    # guards is the silent one — an unparseable stamp is `None`, which reads as "no usable value".
    s = re.sub(r"(?<=\d) (?=[+-]\d{2}:?\d{2}$)", "", s)
    try:
        d = datetime.fromisoformat(s)
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        return None


def dig(doc, path):
    """Read a dotted field path out of nested dicts. None if any hop is missing or not a dict.

    Polar writes one file per exercise as `{"summary": {...}, "hr": {...}}`, so the only clock the
    DATA sets — `summary.upload_time` — is one level down, and `json_dir_newest` could not reach it.
    Deliberately not recursive-search: a path that does not resolve yields None, which the callers
    already report as "no usable value", rather than silently matching a same-named key elsewhere.
    """
    for part in str(path).split("."):
        if not isinstance(doc, dict):
            return None
        doc = doc.get(part)
    return doc


def read_jsonl(paths, skips):
    for p in paths:
        try:
            with open(p) as f:
                for i, ln in enumerate(f, 1):
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        yield json.loads(ln)
                    except Exception as exc:
                        # `Skips` has no .skip() — that is errlog's module-level one-liner, and this
                        # was the only site in the repo calling it on the instance. The resulting
                        # AttributeError was raised INSIDE this handler, so the outer except below
                        # caught it, reported the false "cannot read <file>", and abandoned the rest
                        # of the file: one truncated append hid every record after it. Measured at
                        # 5b3598a on a 3-line fixture (old row, bad line, row dated now) —
                        # check_jsonl_newest returned "newest record is 58718.6 h old" for a lane
                        # holding a record from this second. The corrupt-line net was the thing that
                        # broke, so the lane it guards fails toward a false alarm on one bad byte,
                        # and jsonl_fraction fails the other way: the window lands past the bad line,
                        # total drops under min_records, and the lane stops judging in silence.
                        # The location goes in the exception so the single report still names it.
                        skips.add(ValueError(f"{os.path.basename(p)}:{i} unparseable: "
                                             f"{type(exc).__name__}: {exc}"))
        except Exception as exc:
            errlog.err(f"freshness: cannot read {p}", exc)


def check_newest_file(lane, skips):
    paths = expand(lane["glob"])
    if not paths:
        return f"no files match {lane['glob']}"
    newest = max(os.path.getmtime(p) for p in paths)
    age = (time.time() - newest) / HOUR
    if age > lane["max_age_h"]:
        return (f"newest file is {age:.1f} h old (limit {lane['max_age_h']} h) — "
                f"{os.path.basename(max(paths, key=os.path.getmtime))}")
    return None


ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def known_gaps(lane):
    """The (from, to) basename pairs a filename_period lane declares as permanent holes.

    Empty when the key is absent. A malformed value (not a list, an entry that is not an object,
    a from/to that is not a non-empty string, an empty why) is an err naming the lane on every
    run and the WHOLE key is ignored, so the lane raises as normal: a typo must hide nothing.
    Not a ValueError out of the check, which main() would report and then skip the lane, i.e.
    silence it — the same rule expected_stale follows.
    """
    kg = lane.get("known_gaps")
    if kg is None:
        return set()
    pairs = set()
    problem = None
    if not isinstance(kg, list):
        problem = f"is {type(kg).__name__}, not a list"
    else:
        for i, e in enumerate(kg):
            if not isinstance(e, dict):
                problem = f"entry {i} is {type(e).__name__}, not an object"
                break
            fr, to, why = e.get("from"), e.get("to"), e.get("why")
            if not (isinstance(fr, str) and fr.strip() and isinstance(to, str) and to.strip()):
                problem = f"entry {i} lacks a from/to basename: {e!r}"
                break
            if not (isinstance(why, str) and why.strip()):
                problem = f"entry {i} has an empty why: {e!r}"
                break
            pairs.add((fr, to))
    if problem:
        errlog.err(f"freshness: lane {lane.get('name')} has a malformed known_gaps ({problem}); "
                   f"ignoring it, every hole is reported")
        return set()
    return pairs


def check_filename_period(lane, skips):
    """Age of the newest period an archive of dated files CLAIMS to cover, read from the filenames.

    For an archive whose members name the period they are evidence for, and whose arrival time is
    recorded nowhere else. `statements/amex/2026-05-11_2026-06-10.pdf` and
    `statements/halifax/2026-07-05.pdf` are both of that shape: the newest date in the basename is
    the end of the newest covered period, and nothing INSIDE the file is read — the lane asks
    whether the archive has grown, not whether a parse succeeded.

    `newest_file` is not a weaker version of this, it is a different measurement, and on a
    git-tracked archive it is a measurement of the checkout. Measured on the live tree 2026-10-05:
    mtime says the newest file under statements/amex is 1431.1 h old and names
    `2026-01-11_2026-02-10.pdf` — a FEBRUARY statement — because a checkout rewrites every mtime and
    does not preserve their order. statements/halifax reports the same 1431.1 h from a different
    file. Both numbers are the age of the checkout, so above any threshold the lane reads stale
    forever and below it reads ok forever, whatever the archive does. The periods themselves were
    2819.6 h (Amex) and 2219.6 h (Halifax) old at that moment, and neither card had gained a file in
    over three months. Same hazard check_json_stamp names, one step worse.

    A matching file the lane cannot read a period out of is counted into `skips` rather than
    ignored: it is a member of the archive this lane cannot see, and if it is the only one the lane
    breaches below on `newest is None`. Both ways of being unreadable count — no YYYY-MM-DD in the
    basename at all, and one that is date-SHAPED but is no real date (`2026-04-31.pdf`, a 31st of
    April). The second matters more than the first, because it is the one nobody spots by eye, and
    because dropping it leaves the detail BYTE-IDENTICAL to the archive that really is missing that
    period: the hole either side of the dropped file is reported as "a period the archive never
    filed" when the statement is in fact filed and misnamed, or, if the dropped file is the tip,
    the tip clause names the second-newest period as the newest. The skip is the only surface that
    distinguishes those from a genuine hole.

    THE TIP IS NOT THE ARCHIVE. Reducing the periods to max() answers "has the archive grown",
    which says nothing about its body: an archive with any number of missing middle periods reads
    ok the moment one recent file lands. That is not hypothetical here —
    `statements/halifax/2025-02-03.pdf -> 2025-04-03.pdf` is a 59-day step where the other 16
    consecutive steps in that archive are 28..33 d, and the mail corpus carries a Halifax
    "statement is ready" announcement on 2025-03-04 for the statement in between, which was never
    filed (moprox-memory/statement-lanes-max-only-blind-to-holes). The lane has never reported it,
    and this lane's own note in lanes.json already calls that hole "the class of thing this lane is
    for". So the interior steps are compared too, against the SAME `max_age_h`: no second knob to
    calibrate, and the threshold is conservative in the right direction, because an interior step
    has no availability lag in it. On a monthly archive 56 d cannot be reached without a period
    having been skipped, while the widest routine step observed on either card is 33 d.

    KNOWN GAPS. A hole that can never be filled (that 2025-03 Halifax statement: no bank still
    serves it, and the operator left it out of the 2026-12-14 upload) would otherwise breach hourly
    for ever and teach the reader to skip exactly this clause. `known_gaps` on the lane,
    `[{"from": "<basename>", "to": "<basename>", "why": "..."}]`, drops a hole from the report
    only when BOTH basenames of the consecutive pair equal one entry. Deliberately nothing wider: no
    date ranges, no wildcards, so a new hole, or a wider one that starts or ends at one of those
    files (the next file going missing too), still breaches, and filing the missing period makes
    the pair, and with it the exemption, stop existing. The tip clause is not affected. A malformed
    value hides nothing; see known_gaps() (i-20261215-174255).
    """
    paths = expand(lane["glob"])
    if not paths:
        return f"no files match {lane['glob']}"
    periods = []
    for p in paths:
        found = ISO_DATE.findall(os.path.basename(p))
        if not found:
            skips.add(ValueError(f"{os.path.basename(p)} carries no YYYY-MM-DD period in its name"))
            continue
        t = parse_ts(max(found))
        if t is not None:
            periods.append((t, os.path.basename(p)))
        else:
            skips.add(ValueError(f"{os.path.basename(p)} names a period {max(found)} that is not "
                                 f"a real date"))
    if not periods:
        return (f"no usable YYYY-MM-DD period in the name of any of {len(paths)} file(s) "
                f"matching {lane['glob']}")
    periods.sort()
    limit = lane["max_age_h"]
    newest, newest_in = periods[-1]
    # Sorted by period, so consecutive pairs are consecutive covered periods whatever order the
    # glob came back in, and whatever the two naming conventions do to lexical order.
    declared = known_gaps(lane)
    holes = [f"{a_name} -> {b_name} ({(b - a) / HOUR / 24:.0f} d)"
             for (a, a_name), (b, b_name) in zip(periods, periods[1:])
             if (b - a) / HOUR > limit and (a_name, b_name) not in declared]
    age = (time.time() - newest) / HOUR
    # Holes FIRST, then the tip: the readers cut from the record's first char (see RECORD_MAX; the
    # incident row itself cut at 300 when this was ordered), and the hole is the clause a reader
    # cannot get elsewhere, while "the archive stopped" is what the tip of every sibling lane says
    # too. With the tip leading and a 71-char gloss on it, statements-halifax's detail was 319
    # chars behind a 31-char head and the row cut the whole hole report, on every record for 64
    # days (i-20261210-191423). The gloss now lives in the docstring only. Joined with DETAIL_SEP,
    # never breach_message's ` | `.
    parts = []
    if holes:
        parts.append(f"{len(holes)} interior gap(s) wider than the same {limit} h limit, each one "
                     f"at least one period the archive never filed: {'; '.join(holes)}")
    if age > limit:
        parts.append(f"newest covered period ends "
                     f"{datetime.fromtimestamp(newest, timezone.utc).date()}, {age:.1f} h ago "
                     f"(limit {limit} h) — {newest_in} of {len(paths)} file(s)")
    return DETAIL_SEP.join(parts) or None


def check_jsonl_newest(lane, skips):
    """Age of the newest record — counting only records that carry data, if the lane says which.

    A date the *collector* synthesises (from a filename, a loop counter, `date.today()`) measures
    whether the collector ran, not whether anything arrived: handed a successful-but-empty response
    it still writes a row dated today, and the lane reads ok forever. `require` is how such a lane
    names the payload evidence that makes a row count. Lanes whose timestamp comes from the event
    itself — `notifications`, whose `ts` is the captured event's own clock — need no `require`,
    because there no event means no row.

    What that misses is a REAL event from a device about to go dark again. A dying tablet wakes,
    posts "Battery less than 15%" and a Telegram digest inside 4 s, and goes flat: two genuine rows
    that buy a full `max_age_h` of green. On 2026-11-14 one such burst turned a 481 h outage green
    for 24 h, and two more on 2026-11-16 read as its recovery (i-20261117-150857). The optional lane
    key `min_distinct_hours` (int) is the answer: rows passing `require` must fall in at least that
    many distinct UTC clock hours of the trailing `max_age_h`, or the lane is stale. Absent, the
    verdict is exactly the newest-age one above.

    A floor of 1 is refused rather than admitted as a weak setting. The floor is only consulted
    below, after a row has been found whose age is inside `max_age_h` — that row is itself in the
    window, so `have` is never 0 and a floor of 1 can never be undercut. It is the silent-forever
    class `min_fraction`/`max_fraction` refuse for, and it is worse than absence rather than equal
    to it: behaviourally identical to omitting the key, while reading in lanes.json as a burst guard
    that IS configured, and one character from the 3 both live lanes carry. Driven over the
    2026-11-14 burst (2 rows 4 s apart) it returns ok where 2 and 3 both breach, and over 3000
    random in-window corpora it breached 0. A floor ABOVE what the window can hold stays legal: it
    breaches on every run and the text names both numbers, so it is loud and self-diagnosing where
    this one is neither.
    """
    floor = lane.get("min_distinct_hours")
    if floor is not None and (isinstance(floor, bool) or not isinstance(floor, int) or floor < 2):
        raise ValueError(f"min_distinct_hours must be an int >= 2 (1 can never be undercut), got "
                         f"{floor!r} — the lane is NOT being evaluated")
    paths = expand(lane["glob"])
    if not paths:
        return f"no files match {lane['glob']}"
    require = lane.get("require")
    newest, seen, stamps = None, 0, []
    for r in read_jsonl(paths, skips):
        seen += 1
        if require and not _match(r, require):
            continue
        t = parse_ts(r.get(lane["field"]))
        if t is not None and (newest is None or t > newest):
            newest = t
        if t is not None and floor is not None:
            stamps.append(t)
    if newest is None:
        if require and seen:
            return (f"{seen} record(s) present, none of them carrying data — no row satisfies "
                    f"`require` in {len(paths)} file(s)")
        return f"no usable '{lane['field']}' value in {len(paths)} file(s)"
    age = (time.time() - newest) / HOUR
    if age > lane["max_age_h"]:
        what = "newest record carrying data" if require else "newest record"
        return (f"{what} is {age:.1f} h old (limit {lane['max_age_h']} h), "
                f"at {datetime.fromtimestamp(newest, timezone.utc).isoformat(timespec='seconds')}")
    if floor is not None:
        return _distinct_hours_breach(stamps, floor, lane["max_age_h"], newest)
    return None


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def _distinct_hours_breach(stamps, floor, max_age_h, newest):
    """Breach text if rows in the trailing window span fewer than `floor` distinct clock hours.

    Also names the last time the lane MET the floor — the newest row whose own trailing window held
    >= floor distinct hours — because that, not the burst row, is when arrival actually stopped.
    One pass over the sorted stamps with a sliding window of hour-bucket counts.
    """
    now, span = time.time(), max_age_h * HOUR
    have = len({int(t // HOUR) for t in stamps if now - span < t <= now})
    if have >= floor:
        return None
    stamps = sorted(stamps)
    counts, lo, met = {}, 0, None
    for t in stamps:
        h = int(t // HOUR)
        counts[h] = counts.get(h, 0) + 1
        while stamps[lo] <= t - span:
            g = int(stamps[lo] // HOUR)
            counts[g] -= 1
            if not counts[g]:
                del counts[g]
            lo += 1
        if len(counts) >= floor:
            met = t
    last = (f"last met at {_iso(met)}, {(now - met) / HOUR:.1f} h ago" if met is not None
            else "never met in the archive")
    # The floor report is a second clause, not a rider: `last` swaps between a timestamp and
    # "never met in the archive" under an identical leading clause, so it joins with DETAIL_SEP.
    return (f"rows in only {have} distinct clock hour(s) of the last {max_age_h} h (floor "
            f"{floor}) — newest {_iso(newest)}, {(now - newest) / HOUR:.1f} h ago"
            f"{DETAIL_SEP}floor {last}")


OPERATORS = ("equals", "matches", "notnull", "at_least", "nonempty")


def _match(rec, spec):
    """Does one record satisfy one predicate? Raises on a predicate this checker cannot read.

    An unreadable spec used to fall off the end and return False for every record, which is not a
    non-match, it is "this lane is not being evaluated" wearing a non-match's clothes — and it is
    silent in the direction that matters. In a `where` clause every record is filtered out, `total`
    lands under `min_records`, check_jsonl_fraction returns None and the lane prints `ok`: one
    mistyped key switches a calibrated lane off for good with no journal record anywhere. The
    `require` and `predicate` positions fail the other way, into a confidently wrong breach —
    "N record(s) present, none of them carrying data" — whose named cause is the data.

    The main loop already applies exactly this discipline one level up: an unrecognised lane `kind`
    is an err-level line saying the lane is NOT being checked. Raising here routes an unrecognised
    operator into the same handler, so a config typo reaches the journal at err level and names the
    lane instead of being absorbed into an `ok`.
    """
    # `any_of` first: a composite spec names no field of its own.
    if "any_of" in spec:
        return any(_match(rec, s) for s in spec["any_of"])
    v = rec.get(spec["field"])
    if "equals" in spec:
        return v == spec["equals"]
    if "matches" in spec:
        return v is not None and re.search(spec["matches"], str(v)) is not None
    if "notnull" in spec:
        return (v is not None) == bool(spec["notnull"])
    if "nonempty" in spec:
        # `notnull` cannot see a hollow record: technogym writes `"activities": []` for a session
        # whose cardio detail came back empty, and an empty list is not null. Truthiness, so it
        # also rejects "", {}, 0 — all of which are a field present and carrying nothing.
        return bool(v) == bool(spec["nonempty"])
    if "at_least" in spec:
        try:
            return float(v) >= float(spec["at_least"])
        except (TypeError, ValueError):
            return False
    raise ValueError(f"predicate {sorted(spec)} names no operator this checker knows "
                     f"({'/'.join(OPERATORS)}/any_of) — the lane is NOT being evaluated")


def check_jsonl_fraction(lane, skips):
    """Of the records in the window that match `where`, what fraction satisfy `predicate`?

    A lane sets `min_fraction`, `max_fraction`, or both. `min_fraction` is a FLOOR and breaches when
    too FEW records satisfy the predicate — the degradation every other lane in this file watches
    for. `max_fraction` is a CEILING and breaches when too MANY do.

    The ceiling exists because lanes.json's own notifications note asked for it. The
    amex-alert-detail lane was a floor ("at least half of Amex alerts must carry an amount"); it
    did catch the 2026-08-06 changepoint, and then it had to be deleted on 2026-08-15 because the
    bare state is permanent and a floor held under a permanent breach fires forever. Nothing
    watched for the amounts coming BACK in the 56 days from then to 2026-10-10.

    That gap was an UNCONFIGURED LANE, not a missing operator, and the claim first committed here
    that the recovery was "inexpressible" with the old operator set is withdrawn. Breach direction
    is a property of the QUANTITY a lane measures, not of the operators: wherever the degraded
    state has a positive signature, a FLOOR on that signature already fires on recovery. It does
    here — of the 325 Amex alerts logged between the changepoint and 2026-10-10T11:00Z, 319 are the
    one literal sentence "There was a transaction on your card ending with 11005." Against check.py at
    989309f6^, before `max_fraction` existed: the same where/window/min_records with
    predicate {matches: "There was a transaction"} and min_fraction 0.90 returns None on the live
    corpus and returns "only 10/85 (12%) ... (floor 90%)" when the 85 pre-changepoint alerts are
    replayed into the window.

    That floor is a recovery detector but NOT the same detector, and the difference is a false-fire
    band: the two quantities dissociate. Of the 6 non-bare alerts in those 325, only 4 carry an
    amount — the monthly "statement is ready" notice is non-bare and amount-free — so a 336 h window
    can hold 3 non-bare against at most 2 amount-bearing (measured maxima over all 51 such windows).
    Run on real rows, the floor therefore breaches on the routine monthly trio alone at every
    n = 20..29 while the ceiling stays silent, and min_records 20 does not cover it. Real traffic has
    never been that quiet — the smallest 336 h window in the whole Amex corpus is n=32, three alerts
    above the band — which is exactly why a sweep of the observed windows finds neither form firing.
    The ceiling's real value is the case that lane does NOT have — where
    "degraded" is the ABSENCE of a pattern and nothing positive names it, so there is no floor to
    put a threshold on — plus saying what it means in the direction a reader expects.

    WHICH records is one of two things, and a lane names exactly one. `window_h` takes those whose
    stamp falls in the trailing hours: right for a stream with a real clock. `last_n` takes the
    newest N records matching `where`, whenever they were written: right for a file with one row per
    day, where the trailing-hours edge moves while the file does not. Lane ultrahuman-coverage
    (field `date`, window_h 240) shed one row at each UTC midnight, and on 2026-12-11T00:03Z that
    stepped 6/10 to 5/9 and ok to STALE with no write to the file in 12 h (i-20261211-101241,
    moprox-memory/coverage-lane-verdict-set-by-midnight-window-edge). A `last_n` verdict changes
    only when the file does. What it gives up is age: its N rows may be old, and saying so is the
    job of a jsonl_newest lane on the same file. Naming both or neither raises, and so does a
    window_h that is not a positive number of hours: a window nothing can fall in reads `ok`.

    Neither bound present is a config error, not an empty lane: it would compute a fraction and
    compare it against nothing, i.e. print `ok` forever. It raises, for the reason _match raises.
    """
    if "min_fraction" not in lane and "max_fraction" not in lane:
        raise ValueError("a jsonl_fraction lane must set min_fraction (floor), max_fraction "
                         "(ceiling) or both — the lane is NOT being evaluated")
    # And the bound has to be a fraction. A floor of 0 can never be undercut and a ceiling of 1 can
    # never be exceeded, so either one evaluates to `ok` on every run for the rest of the estate's
    # life with no err — the silent-forever class PAUSE_MAX_DAYS refuses for a pause's end date,
    # and one keystroke away from the values lanes.json carries today: of the 94 single-character
    # numeric edits of `min_fraction: 0.6` and `max_fraction: 0.1`, driven through this function on
    # corpora at 0%, 17% and 100%, 20 were crossed by none of the three (`0.1` -> `1.1`, `10.1`,
    # `90.1`; `0.6` -> `0.0`, `-0.6`), so the lane watching for Amex alert detail to return would
    # have gone quiet for good while reporting itself ok. A floor of 1.0 ("every record") and a
    # ceiling of 0.0 ("none may") are real settings and stay legal; their opposites are not.
    for key, shape, inside in (("min_fraction", "(0, 1]", lambda v: 0 < v <= 1),
                               ("max_fraction", "[0, 1)", lambda v: 0 <= v < 1)):
        v = lane.get(key)
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not inside(v):
            raise ValueError(f"{key} must be a number in {shape}, not {v!r} — the lane is NOT "
                             f"being evaluated")
    last_n = lane.get("last_n")
    if ("window_h" in lane) == (last_n is not None):
        raise ValueError("a jsonl_fraction lane must set exactly one of window_h (trailing hours) "
                         "and last_n (newest N matching records) — the lane is NOT being evaluated")
    if last_n is not None and (type(last_n) is not int or last_n < 1):
        raise ValueError(f"last_n must be a whole number >= 1, not {last_n!r} — the lane is NOT "
                         f"being evaluated")
    # And the SAME guard on the alternative declared one line above. A window of 0 or fewer hours
    # puts `cutoff` at now or in the future, so every record is dropped by `t < cutoff`, `total`
    # lands at 0, 0 is under any min_records >= 1 and the function returns None — `ok`, for ever,
    # with nothing at any level: the silent-forever class this function already refuses three ways
    # (no bound, a floor of 0, a ceiling of 1) and `last_n` refuses above. Driven on a 60-row Amex
    # corpus where 55 rows carry detail, the shipped 336 h window reports `55/60 (92%) ... ABOVE the
    # ceiling 10%` and window_h 0, -336, 0.0 and True all return None. A bool is excluded for the
    # reason min_fraction excludes it: `True` is an int to isinstance and would silently mean 1 h.
    # A non-number reached `time.time() - window_h * HOUR` and errored as a bare TypeError naming
    # neither the key nor the lane; it is refused here with the others.
    window_h = lane.get("window_h")
    if last_n is None and (isinstance(window_h, bool)
                           or not isinstance(window_h, (int, float)) or window_h <= 0):
        raise ValueError(f"window_h must be a positive number of hours, not {window_h!r} — no "
                         f"record can fall in a trailing window of that length, so the lane would "
                         f"read ok for ever; it is NOT being evaluated")
    paths = expand(lane["glob"])
    if not paths:
        return f"no files match {lane['glob']}"
    cutoff = None if last_n is not None else time.time() - lane["window_h"] * HOUR
    rows = []                           # (stamp, satisfies predicate), `where`-matching rows only
    for r in read_jsonl(paths, skips):
        t = parse_ts(r.get(lane["field"]))
        if t is None or (cutoff is not None and t < cutoff):
            continue
        if not _match(r, lane["where"]):
            continue
        rows.append((t, bool(_match(r, lane["predicate"]))))
    if last_n is not None:
        # By stamp, not file order: a backfill may append an old date. sorted() is stable, so rows
        # sharing a stamp keep file order and the cut among them is the same on every run.
        rows = sorted(rows, key=lambda x: x[0])[-last_n:]
        scope = f"the newest {last_n} matching records"
    else:
        scope = f"matching records in the last {lane['window_h']} h"
    total, good = len(rows), sum(g for _, g in rows)
    if total < lane.get("min_records", 1):
        return None                     # too little traffic to judge; not a breach
    frac = good / total
    floor, ceiling = lane.get("min_fraction"), lane.get("max_fraction")
    if floor is not None and frac < floor:
        return (f"only {good}/{total} ({frac:.0%}) of {scope} satisfy the predicate "
                f"(floor {floor:.0%})")
    if ceiling is not None and frac > ceiling:
        return (f"{good}/{total} ({frac:.0%}) of {scope} satisfy the predicate, "
                f"ABOVE the ceiling {ceiling:.0%}")
    return None


def check_json_newest(lane, skips):
    """Age of the newest record inside a JSON document on disk.

    For a DERIVED artifact — one JSON object holding a list of records, written by a script rather
    than appended to by a collector. `path` names the list inside the document ("" if the document
    is itself the list).

    `newest_file` cannot do this job. These artifacts are git-tracked, so their mtime is when the
    checkout last wrote them, which every pull moves and which says nothing about whether the
    producer ever ran again: a file regenerated once and then abandoned keeps a fresh mtime
    forever. Reading the records' own clock is the whole point.
    """
    paths = expand(lane["glob"])
    if not paths:
        return f"no files match {lane['glob']}"
    newest, newest_in, read = None, None, 0
    for p in paths:
        try:
            doc = json.loads(Path(p).read_text())
        except Exception as exc:
            # One unreadable artifact must not decide the lane for the others, and must not be
            # silent either. If it was the only one, `newest` stays None and the lane breaches below.
            errlog.err(f"freshness: cannot read {p}", exc)
            continue
        read += 1
        for key in [k for k in str(lane.get("path", "")).split(".") if k]:
            doc = doc.get(key) if isinstance(doc, dict) else None
        if not isinstance(doc, list):
            return (f"{os.path.basename(p)} holds no list at {lane.get('path', '')!r} — "
                    f"the artifact's shape is not what this lane was written against")
        for r in doc:
            t = parse_ts(r.get(lane["field"])) if isinstance(r, dict) else None
            if t is not None and (newest is None or t > newest):
                newest, newest_in = t, p
    if newest is None:
        return (f"no usable '{lane['field']}' value in {read} readable file(s) "
                f"of {len(paths)} matching {lane['glob']}")
    age = (time.time() - newest) / HOUR
    if age > lane["max_age_h"]:
        return (f"newest record in {os.path.basename(newest_in)} is {age:.1f} h old "
                f"(limit {lane['max_age_h']} h), at "
                f"{datetime.fromtimestamp(newest, timezone.utc).isoformat(timespec='seconds')} — "
                f"the file's own mtime says nothing here; nothing has regenerated it")
    return None


def check_json_dir_newest(lane, skips):
    """Age of the newest record in a DIRECTORY of one-record-per-file JSON — data only, if asked.

    `newest_file` cannot do this job, for two separate reasons, and `technogym/cardio/*.json` has
    now been bitten by both:

    - It reads **mtime**, and these archives are git-tracked. On the box that wrote the file mtime
      happens to track arrival; on any fresh clone every mtime becomes the checkout time, so the
      lane reads ok forever (and `statements/` showed the mirror-image failure — see
      moprox-memory/finance-statements-stale-dropped-a-month). The record's own `startedOn` is the
      only clock the data sets.
    - It counts a file, not a measurement. Technogym writes `{"sport": "", "activities": []}` when
      a session's cardio detail comes back empty, and the fetcher never revisits an id it has
      written, so a hollow record is permanent AND resets this lane's clock. Three of them
      (idCr 1122/1123/1124, 2026-09-28..10-06) kept the lane green while the archive gained no
      data at all — the published census is
      moprox-memory/technogym-hollow-records-not-treadmill-population.md.

    `json_newest` is the sibling for one document holding a list; this is the sibling for one
    directory holding many documents. Same `require` vocabulary as `jsonl_newest`.

    `field` is a dotted path (see `dig`), because a one-record-per-file archive usually nests the
    record under a wrapper key — Polar's `summary.upload_time`. `require` is NOT dotted; no lane
    needs it yet and inventing the vocabulary unused is how a file like this stops being verified.
    """
    paths = expand(lane["glob"])
    if not paths:
        return f"no files match {lane['glob']}"
    require = lane.get("require")
    newest, newest_in, read, kept = None, None, 0, 0
    for p in paths:
        try:
            doc = json.loads(Path(p).read_text())
        except Exception as exc:
            # As in check_json_newest: one unreadable member must not decide the lane for the
            # others, and must not be silent. If it was the only one the lane breaches below.
            errlog.err(f"freshness: cannot read {p}", exc)
            continue
        read += 1
        if not isinstance(doc, dict):
            return (f"{os.path.basename(p)} holds {type(doc).__name__}, not one JSON object — "
                    f"the archive's shape is not what this lane was written against")
        if require and not _match(doc, require):
            continue
        kept += 1
        t = parse_ts(dig(doc, lane["field"]))
        if t is not None and (newest is None or t > newest):
            newest, newest_in = t, p
    if newest is None:
        if require and read and not kept:
            return (f"{read} file(s) present, none of them carrying data — no record satisfies "
                    f"`require` in {lane['glob']}")
        return (f"no usable '{lane['field']}' value in {read} readable file(s) "
                f"of {len(paths)} matching {lane['glob']}")
    age = (time.time() - newest) / HOUR
    if age > lane["max_age_h"]:
        what = "newest record carrying data" if require else "newest record"
        # The hollow count is a second clause — it survives when the age clause is dropped and
        # varies on its own — so it joins with DETAIL_SEP, not `; `. See SEPARATORS.
        hollow = f"{DETAIL_SEP}{read - kept} of {read} file(s) carry no data" if require else ""
        return (f"{what} is {age:.1f} h old (limit {lane['max_age_h']} h) — "
                f"{os.path.basename(newest_in)} at "
                f"{datetime.fromtimestamp(newest, timezone.utc).isoformat(timespec='seconds')}"
                f"{hollow}")
    return None


def check_json_stamp(lane, skips):
    """Age of a derived artifact's OWN generation stamp.

    The sibling kind above needs a list of dated records inside the document. A one-shot artifact
    need not have one: `finance/statements.json` is month×category×card aggregates with no record
    clock at all, and the only thing in it that knows when its producer ran is the scalar
    `generated: int(time.time())` that `finance/build.py` stamps at the top level. `field` is a
    dotted path to that scalar.

    `newest_file` is not a substitute here and the understatement is not small. Measured on
    finance/statements.json 2026-10-04: its own stamp says it was generated 714.0 h ago, its mtime
    says 568.3 h — 145.7 h of staleness that a mtime lane cannot see, because the checkout rewrote
    the file long after the producer last ran. Reading the producer's own clock is the whole point,
    for the same reason check_json_newest gives.
    """
    paths = expand(lane["glob"])
    if not paths:
        return f"no files match {lane['glob']}"
    newest, newest_in, read = None, None, 0
    for p in paths:
        try:
            doc = json.loads(Path(p).read_text())
        except Exception as exc:
            # One unreadable artifact must not decide the lane for the others, and must not be
            # silent either. If it was the only one, `newest` stays None and the lane breaches below.
            errlog.err(f"freshness: cannot read {p}", exc)
            continue
        read += 1
        for key in [k for k in str(lane["field"]).split(".") if k]:
            doc = doc.get(key) if isinstance(doc, dict) else None
        t = parse_ts(doc)
        if t is not None and (newest is None or t > newest):
            newest, newest_in = t, p
    if newest is None:
        return (f"no usable '{lane['field']}' stamp in {read} readable file(s) "
                f"of {len(paths)} matching {lane['glob']}")
    age = (time.time() - newest) / HOUR
    if age > lane["max_age_h"]:
        return (f"{os.path.basename(newest_in)} was generated {age:.1f} h ago "
                f"(limit {lane['max_age_h']} h), at "
                f"{datetime.fromtimestamp(newest, timezone.utc).isoformat(timespec='seconds')} — "
                f"that is the producer's own stamp; the file's mtime is younger and says nothing")
    return None


def check_http_json_newest(lane, skips):
    """Age of the newest record in a JSON array served by an estate HTTP service.

    For a lane whose store is a service rather than a file. The other kinds all read something on
    this box, and for such a lane there is nothing here whose mtime moves when the feed does — the
    consumer's own exit status is no evidence either, because a dead feed produces an empty work
    queue, which is exactly what a healthy idle run produces.

    An unreachable store is reported as a breach, not swallowed: from here it is indistinguishable
    from a store that is gone, and either way nothing is arriving. Which one it was is in `detail`.
    """
    url = lane["url"]
    try:
        recs = json.loads(DIRECT.open(url, timeout=lane.get("timeout_s", 60)).read())
    except Exception as exc:
        return f"cannot read {url} — {type(exc).__name__}: {exc}"
    if not isinstance(recs, list):
        return f"{url} did not answer with a JSON array — got {type(recs).__name__}"
    if not recs:
        return f"{url} returned no records"
    newest = None
    for r in recs:
        t = parse_ts(r.get(lane["field"]))
        if t is not None and (newest is None or t > newest):
            newest = t
    if newest is None:
        return f"no usable '{lane['field']}' value in {len(recs)} record(s) from {url}"
    age = (time.time() - newest) / HOUR
    if age > lane["max_age_h"]:
        return (f"newest record is {age:.1f} h old (limit {lane['max_age_h']} h), "
                f"at {datetime.fromtimestamp(newest, timezone.utc).isoformat(timespec='seconds')} "
                f"— {len(recs)} record(s) at {url}")
    return None


KINDS = {"newest_file": check_newest_file,
         "filename_period": check_filename_period,
         "jsonl_newest": check_jsonl_newest,
         "jsonl_fraction": check_jsonl_fraction,
         "json_newest": check_json_newest,
         "json_dir_newest": check_json_dir_newest,
         "json_stamp": check_json_stamp,
         "http_json_newest": check_http_json_newest}


JOURNAL_SOCKET = "/run/systemd/journal/socket"


def journal_field(key, value):
    """One field in journald's native wire format.

    `KEY=value\\n` cannot carry a newline, and a breach detail is free text built from whatever the
    lane check found, so a value containing one is sent in the binary form journald also accepts:
    the key, a newline, a 64-bit little-endian length, the raw bytes, a newline.
    """
    raw = str(value).encode("utf-8", "replace")
    if b"\n" in raw:
        return key.encode() + b"\n" + len(raw).to_bytes(8, "little") + raw + b"\n"
    return key.encode() + b"=" + raw + b"\n"


def journal_send(fields):
    """Hand one record to journald FROM THIS PROCESS, not from a child.

    journald does not trust what a sender says about itself: it reads the sender's pid out of the
    socket's SCM_CREDENTIALS and looks that pid's cgroup up to fill in `_SYSTEMD_UNIT` and
    `_SYSTEMD_INVOCATION_ID`. It does that when it DEQUEUES the datagram, which is not when the
    datagram was sent. `logger --journald` — what this used to shell out to — has already exited by
    then, so under any queueing at all the lookup finds no such pid and the record lands with no
    unit and no invocation id on it.

    That is not theoretical. On claude-dev, of 74 `lane polar STALE` records over 2026-09-04..08,
    14 arrived with no trusted unit, interleaved run by run — and an incident whose newest record
    lost its invocation id is one `get_incident_detail()` answers with `rows: []`, which is the same
    answer as a lane that never fired (moprox-memory/lane-stale-detail-unreachable.md). Sending
    from this long-lived process gives journald a pid that is still there to resolve.
    """
    payload = b"".join(journal_field(k, v) for k, v in fields)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC)
    try:
        sock.sendto(payload, JOURNAL_SOCKET)
    finally:
        sock.close()


def raising_unit():
    """Which systemd unit this process belongs to, read from its own cgroup.

    The unit name; `""` for a process in no unit at all (a login shell); `None` when the cgroup
    cannot be read. Handles cgroup v1's `N:ctl:/path` lines as well as v2's `0::/path`.
    """
    try:
        txt = Path("/proc/self/cgroup").read_text()
    except Exception:
        return None
    for line in txt.splitlines():
        for part in reversed(line.rsplit(":", 1)[-1].split("/")):
            if part.endswith((".service", ".scope")):
                return part
    return ""


def may_raise(argv=()):
    """Should a breach found right now become a real estate incident?

    A lane-stale record is indistinguishable at the sink from a production one, so any hand-run of
    this file lands in the operator's queue and stays there. It has happened twice, both times on
    `claude-loop`, which has never had a freshness unit installed: 25 synthetic `localnews` records
    on 2026-09-10 from a lane's differential test, and 2 `statements-*` records on 2026-10-10 from
    an agent evaluating a lane it had just edited. The rule written after the first
    (moprox-memory/lane-stale-row-from-a-fixture-run: "run `check.py --dry` when developing a lane")
    was prose with nothing enforcing it, and the second run broke it 28 days later.

    So within THIS file the trust is structural: only the installed unit raises. `--live` is the
    explicit override for a deliberate out-of-band run. An unreadable cgroup raises anyway — losing
    the only lane detector is a worse failure than one stray incident, so the unknown case fails OPEN.

    What this gate does NOT do is make the sink's lane-stale queue trustworthy, because the sink
    keys that kind off MESSAGE_ID alone: not the unit, not the priority, not the message shape, and
    not whether UNIT=lane-<name> names a lane that exists. 201 of the 228 lane-stale records logview
    holds for claude-loop are a demonstration — incidents lane-probe-a17ae1e3354b (200) and
    lane-probe-f6cc488e06e3 (1), emitted 2026-09-13 by loop@burndown.service through `logger`,
    ident `logger`, PRIORITY info, messages `burst <hex> N`, scored 8 and acked `noise`. Nothing
    reachable from this repo can gate that: the sink is logview's server, which lives on the
    monitoring host and is not in moprox-tooling.
    """
    if "--dry" in argv:
        return False
    if "--live" in argv:
        return True
    unit = raising_unit()
    return unit is None or unit == OWN_UNIT


def breach_message(lane, detail):
    """The MESSAGE of a lane's breach record: `lane <name> STALE: <detail> | <note>`.

    Pure, so it can be tested without a journal. When the whole thing fits in RECORD_MAX chars it
    is emitted as it always was. When it does not, the NOTE is cut at the last whitespace that fits
    and the record ends with a marker saying how much of the note is shown and where all of it is;
    the marker counts toward RECORD_MAX. The detail is never cut HERE: it leads the record, and the
    incident list serves it whole up to the first ` | ` (cap 1000 chars), while incident_triage
    reads 600 chars of that and incident_digest 100, so those two do cut a detail that runs past
    their bound (see RECORD_MAX; keep the important clause first and details short). A
    detail that by itself leaves no room for the marker gives a record over RECORD_MAX, with none
    of the note.
    """
    name = lane["name"]
    head = f"lane {name} STALE: {detail}"
    note = lane.get("note")
    if not note:
        return head
    whole = f"{head} | {note}"
    if len(whole) <= RECORD_MAX:
        return whole

    def marker(shown):
        return (f" …[note cut: {shown} of {len(note)} chars; whole note: moprox-tooling "
                f"services/freshness/lanes.json, lane \"{name}\"]")

    # Budget against the widest marker this note can get (`shown` has at most as many digits as
    # the total), so the real one always fits.
    room = RECORD_MAX - len(head) - len(" | ") - len(marker(len(note)))
    if room <= 0:
        return head + marker(0)
    cut = note[:room]
    if not note[room].isspace():
        # mid-word: back up to the last whitespace, unless the note has none to back up to
        words = cut.rsplit(None, 1)
        if len(words) == 2:
            cut = words[0]
    cut = cut.rstrip()
    if not cut:
        return head + marker(0)
    return f"{head} | {cut}{marker(len(cut))}"


def raise_incident(lane, detail, argv=None):
    """Log a journal record the sink aggregates as a lane-stale incident.

    Returns True if the record was sent. The gate lives here and not only in `main()` because this
    is the single choke point every caller — including a future fixture — has to come through.
    """
    if not may_raise(sys.argv[1:] if argv is None else argv):
        return False
    msg = breach_message(lane, detail)
    fields = [("MESSAGE_ID", MSGID_LANE_STALE), ("PRIORITY", "3"),
              ("UNIT", f"lane-{lane['name']}"), ("LANE", lane["name"]),
              ("MESSAGE", msg)]
    try:
        journal_send(fields)
    except Exception as exc:
        # Delivering the breach matters more than its attribution, so keep the old child as the
        # fallback — but say at err that we took it. A record too big for a datagram, or a missing
        # journal socket, is not a thing this should absorb quietly.
        errlog.err(f"freshness: in-process journal send failed for lane {lane['name']}, falling "
                   f"back to logger(1) — the record may land with no unit attached", exc)
        try:
            blob = "".join(f"{k}={v}\n" for k, v in fields)
            subprocess.run(["logger", "--journald"], input=blob, text=True, check=True, timeout=20)
        except Exception as exc2:
            # The whole point is that a degraded lane becomes visible; if we cannot say so, say THAT.
            errlog.err(f"freshness: could not raise the incident for lane {lane['name']} ({detail})",
                       exc2)
    return True


def fold_implied(lanes, breached):
    """Fold a breach into the lane that implies it, when BOTH breached in this run.

    `breached` is [(lane, detail)] in file order. A lane may name `"implied_by": "<lane>"`: its own
    breach follows from that lane's (technogym-cardio's newest record is never newer than polar's,
    so one missed week of training breaches both). Two incidents for one event read as two
    measurements, so when the named lane has breached too, this one is not raised; its detail is
    appended to the implying lane's instead. If the named lane is ok, errored, of an unknown kind
    or absent, nothing is folded and the lane is raised as always — the fold only ever acts on two
    breaches that already exist, so it cannot hide one. A named lane that breached inside an active
    `expected_stale` pause is not in `breached` either, so it folds nothing: the pause is not
    inherited, and main() says so in the detail of the lane raised alone (`[raised alone: ...]`).

    Returns (to_raise, folded): [(lane, detail)] to raise, and {folded lane name: lane it went to}.
    An `implied_by` naming no lane in the file is a typo that would otherwise disable the fold
    without a word, so it is an err on every run, breach or not. It disables that lane's OWN fold
    only: the lane is still a root, and a lane naming it is folded into it as usual.
    """
    names = {l.get("name") for l in lanes}

    def folds_somewhere(l):
        """Can `l`'s own breach be folded away? Only if its implied_by names another lane here."""
        imp = l.get("implied_by")
        return imp is not None and imp in names and imp != l.get("name")

    for l in lanes:
        imp = l.get("implied_by")
        if imp is not None and not folds_somewhere(l):
            errlog.err(f"freshness: lane {l.get('name')} has implied_by {imp!r}, which names no "
                       f"other lane in {LANES.name} — its breaches are NOT folded and are raised "
                       f"on their own", ValueError(imp))
    by_name = {l["name"]: l for l, _ in breached}
    folded = {}
    for l, _ in breached:
        imp = l.get("implied_by")
        # The chain test is whether the implying lane can fold ANYWHERE, not whether it spells the
        # key: an implied_by that names no other lane folds nothing, so such a lane is a root and
        # this one's detail has exactly one destination. Testing `"implied_by" in by_name[imp]`
        # instead made one typo cost two things — the lane below it was raised separately, which is
        # the two-incidents-for-one-event the fold exists to stop, and it was told so by an err
        # asserting a chain that does not exist. `"implied_by": null` had no typo err either, so
        # that false sentence was the only thing said about it (i-20261210-071131).
        if imp in by_name and imp != l["name"] and not folds_somewhere(by_name[imp]):
            folded[l["name"]] = imp
        elif imp in by_name and imp != l["name"]:
            # A chain or a ring would need a rule for where the detail ends up; no lane has one, so
            # say so rather than guess, and raise both.
            errlog.err(f"freshness: lane {l['name']} is implied_by {imp!r}, which itself has an "
                       f"implied_by — chains are not folded, both are raised", ValueError(imp))
    extra = {}
    for l, detail in breached:
        if l["name"] in folded:
            extra.setdefault(folded[l["name"]], []).append(
                f"; also covers lane {l['name']}: {detail}")
    to_raise = [(l, detail + "".join(extra.get(l["name"], [])))
                for l, detail in breached if l["name"] not in folded]
    return to_raise, folded


def expected_stale(lane, today):
    """A lane's declared pause: (state, until, why), state "active" | "ended" | None.

    `"expected_stale": {"until": "YYYY-MM-DD", "why": "<one line naming the source>"}` on a lane
    says the OPERATOR declared a gap (illness, a house move, a holiday), so its breach until that
    date is true and already explained. "active" while today's UTC date <= until: main() prints the
    breach and does not raise it. "ended" after: the breach is raised as always, with the pause
    named in its detail so the next reader starts from the history. None when the key is absent
    or malformed; a malformed one is an err from main() on every run, breach or not, and the lane
    raises as normal — a typo must not become a pause with no end, nor a pause that silently
    never took effect.

    A WELL-FORMED date more than PAUSE_MAX_DAYS ahead is malformed too, and that is the only
    spelling of "a pause with no end" the shape checks above cannot see: every slip that moves the
    year or the month leaves a valid YYYY-MM-DD, so refusing only the unparseable ones lets a
    one-character typo suppress the lane for centuries at no level at all.
    """
    es = lane.get("expected_stale")
    if es is None:
        return None, None, None
    until = es.get("until") if isinstance(es, dict) else None
    why = es.get("why") if isinstance(es, dict) else None
    if not (isinstance(until, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", until)):
        raise ValueError(f"until {until!r} is not a YYYY-MM-DD date")
    end = date.fromisoformat(until)                 # ValueError on 2027-02-30
    if (end - today).days > PAUSE_MAX_DAYS:
        raise ValueError(f"until {until} is {(end - today).days} days ahead, over the "
                         f"{PAUSE_MAX_DAYS}-day maximum for a declared pause")
    if not (isinstance(why, str) and why.strip()):
        raise ValueError(f"why {why!r} is empty")
    return ("active" if today <= end else "ended"), until, why.strip()


def main():
    live = may_raise(sys.argv[1:])
    skips = errlog.Skips("freshness: reading lane files")
    try:
        cfg = json.loads(LANES.read_text())
    except Exception as exc:
        errlog.err(f"freshness: cannot read {LANES} — NO lane is being checked", exc)
        return 1

    lanes = cfg.get("lanes", [])
    today = datetime.now(timezone.utc).date()
    breached = []                                   # (lane, detail), in file order
    expected = 0                                    # breached, inside a declared pause: not raised
    paused = {}                                     # those lanes: name -> the pause's `until`
    for lane in lanes:
        try:
            pause, until, why = expected_stale(lane, today)
        except Exception as exc:
            pause = None
            errlog.err(f"freshness: lane {lane.get('name')} has a malformed expected_stale "
                       f"{lane.get('expected_stale')!r} — it is IGNORED and the lane raises as "
                       f"normal", exc)
        fn = KINDS.get(lane.get("kind"))
        if fn is None:
            errlog.err(f"freshness: lane {lane.get('name')} has unknown kind "
                       f"{lane.get('kind')!r} — it is NOT being checked",
                       ValueError(lane.get("kind")))
            continue
        try:
            detail = fn(lane, skips)
        except Exception as exc:
            errlog.err(f"freshness: check for lane {lane.get('name')} raised", exc)
            continue
        if detail and pause == "active":
            # Printed every run, so this unit's own log keeps the true state; left out of
            # `breached`, so it is neither raised nor folded into another lane's incident, and no
            # other lane is folded away under it.
            print(f"EXPECTED {lane['name']}: {detail}  [not raised until {until}: {why}]")
            expected += 1
            paused[lane["name"]] = until
        elif detail:
            if pause == "ended":
                # The date only, not the `why`: it is free text of any length (241 chars on
                # polar) and would push the fold's `; also covers lane ...` toward the readers'
                # cuts (see RECORD_MAX). The why stays in lanes.json (i-20261210-141415).
                detail += f" [expected_stale ended {until}]"
            breached.append((lane, detail))
        else:
            print(f"ok     {lane['name']}")

    # Raising waits until every lane has been checked: a fold needs to know whether the implying
    # lane breached, and that lane may come later in the file (polar does, after technogym-cardio).
    # A pause is NOT inherited through implied_by: a lane whose implying lane breached inside a
    # pause is raised alone, under its own name, where without the pause it would have been folded
    # away. Its lane note reads a record under its name as "the implying lane did not breach", so
    # the record has to carry the exception itself. In the detail, not the note, and only the
    # diagnosis: a detail stays short for its readers (see RECORD_MAX), so what to do about it is
    # left to the lane note and lanes.json _doc (i-20261210-141415). The opening words are quoted
    # there, keep them byte-identical. Only when the implier really breached in this run
    # (i-20261210-071131).
    breached = [(lane, detail + (
        f" [raised alone: implying lane {lane['implied_by']} breached too but is paused until "
        f"{paused[lane['implied_by']]}]"
        if lane.get("implied_by") in paused else "")) for lane, detail in breached]
    to_raise, folded = fold_implied(lanes, breached)
    for lane, detail in breached:
        into = folded.get(lane["name"])
        print(f"STALE  {lane['name']}: {detail}"
              + (f"  [folded into lane {into}: one incident, raised there]" if into else ""))
    for lane, detail in to_raise:
        raise_incident(lane, detail)
    breaches = len(breached)

    if not live:
        print(f"NOT RAISING: this process is in {raising_unit()!r}, not {OWN_UNIT!r}, so nothing "
              f"above was logged to the journal and no incident was opened. Pass --live to raise "
              f"from here on purpose.")

    # Say the skipped lines out loud, once. This object was constructed above and then never
    # reported, so even with the call site above fixed a corrupt lane file would have been counted
    # into silence — the second half of the same swallow. No `total` here on purpose: it would be
    # a count across every lane's files and "ALL n records unusable" is not a claim this loop is in
    # a position to make. A lane with nothing left readable already breaches on its own, at err.
    skips.report()
    print(f"{breaches} breach(es), {expected} expected and not raised, across {len(lanes)} lane(s)")
    return 0            # breaches are reported as incidents, not as a unit failure


if __name__ == "__main__":
    sys.exit(main())
