#!/usr/bin/env python3
"""Technogym / mywellness cardio fetcher — the per-second belt side of the treadmill sessions.

The mywellness self-service *export* ships only session summaries (its `performedData.st` sample
slot is empty). But the app's own backend holds the full per-second trace, and it is reachable with
an ordinary web login — no app registration. Endpoints (mapped by the open-source lcanis/gymexport):

  POST core…/v2/enduser/authentication/login  (hdr x-mwapps-appid)  -> {token, userContext.id}
  GET  services…/Training/User/{uid}/GetPerformedWorkoutSessionByIdCr?IdCr&token&AppId&_c  -> analyticsId(s)
  GET  services…/Training/CardioLog/{analyticsId}/Details?facilityId&token&AppId&_c         -> per-second series

MIGRATION 2026-08-05 — the /cloud web app was DECOMMISSIONED overnight (worked 02:44 on the 4th,
gone by 02:40 on the 5th): every https://www.mywellness.com/cloud/* now 302s to technogym.com, sets
no cookies, and the old scrape died with "no EU.currentUser on Training page" — which reads like a
credentials fault and is not one. Replaced by the JSON API that the new front end (pronext) uses:

  * Login moved to core.mywellness.com/v2/{channel}/authentication/login, channel "enduser" for our
    app id (their bundle: ApiApplicationChannel={ProfessionalAppId:"pro", EndUserAppId:"enduser"}).
  * It needs the app id as a HEADER, `x-mwapps-appid`. Without it the endpoint returns a bare 401
    with an EMPTY body and no hint — that is the signature of a missing header, not a bad password.
  * The DATA endpoints below are unchanged and still accept this token as a query param, so only
    auth + listing needed rewriting.
  * Session LISTING has no replacement on the end-user side (pronext is the trainer app and never
    calls these), so we enumerate idCr forward instead — see list_sessions.

Mirrors polar_fetch.py: creds in ~/.config/claude-dev, into private-data, NO git
commit here (private-data-sync.timer sweeps it), NO Telegram post (pure ETL — coach owns posting).

We keep ONLY what carries information the Polar feed can't: belt **speed** and **incline**, stored as
change-points (both are piecewise-constant setpoints — an easy run is ~9 points, not 2800 samples).
Deliberately DROPPED (see the 2026-07-31 analysis): per-second HR (redundant — Polar has true 1 Hz);
running power (≈ a fixed function of speed — r=0.87 between sessions, 185±2 W across 39 easy sessions
at a fixed pace — so it carries no signal speed doesn't); cadence (mostly speed-tracking, unused).
All of it is re-fetchable from the API if ever wanted. Result: ~1 KB/session vs ~160 KB raw.

  --backfill        ignore the seen-set and re-walk from --first-idcr
  --since YYYY-MM-DD drop fetched sessions older than this (default: cold=2025-01-01, warm=today-45d)
  --first-idcr N    where a cold/backfill walk starts (default 1000, the account's first session)
"""
import argparse, json, os, sys, time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog

ENV      = Path.home() / ".config/claude-dev/mywellness.env"
CARDIO   = Path.home() / "projects/private-data/technogym/cardio"   # compact per-session record
SEEN     = Path.home() / ".local/share/moprox/technogym-seen.json"
APP_ID   = "ec1d38d7-d359-48d0-a60c-d8c0b8fb9df9"                    # mywellness END-USER app id
CORE     = "https://core.mywellness.com"                             # auth (apiUrlCore in their config)
SVC      = "https://services.mywellness.com"                         # training data (unchanged)
UA       = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"
POLITE_S = 0.7   # gap between sessions — be a good citizen against the account
# Forward-walk bounds for listing (see list_sessions). MISS_STREAK must exceed any plausible gap in
# the idCr sequence; observed gaps are 0 (it is a dense per-user counter), so 5 is generous.
MISS_STREAK = 5
MAX_PROBE   = 400
FIRST_IDCR  = 1000

import requests


class Indeterminate(RuntimeError):
    """The API did not answer well enough to say whether an idCr exists. NOT an absence."""


def env():
    d = {}
    for ln in ENV.read_text().splitlines():
        if "=" in ln and not ln.startswith("#"):
            k, v = ln.split("=", 1); d[k] = v.strip()
    return d


def login(s, e):
    """JSON login against core.mywellness.com. The app id MUST go in the x-mwapps-appid header —
    omit it and you get a bare 401 with an empty body, which looks exactly like a wrong password."""
    # The call ITSELF can fail, and that is not one of the answers below: a name-resolution
    # episode, a reset or a TLS fault leaves `r` unbound and the exception escapes main() with no
    # `<N>` prefix, so journald files the sentence naming the cause at info and the only err-level
    # record is systemd's generic "Failed to start". That is the exact shape the errlog.die note
    # below exists to prevent, one layer out. Measured on claude-dev 2026-10-27: the DNS episode
    # that killed polar-fetch.service twice overlapped this unit's 02:41 run.
    try:
        r = s.post(f"{CORE}/v2/enduser/authentication/login", timeout=30,
                   headers={"Content-Type": "application/json", "Accept": "application/json",
                            "x-mwapps-appid": APP_ID},
                   json={"username": e["MYWELLNESS_USER"], "password": e["MYWELLNESS_PASS"],
                         "keepMeLoggedIn": True})
    except Exception as exc:
        errlog.die("technogym: login failed — the request to core.mywellness.com did not "
                   "complete, so nothing was established about the credential; this is a "
                   "transport fault, not a password or an app-id one.", exc)
    # errlog.die, not sys.exit(msg): this is the whole cardio lane dying of a credential, and a
    # bare sys.exit writes its reason to stderr unprefixed, which journald files at info. The unit
    # would go red with nothing at err level but systemd's own "Failed to start" — the shape
    # moprox-memory/credential-death-has-no-shared-vocabulary is about.
    if r.status_code == 401:
        errlog.die("technogym: login failed — 401 from core.mywellness.com. Empty-bodied 401 "
                   "usually means the x-mwapps-appid header was rejected, not that the password "
                   "is wrong; check both (creds in mywellness.env, app id in APP_ID).")
    try:
        b = r.json()
    except ValueError:
        errlog.die(f"technogym: login failed — non-JSON reply ({r.status_code}) from "
                   f"core.mywellness.com")
    if b.get("errors"):
        errlog.die(f"technogym: login failed — {b['errors']}")
    uid = str((b.get("userContext") or {}).get("id", ""))
    tok = str(b.get("token", ""))
    if not uid or not tok:
        errlog.die("technogym: login failed — reply had no userContext.id / token")
    cult = str((b.get("userContext") or {}).get("defaultCulture") or "en-GB")
    return uid, tok, cult


def list_sessions(s, uid, tok, cult, start_idcr):
    """[(idCr, detail), ...] by walking the idCr counter FORWARD from start_idcr.

    The old listing endpoint lived on the decommissioned /cloud app and the new front end has no
    equivalent we can reach (pronext is the trainer app; it never calls the training endpoints). But
    idCr is a dense per-user session counter, and asking for one that doesn't exist is cheap and
    unambiguous: the API answers 200 with an empty `data`. So probe forward until MISS_STREAK
    consecutive CONFIRMED blanks — only fetch_detail's clean 200-with-no-session counts, and
    anything it could not classify raises Indeterminate straight through this loop rather than
    spending a miss. Ending the walk is a claim that the account has no more sessions, and a walk
    that cannot see must not make it. We hand back the detail we just fetched so the caller doesn't
    re-request it.
    """
    out, misses, idcr, probed = [], 0, int(start_idcr), 0
    while misses < MISS_STREAK and probed < MAX_PROBE:
        detail = fetch_detail(s, uid, tok, cult, idcr)
        if detail:
            out.append((str(idcr), detail)); misses = 0
        else:
            misses += 1
        idcr += 1; probed += 1
        time.sleep(POLITE_S)
    if probed >= MAX_PROBE:
        print(f"  ! walk hit MAX_PROBE={MAX_PROBE} at idCr={idcr}; rerun to continue", flush=True)
    return out


def fetch_detail(s, uid, tok, cult, idcr):
    """Session detail, or {} if that idCr DEFINITIVELY doesn't exist. A non-existent id is NOT an
    HTTP error — the API answers 200 with `data` absent/empty — which is what makes the forward walk
    cheap.

    Anything else is not an absence and must never be returned as one. A mid-walk 401 (the token
    expired — and per login() a bare 401 here has an EMPTY body, so it does not even parse), a 5xx,
    an HTML error page, an `errors` envelope: collapsing those to {} spends MISS_STREAK of them and
    ends the walk, and the run then prints "walked idCr from N: 0 session(s) found" and exits 0 —
    the exact sentence a genuinely idle account produces. That line is read as evidence the athlete
    did not train (see moprox-memory/freshness-training-lanes-mtime-only.md). So refuse to guess.
    """
    # A request that never completed is the strongest possible Indeterminate: there is no answer
    # to classify. Collapsing it to {} would spend a miss, and MISS_STREAK of them end the walk and
    # print the "0 session(s) found" line this docstring is about. `except Exception` and not a
    # requests class, for the reason probe_exists() gives: the try body is the one call, so there is
    # nothing else in scope for it to mask.
    try:
        r = s.get(f"{SVC}/Training/User/{uid}/GetPerformedWorkoutSessionByIdCr", timeout=30,
                  params={"IdCr": idcr, "token": tok, "AppId": APP_ID, "_c": cult},
                  headers={"Accept": "application/json"})
    except Exception as exc:
        raise Indeterminate(f"idCr {idcr}: the request did not complete: "
                            f"{type(exc).__name__}: {exc}") from exc
    if r.status_code != 200:
        raise Indeterminate(f"idCr {idcr}: HTTP {r.status_code}: {r.text[:200]!r}")
    try:
        b = r.json()
    except ValueError as exc:
        raise Indeterminate(f"idCr {idcr}: unparseable 200 reply: {r.text[:200]!r}") from exc
    if b.get("errors"):
        raise Indeterminate(f"idCr {idcr}: API errors: {b['errors']}")
    d = b.get("data") or {}
    return d if d.get("startedOn") else {}


def fetch_cardio(s, tok, cult, analytics_id, facility_id):
    """The per-second series for one activity, or {} if it DEFINITIVELY carries none.

    Same rule as fetch_detail: a failure must not be returned as an absence. An `errors` envelope
    used to come back as None and a 5xx or an HTML error page died on `.json()`; either way the
    caller's `if cd:` dropped it and the session was stored with `activities: []` — a record
    indistinguishable from one that genuinely had no cardio (there are three such, and they are
    real: moprox-memory/technogym-hollow-records-not-treadmill-population), written with nothing
    at err level, and permanent, because the next scheduled walk starts at max(seen)+1.
    """
    # Same rule as fetch_detail, and here the cost of getting it wrong is the hollow record this
    # docstring names: the caller's generic handler logs a transport fault with a bare print, which
    # journald files at info, so the session is skipped with nothing at err level to say so.
    try:
        r = s.get(f"{SVC}/Training/CardioLog/{analytics_id}/Details", timeout=30,
                  params={"facilityId": facility_id, "token": tok, "AppId": APP_ID, "_c": cult},
                  headers={"Accept": "application/json"})
    except Exception as exc:
        raise Indeterminate(f"cardio {analytics_id}: the request did not complete: "
                            f"{type(exc).__name__}: {exc}") from exc
    if r.status_code != 200:
        raise Indeterminate(f"cardio {analytics_id}: HTTP {r.status_code}: {r.text[:200]!r}")
    try:
        b = r.json()
    except ValueError as exc:
        raise Indeterminate(f"cardio {analytics_id}: unparseable 200 reply: "
                            f"{r.text[:200]!r}") from exc
    if b.get("errors"):
        raise Indeterminate(f"cardio {analytics_id}: API errors: {b['errors']}")
    return b.get("data") or {}


def _changepoints(samples, idx, ndp=1, tol=0.05):
    """A piecewise-constant channel (belt speed / incline) as [t_sec, value] only where it changes."""
    out, last = [], None
    for smp in samples:
        vs = smp.get("vs", [])
        if idx is None or idx >= len(vs):
            continue
        v = round(float(vs[idx]), ndp)
        if last is None or abs(v - last) > tol:
            out.append([int(smp.get("t", 0)), v]); last = v
    return out


def _last(samples, idx, ndp=1):
    for smp in reversed(samples):
        vs = smp.get("vs", [])
        if idx is not None and idx < len(vs):
            return round(float(vs[idx]), ndp)
    return None


def compact_record(detail, cardios):
    """Lean, faithful session record: identity + one entry per cardio activity with speed/incline
    change-points and the summary totals. Shared by the puller and the one-off migration."""
    acts = []
    for c in cardios or []:
        an = c.get("analitics", {})
        chans = {(ch.get("pr") or {}).get("name"): ch.get("i") for ch in an.get("descriptor", [])}
        smp = an.get("samples", [])
        acts.append({
            "machine": c.get("name"),
            "equipment": c.get("equipmentType"),
            "durationS": max((int(x.get("t", 0)) for x in smp), default=0),
            "distanceM": _last(smp, chans.get("HDistance")),
            "calories": _last(smp, chans.get("Calories"), ndp=0),
            "speed_kph": _changepoints(smp, chans.get("Speed")),
            "grade_pct": _changepoints(smp, chans.get("Grade")),
        })
    eq = acts[0]["equipment"] if acts else None
    return {
        "idCr": detail.get("idCr"),
        "startedOn": detail.get("startedOn"),
        "facilityId": detail.get("startedInFacilityId"),
        "sport": "run" if eq == "Treadmill" else (eq or "").lower(),
        "activities": acts,
    }


def stored_at(dest, now=None):
    """The instant this session FIRST entered the archive, UTC with an explicit offset (as
    `startedOn` carries one), or None when that instant is not known.

    `startedOn` is the machine's session clock; nothing in a record said when it ARRIVED, and the
    journal does not either: run.py's PRE_RUN runs this fetcher with its output discarded, so 16
    of the 17 records that landed 2026-10-14..12-04 have no dated line anywhere. polar_fetch's
    store_raw has stamped `stored_at` since 2026-08-27; this is the same field.

    It is an ARRIVAL clock, so a rewrite (--backfill re-walks every id) carries the existing value
    over rather than restamping. For the same reason a record that predates this field stays
    without one when rewritten: stamping it "now" would date an old arrival to the backfill.
    """
    if dest.exists():
        try:
            return json.loads(dest.read_text()).get("stored_at")
        except Exception as exc:
            # The old copy is unreadable and is about to be replaced by a good one; its arrival
            # instant is lost with it. Say so, and leave the field absent rather than guess.
            errlog.err(f"technogym: {dest.name} exists but is unreadable — rewriting it without "
                       f"a stored_at, since its first arrival can no longer be established", exc)
            return None
    return (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")


def probe_exists(s, uid, tok, cult, idcr):
    """True / False / None — exists, definitively gone, or we could not tell.

    fetch_detail() makes the same distinction but reports "could not tell" by raising, which is what
    a walk wants and not what a sweep over every stored file wants: one unreadable probe must not
    abandon the other 113. Here the three outcomes stay distinct and are counted, and only a clean
    200 whose payload carries no session counts as gone.
    """
    try:
        r = s.get(f"{SVC}/Training/User/{uid}/GetPerformedWorkoutSessionByIdCr", timeout=30,
                  params={"IdCr": idcr, "token": tok, "AppId": APP_ID, "_c": cult},
                  headers={"Accept": "application/json"})
    except Exception as exc:
        errlog.err(f"technogym: probing idCr {idcr} failed", exc)
        return None
    if r.status_code != 200:
        errlog.err(f"technogym: probing idCr {idcr} returned HTTP {r.status_code}",
                   RuntimeError(r.text[:200]))
        return None
    try:
        d = r.json().get("data") or {}
    except ValueError as exc:
        errlog.err(f"technogym: idCr {idcr} returned unparseable JSON", exc)
        return None
    return bool(d.get("startedOn"))


def prune(apply_it):
    """Drop local sessions the account no longer has. The fetcher only ever walks idCr FORWARD, so a
    session deleted upstream — a stranger's workout picked up on a shared machine, an aborted start —
    stays in the archive for good and keeps being joined to real runs.

    Deletes ONLY on a definite negative. Anything we could not establish is left alone and logged.
    """
    import glob as _glob
    e = env()
    with requests.Session() as s:
        uid, tok, cult = login(s, e)
        gone, kept, unknown = [], 0, 0
        for f in sorted(_glob.glob(str(CARDIO / "*.json"))):
            idcr = os.path.basename(f).split(".")[0]
            if not idcr.isdigit():
                continue
            state = probe_exists(s, uid, tok, cult, int(idcr))
            if state is True:
                kept += 1
            elif state is False:
                gone.append(f)
            else:
                unknown += 1
            time.sleep(POLITE_S)
    for f in gone:
        print(f"  {'DELETING' if apply_it else 'would delete'} {os.path.basename(f)}")
        if apply_it:
            os.unlink(f)
    print(f"prune: {kept} present, {len(gone)} gone upstream, {unknown} indeterminate"
          + ("" if apply_it else "  (dry run — pass --apply to delete)"))
    if unknown:
        errlog.warn(f"technogym: {unknown} session(s) could not be verified and were left in place")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--prune", action="store_true",
                    help="re-probe stored sessions and drop ones deleted upstream")
    ap.add_argument("--apply", action="store_true", help="with --prune: actually delete")
    ap.add_argument("--since")
    ap.add_argument("--first-idcr", type=int, default=FIRST_IDCR)
    args = ap.parse_args()
    if args.prune:
        prune(args.apply); return

    CARDIO.mkdir(parents=True, exist_ok=True)
    SEEN.parent.mkdir(parents=True, exist_ok=True)
    seen = set(json.loads(SEEN.read_text())) if SEEN.exists() else set()
    cold = not seen

    if args.since:
        frm = datetime.strptime(args.since, "%Y-%m-%d").date()
    else:
        frm = date(2025, 1, 1) if (cold or args.backfill) else (date.today() - timedelta(days=45))

    e = env()
    s = requests.Session(); s.headers["User-Agent"] = UA
    uid, tok, cult = login(s, e)

    # Resume from just past the highest id we already hold; cold/backfill re-walks from the start.
    # Ids in `seen` are strings from the old listing scrape, so compare numerically, not lexically
    # ("999" > "1096" as text, which would have parked the walk forever).
    prior = [int(x) for x in seen if str(x).isdigit()]
    start = args.first_idcr if (cold or args.backfill or not prior) else max(prior) + 1
    try:
        pairs = list_sessions(s, uid, tok, cult, start)
    except Indeterminate as exc:
        # Do NOT fall through to the "0 session(s) found" line: it would report an unreadable API
        # as an empty account. Nightly timer + PRE_RUN retry, so abandoning this run costs nothing.
        errlog.err(f"technogym: session walk from idCr {start} abandoned — the API stopped "
                   f"answering, so absence cannot be distinguished from failure", exc)
        sys.exit(1)
    todo = [p for p in pairs if args.backfill or p[0] not in seen]
    print(f"[technogym] walked idCr from {start}: {len(pairs)} session(s) found; {len(todo)} to fetch"
          f"{' (backfill)' if args.backfill else ''}", flush=True)

    ok = 0
    for idcr, detail in todo:
        try:
            ymd = (detail.get("startedOn") or "")[:10]
            if ymd and ymd < frm.isoformat():
                continue                      # --since is now a post-filter; the walk is id-ordered
            cardios = []
            for a in detail.get("physicalActivities", []) or []:
                aid = a.get("analyticsId") or a.get("analiticsId")
                fid = ((a.get("performedPhysicalActivity") or {}).get("facilityId")
                       or detail.get("startedInFacilityId"))
                if aid:
                    cd = fetch_cardio(s, tok, cult, aid, fid)
                    if cd:
                        cardios.append(cd)
            rec = compact_record(detail, cardios)
            dest = CARDIO / f"{idcr}.json"
            at = stored_at(dest)
            if at:
                rec["stored_at"] = at
            dest.write_text(json.dumps(rec, separators=(",", ":")))
            seen.add(idcr); ok += 1
            sp = sum(len(a["speed_kph"]) for a in rec["activities"])
            print(f"  [{ok}/{len(todo)}] {ymd} idCr={idcr}: {len(rec['activities'])} activity, {sp} speed pts", flush=True)
        except Indeterminate as exc:
            # The API answered badly for THIS session. Storing it anyway files the failure as
            # `activities: []`, which reads as "no cardio was performed" and cannot be corrected
            # later: the next walk resumes past it. Leave it unstored and OUT of `seen`, so the
            # newest id is retried on the next run and --backfill reaches any other.
            errlog.err(f"technogym: idCr {idcr} NOT stored — cardio detail unreadable, so an "
                       f"empty session cannot be distinguished from a failed fetch", exc)
        except Exception as exc:
            # Keep going — one bad session must not abort the run — but say so at err level. This
            # branch has the same permanent cost as the Indeterminate one above (the record is not
            # written, idCr stays out of `seen`, and the walk resumes at max(seen)+1, so only the
            # NEWEST failed id is retried and anything below it needs --backfill), and until now it
            # was the only one that reported it with a bare print: journald files an un-prefixed
            # stdout line at PRIORITY=6, so the session vanished with nothing at err to say so —
            # the shape fetch_cardio's docstring names. The reason is the actionable half, so the
            # exception goes in the record. polar_fetch's per-exercise handler is the sibling that
            # already does this.
            errlog.err(f"technogym: idCr {idcr} NOT stored — the session could not be processed, "
                       f"so only the newest failed id is retried next run (--backfill reaches "
                       f"any other)", exc)
        time.sleep(POLITE_S)

    SEEN.write_text(json.dumps(sorted(seen)))
    print(f"[technogym] done: {ok} new/updated, {len(seen)} total seen", flush=True)


if __name__ == "__main__":
    main()
