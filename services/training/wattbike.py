#!/usr/bin/env python3
"""Kick off a Wattbike Hub pull the instant Polar tells us a RIDE landed, without ever letting
Wattbike's flakiness delay the coach read.

Shape (operator, 2026-09-25): start at the EARLIEST possible moment, run in PARALLEL with the rest
of the Polar work, and be joined BEFORE coach is invoked -- but on a short leash, because a hung
Hub must not hold up a session read that is otherwise ready to go.

Two timeouts, deliberately different:
  JOIN_S  how long the coach handoff will wait. This is the one the operator feels.
  HARD_S  the background work's own ceiling, well past JOIN_S. If the pull is merely slow it still
          finishes and lands on disk after coach has gone ahead without it; the next ride (or any
          rerun) picks the data up regardless, since the fetcher skips what it already has.

WHERE THE KEYS COME FROM (devq, 2026-12-15). On 2026-12-14 hub.wattbike.com became a new web app
(OAuth, v2.api.wattbike.com) and main.bundle.js now returns its HTML shell, so the Parse keys are no
longer published. The old api.wattbike.com/v2 still answers to the old keys and still receives
rides, so _keys() reads them from env or a key file (KEYFILE, ~/.config/claude-dev/wattbike-parse.json,
mode 600, taken once from the Wayback copy of the old bundle); the bundle is only the last resort.
If the old API refuses the pinned keys, the move to the new API is due. The history below is how it
worked until then.

THE PULL NEEDS NO CREDENTIAL (analyst, 2026-10-04). Until today this module shelled out to the
webscout box over ssh+sudo+xvfb to drive a headed Playwright browser holding a Hub login, and the
result was rsynced back. That path pulled the 2026-09-25 ride and then failed on every ride after
it: 09-28, 09-29, 09-30 and 10-02 were all still missing from private-data/wattbike this morning.
It was never necessary. hub.wattbike.com/main.bundle.js served `parse:{appId,jsKey,apiUrl}` to
anonymous visitors (until 2026-12-14, see above); a Parse query signed with those keys lists the user's RideSessions; and the
processed per-second files are served unauthenticated from v2/files/<userObjectId>_<id>.<ext>. The
one ride the browser route did land refetches BYTE-IDENTICAL over this route (.wbs sha256
63bcf96e..., 2857937 B), so nothing is given up by dropping the browser.

The only private input is the user's Parse objectId, which we read out of the sessions.json we
already hold (override with WATTBIKE_USER_ID). Bootstrapping an empty store still needs a logged-in
session to learn that id once -- the old ssh route is kept as a fallback for exactly that, and for
the day Wattbike closes the anonymous read.

Nothing here raises: every failure path returns a line for the prompt and lets the read proceed.
"""
import datetime, json, os, re, subprocess, sys, threading, time, urllib.error, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog  # noqa: E402  — no silent swallows; see services/lib/errlog.py

BOX      = os.environ.get("WATTBIKE_BOX", "agent@10.10.10.8")
SSH_KEY  = os.environ.get("WATTBIKE_SSH_KEY", str(Path.home() / ".ssh/claude-dev-ops"))
DEST     = Path(os.environ.get("WATTBIKE_DEST", str(Path.home() / "projects/private-data/wattbike")))
JOIN_S   = int(os.environ.get("WATTBIKE_JOIN_S", "120"))    # coach waits at most this long
HARD_S   = int(os.environ.get("WATTBIKE_HARD_S", "420"))    # the pull's own ceiling
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
       "-o", "ConnectTimeout=10", "-i", SSH_KEY]

REMOTE = ("sudo -u webscout env HOME=/opt/webscout "
          "PLAYWRIGHT_BROWSERS_PATH=/opt/webscout/.cache/ms-playwright "
          "WEBSCOUT_HEADED=1 PYTHONUNBUFFERED=1 "
          "xvfb-run -a /opt/webscout/venv/bin/python /opt/webscout/wattbike_fetch.py")

BUNDLE = os.environ.get("WATTBIKE_BUNDLE", "https://hub.wattbike.com/main.bundle.js")
KEYS_RE = re.compile(r'parse:\s*\{[^}]*?appId:\s*"([A-Za-z0-9]+)"[^}]*?jsKey:\s*"([^"]+)"'
                     r'[^}]*?apiUrl:\s*"([^"]+)"', re.S)
KEYFILE = Path(os.environ.get("WATTBIKE_KEYFILE",
                             str(Path.home() / ".config/claude-dev/wattbike-parse.json")))
UA = {"User-Agent": "Mozilla/5.0"}
HTTP_S = 60
LIMIT  = 200                                                # the Hub's own page cap, not ours

# The anonymous (phone-app-unpaired) recovery pass. See _anonymous_pass.
MATCH_S     = int(os.environ.get("WATTBIKE_MATCH_S", "60"))      # same ride iff within this
WINDOW_PAD_S = int(os.environ.get("WATTBIKE_WINDOW_PAD_S", "180"))  # half-width of a serial query
LOOKBACK_D  = int(os.environ.get("WATTBIKE_LOOKBACK_D", "45"))   # how far back to bother asking
MAX_WINDOWS = int(os.environ.get("WATTBIKE_MAX_WINDOWS", "12"))  # queries per run; a hit is loud


def _get(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=dict(UA, **(headers or {})))
    try:
        r = urllib.request.urlopen(req, timeout=HTTP_S)
        return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _user_id():
    """The one private input. Env wins; otherwise read it off the store we already have."""
    if os.environ.get("WATTBIKE_USER_ID"):
        return os.environ["WATTBIKE_USER_ID"]
    try:
        rows = json.loads((DEST / "sessions.json").read_text())
    except Exception:
        return None
    for s in rows or []:
        uid = ((s.get("user") or {}).get("objectId"))
        if uid:
            return uid
    return None


def _files_of(s):
    """Yield (ext, local_name, entry) for every file a RideSession names.

    sessionData is NOT uniform: the whole-ride classes (wbs, wbsr, tcx, fit) map the extension to
    one {name} dict, but `wbss` maps it to a LIST of per-segment dicts, one per contiguous stretch
    of the ride. An isinstance(ent, dict) guard silently drops the list form, which is how the
    estate ended up holding 0 .wbss files while the index named one for 3 of its 4 sessions
    (analyst, 2026-10-04). Segment files keep the span out of their remote name -- there can be
    more than one per session -- so the local name is the remote one minus the user-id prefix.
    """
    for ext, ent in (s.get("sessionData") or {}).items():
        for e in (ent if isinstance(ent, list) else [ent]):
            if not isinstance(e, dict) or not e.get("name"):
                continue
            if isinstance(ent, list):
                local = e["name"].split("_", 1)[-1]
            else:
                local = "%s.%s" % (s["objectId"], ext)
            yield ext, local, e


def _query(api, app, jsk, where):
    """One RideSession page. Returns (http_status, results_or_None)."""
    body = {"_method": "GET", "_ApplicationId": app, "_JavaScriptKey": jsk,
            "_ClientVersion": "js1.11.1", "include": "sessionSummary", "order": "startDate",
            "limit": LIMIT, "where": where}
    st, b = _get(api + "/classes/RideSession", data=json.dumps(body).encode(),
                 headers={"Content-Type": "text/plain"})
    try:
        return st, json.loads(b.decode("utf-8", "replace")).get("results")
    except ValueError:
        return st, None


def _parse_date(epoch):
    return {"__type": "Date",
            "iso": datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
                           .strftime("%Y-%m-%dT%H:%M:%S.000Z")}


def _hub_start(s):
    """Epoch seconds of a RideSession's startDate, or None if it has none we can read."""
    try:
        iso = ((s.get("startDate") or {}).get("iso") or "").replace("Z", "+00:00")
        return datetime.datetime.fromisoformat(iso).timestamp() if iso else None
    except Exception:
        return None


def _polar_indoor_starts(polar_in):
    """[(polar_id, epoch_start)] for every INDOOR_CYCLING exercise on disk, newest first."""
    out = []
    for p in sorted(Path(polar_in).glob("exercise_*.json")):
        try:
            s = (json.loads(p.read_text()) or {}).get("summary") or {}
            if s.get("detailed_sport_info") != "INDOOR_CYCLING":
                continue
            t = (datetime.datetime.fromisoformat(s["start_time"])
                 - datetime.timedelta(minutes=s.get("start_time_utc_offset") or 0)
                 ).replace(tzinfo=datetime.timezone.utc).timestamp()
            out.append((s.get("id") or p.stem.split("_", 1)[-1], t))
        except Exception as e:
            errlog.skip("wattbike: polar exercise %s" % p.name, e)
    return sorted(out, key=lambda r: -r[1])


def _serial_windows(starts, pad=None):
    """One NARROW window per unmatched ride: [(lo, hi)] aligned with `starts`.

    Deliberately not one min..max span over the unmatched set. The serial is a shared commercial
    gym bike (38 sessions in 17 days on 28002545, mostly other riders), the Hub answers with at
    most LIMIT rows ascending and offers no skip, and the rides we can never match do not leave the
    set -- so a span wide enough to cover them crosses the cap and pages the NEWEST ride out, which
    reads as "absent" rather than "unknown". A +/-pad window around one start cannot reach the cap,
    and if it ever does, _anonymous_pass treats that page as truncated instead of conclusive.
    """
    pad = WINDOW_PAD_S if pad is None else pad
    return [(t - pad, t + pad) for (_pid, t) in starts]


def _stored_rows(dest):
    """Rows already in the index, INCLUDING summary-only ones an earlier run recovered.

    The live user-pointer query cannot return those -- they have no user pointer, which is the
    whole reason they needed recovering -- so without reading them back the set of unmatched Polar
    rides never shrinks and every run re-asks the Hub about every ride it has already claimed.
    """
    p = Path(dest) / "sessions.json"
    try:
        return json.loads(p.read_text()) or []
    except FileNotFoundError:
        return []                                    # bootstrapping an empty store
    except Exception as e:
        errlog.err("wattbike: %s is unreadable, so rides already recovered will be asked about "
                   "again" % p, e)
        return []


def _anonymous_pass(api, app, jsk, rows, polar_in, stored=(), now=None):
    """Recover rides the monitor uploaded with the phone app UNPAIRED. Returns (new_rows, note).

    Those RideSessions carry `associated: false` and no `user` key at all, so pull()'s user-pointer
    query -- the only query this module made until 2026-10-07 -- structurally cannot return them;
    the estate was missing the 2026-09-22 and 2026-09-28 indoor rides for that reason alone
    (analyst, moprox-memory/wattbike-hub-anonymous-uploads-serial-route). They ARE reachable by the
    bike's serial, but the serial is not identity: it is a gym bike other people ride. So a
    candidate is accepted only when it is the UNIQUE Hub record within MATCH_S of an INDOOR_CYCLING
    start Polar gave us. Recovery is summary-only on purpose -- the per-second file an anonymous
    record names 404s on the files route -- so the stored row carries wattbike_recovered and no
    sessionData, and nothing downstream may read it as a full-fidelity ride.

    Every give-up path here is loud and none of them is allowed to lose the user pass's result.
    The lookback horizon is the quietest of them on purpose -- a note, no errlog -- for the reason
    given on `unclaimed` below.
    """
    now = time.time() if now is None else now
    # The serial whitelist is the ONLY handle on identity this route has, so where it comes from
    # sets the route's reach. Taken from `rows` alone it is the set of bikes some PAIRED ride has
    # been seen on, which makes an unpaired ride's recoverability hang on an unrelated LATER ride
    # happening to pair on the same bike: the 2026-09-22 ride was on 28002287, whose first paired
    # ride was 2026-10-05, so that hole was structurally unreachable here for 12.98 d and then
    # recovered on the first attempt (analyst, 2026-10-09). Rows recovered earlier carry their
    # serial, so fold `stored` in too. A ride that is both the first-ever use of a bike AND
    # unpaired still cannot be reached by this route at all -- that is the residual gap.
    serials = sorted({(s.get("wattbikeDevice") or {}).get("serialNumber")
                      for s in list(rows) + list(stored)} - {None, ""})
    if not serials:
        return [], ""
    have = [t for t in (_hub_start(s) for s in list(rows) + list(stored)) if t is not None]
    # Split in two so the window test's exclusions can be SEEN. A ride leaves `unmatched` by age
    # for good -- the question about it is abandoned, not answered -- and until this split that
    # departure was the only one of this function's five exclusion paths that recorded nothing
    # anywhere, at any level (analyst, moprox-memory/wattbike-lookback-horizon-silent-giveup:
    # Pd18kQke crossed the horizon at 2026-11-30T10:17:22Z and the 20:17 run simply stopped naming
    # it). A note and NOT errlog, deliberately: the exercise stays on disk and stays unmatched, so
    # an err would repeat on every run for the life of the archive, whereas the three paths that do
    # raise one each describe a condition a later run can clear. That is also the level the sibling
    # "asked, not claimed" uses. The negative arm (`0 <= now - t`, a start in the future) is
    # reported by the same clause and is just as silent, but it is NOT permanent, so the reason
    # above is not the reason it is quiet: the wall clock crosses the start, and the first run past
    # it moves that ride into `unmatched` and asks about it. Measured on this function with `_query`
    # stubbed and one INDOOR_CYCLING start 1 h ahead of `now`: at `now` it takes the departure note
    # with 0 queries, and at `now` + 2 h it takes "0 hub candidate(s) within 60s, not claimed" with
    # 1 query -- where an aged-out start takes the SAME departure note at both instants. A note is
    # still the right level, for the opposite reason: this arm is transient and self-clearing, so an
    # err would demand an action the next run already performs.
    #
    # The two arms therefore get two clauses (issue i-20261202-204139, option (b)). What the one
    # shared clause cost was not only its label: its FIRST number is the census of rides this
    # route has abandoned FOR GOOD, and it counted the transient arm in -- so one clock-skewed
    # start read as one more permanently-lost ride, under a reason ("outside the 45d lookback")
    # that was untrue of it, in a line the coach is handed. `now - t == 0` satisfies `in_window`,
    # so every excluded ride is strictly one side or the other and this split is exhaustive.
    unclaimed = [(pid, t) for (pid, t) in _polar_indoor_starts(polar_in)
                 if not any(abs(t - h) <= MATCH_S for h in have)]
    in_window = [0 <= now - t <= LOOKBACK_D * 86400 for (_pid, t) in unclaimed]
    unmatched = [r for (r, ok) in zip(unclaimed, in_window) if ok]
    notes = []
    outside = [pid for ((pid, t), ok) in zip(unclaimed, in_window) if not ok and now - t > 0]
    ahead = [pid for ((pid, t), ok) in zip(unclaimed, in_window) if not ok and now - t < 0]
    if outside:
        # Capped, newest first, with the elision said out loud. `unclaimed` is rebuilt from the
        # WHOLE of polar/incoming every run and nothing leaves `outside` but a late Hub row, so
        # this list only grows with the archive; and it is not journal-only -- _run() puts the note
        # in state["out"] and join_line() interpolates it into the paragraph polar_fetch hands
        # run_agent("coach", ...), so every pid here is also tokens in a prompt (analyst,
        # moprox-memory/wattbike-departure-note-is-a-coach-prompt-caveat). Every length here is at
        # the 8-character Polar exercise id that all 109 files in polar/incoming carry, and the
        # width is load-bearing, not a detail: the capped clause is ~6 ids wide, so the SAME
        # measurement at a 3-character id reads 87..89, and a figure quoted without its width
        # prices nothing (analyst, moprox-memory/wattbike-departure-cap-priced-at-wrong-id-width).
        # Uncapped it measured 58 chars at the 1 ride held today and 249 at 20 -- linear, exactly
        # 10 chars a ride plus 1 for the count's second digit -- against 117..119 for every list
        # length from 7 to 60 with this cap. Same cap as the sibling growable list in pull()'s note
        # (`",".join(missed[:6])`), and the count stays FIRST so the magnitude survives the cap.
        # The "+N more" is the part that sibling lacks: a reader of a capped list cannot otherwise
        # tell it was cut, and eliding silently is the one thing this clause is not allowed to do
        # -- polar/incoming is where the unnamed tail still is.
        named, extra = outside[:6], len(outside) - 6
        notes.append("%d unpaired outside the %dd lookback, unresolved (%s%s)"
                     % (len(outside), LOOKBACK_D, ", ".join(named),
                        ", +%d more" % extra if extra > 0 else ""))
    if ahead:
        # Same cap, same count-first shape and the same level as the clause above, for the reasons
        # given there -- and capped and not special-cased to one ride, because a clock that is
        # skewed is skewed for every start it stamps, not for one.
        named, extra = ahead[:6], len(ahead) - 6
        notes.append("%d unpaired whose start is in the future, unresolved (%s%s)"
                     % (len(ahead), ", ".join(named),
                        ", +%d more" % extra if extra > 0 else ""))
    if len(unmatched) > MAX_WINDOWS:
        # Newest first, so a ceiling hit drops the rides nobody is about to read -- but it is still
        # a gap in coverage and it is not allowed to be silent.
        errlog.err("wattbike: %d unpaired Polar indoor rides within %dd exceeds the %d-window "
                   "per-run ceiling, so the %d oldest were not asked about"
                   % (len(unmatched), LOOKBACK_D, MAX_WINDOWS, len(unmatched) - MAX_WINDOWS))
        notes.append("%d unpaired over window ceiling, not asked"
                     % (len(unmatched) - MAX_WINDOWS))
        unmatched = unmatched[:MAX_WINDOWS]
    found = []
    for (pid, t), (lo, hi) in zip(unmatched, _serial_windows(unmatched)):
        cands, truncated = [], False
        for ser in serials:
            st, got = _query(api, app, jsk,
                             {"wattbikeDevice.serialNumber": ser,
                              "startDate": {"$gte": _parse_date(lo), "$lte": _parse_date(hi)}})
            if st != 200 or got is None:
                errlog.err("wattbike: serial window for Polar %s on %s returned HTTP %s"
                           % (pid, ser, st))
                notes.append("%s: serial query HTTP %s" % (pid, st))
                truncated = True                 # the window is unresolved, not empty
                continue
            if len(got) >= LIMIT:
                errlog.err("wattbike: serial window %s..%s on %s came back at the %d-row cap, so "
                           "the page is a truncated prefix and Polar %s cannot be resolved from it"
                           % (_parse_date(lo)["iso"], _parse_date(hi)["iso"], ser, LIMIT, pid))
                notes.append("%s: window truncated at %d" % (pid, LIMIT))
                truncated = True
                continue
            cands += [c for c in got
                      if _hub_start(c) is not None and abs(_hub_start(c) - t) <= MATCH_S]
        if len(cands) == 1 and not truncated:
            c = dict(cands[0])
            c["wattbike_recovered"] = {"polar_id": pid, "route": "serial+window",
                                       "dt_s": round(_hub_start(cands[0]) - t, 2),
                                       "summary_only": True}
            found.append(c)
            notes.append("%s: recovered %s summary-only" % (pid, c.get("objectId")))
        elif not truncated:
            notes.append("%s: %d hub candidate(s) within %ds, not claimed"
                         % (pid, len(cands), MATCH_S))
    return found, "; ".join(notes)


def force_coverage(path):
    """(curves, revolutions) over one .wbs file, or None if it holds no revolutions we can read.

    polar.force is per-revolution and NOT present on every revolution, and how often it is missing
    is a property of the BIKE, not of the format: measured 1836/3810 = 48.19% on serial 28002287's
    2026-10-05 ride against 99.83..99.98% on the five from 28002545 (analyst, 2026-10-11). The loss
    is interleaved rather than a tail and the curve-less revolutions carry power, cadence and
    balance normally, so nothing about the file's size or its other series reveals it. Any
    per-stroke aggregate -- PES, curve shape, recomputed balance -- therefore has a denominator
    that must be reported with it, or it silently describes half a ride as the whole one.
    """
    path = Path(path)
    try:
        doc = json.loads(path.read_text())
    except Exception as e:
        errlog.skip("wattbike: force coverage unreadable %s" % path.name, e)
        return None
    curves = revs = 0
    for lap in ((doc or {}).get("laps") or []):
        for d in ((lap or {}).get("data") or []):
            if not isinstance(d, dict):
                continue
            revs += 1
            if ((d.get("polar") or {}).get("force") or "").strip():
                curves += 1
    return (curves, revs) if revs else None


def _tmp_beside(p):
    """A scratch path next to `p` that no other caller of pull() can be using.

    pull() is a whole-store sync and it IS called concurrently. In-process: polar_fetch calls
    start() once per ride and joins at most one of them, so a cold start over the 11 INDOOR_CYCLING
    exercises on disk fires 11 pulls inside 0.01 s (analyst, 2026-10-24,
    moprox-memory/polar-wattbike-fourth-exit-and-coldstart-fanout). Across processes: the pull's own
    ceiling HARD_S is 420 s while polar-fetch.timer fires every 5 min, so two runs overlap by
    construction -- which is why this is keyed on the pid as well as the thread, and why no
    in-process arrangement of the callers would make it unnecessary.

    Keyed, not random, so the litter one of these can leave is bounded by the number of writers
    rather than by the number of writes.
    """
    return p.with_name("%s.%d.%d.part" % (p.name, os.getpid(), threading.get_ident()))


def _sweep_tmps(dest):
    """Remove scratch files no running pull can own, loudly, and never a live one.

    Keying the scratch name per writer is what makes the concurrency above safe, but it also
    stops the next run's write from overwriting what a killed writer left: the single
    `<name>.part` was self-limiting at one file per destination and a per-writer name is not.
    That matters because the destination is private-data, `wattbike/raw/` is not gitignored, and
    private-data-sync runs `git add -A` over it hourly -- so an orphan is a ~2.8 MB blob
    committed to that repo's history for good, and this repo does not rewrite history.

    Orphans are not hypothetical: a pull runs in a DAEMON thread (start()), so when polar_fetch's
    main() returns the interpreter kills it wherever it had got to, and three of its four exits
    never join (moprox-memory/polar-wattbike-fourth-exit-and-coldstart-fanout).

    Older than HARD_S cannot belong to a live pull -- HARD_S is the pull's own ceiling. Anything
    younger is left strictly alone, INCLUDING the in-flight scratch file of a pull running right
    now: deleting that would reintroduce the very collision the keying removes.
    """
    now = time.time()
    for p in sorted(list((dest / "raw").glob("*.part")) + list(dest.glob("*.part"))):
        try:
            st = p.stat()
            if now - st.st_mtime <= HARD_S:
                continue
            p.unlink()
        except FileNotFoundError:
            continue                  # a concurrent sweep got there first; not a fault
        except Exception as e:
            errlog.err("wattbike: cannot remove the stale scratch file %s, which private-data-sync "
                       "will commit as data" % p, e)
            continue
        errlog.warn("wattbike: removed stale scratch file %s (%d B, %.0f min old) -- a pull was "
                    "killed between writing it and renaming it into place"
                    % (p.name, st.st_size, (now - st.st_mtime) / 60.0))


def _keys():
    """The Parse (appId, jsKey, apiUrl, source) for the old api.wattbike.com/v2.

    Order: env WATTBIKE_PARSE_APP / WATTBIKE_PARSE_JSKEY / WATTBIKE_API if all are set; else the
    key file KEYFILE; else the Hub bundle, as before 2026-12-14. The bundle leg is kept last so a
    store bootstrapped elsewhere still works if Wattbike ever serves it again.
    """
    env = [os.environ.get(k) for k in ("WATTBIKE_PARSE_APP", "WATTBIKE_PARSE_JSKEY", "WATTBIKE_API")]
    if all(env):
        return env[0], env[1], env[2], "env"
    if KEYFILE.exists():
        try:
            k = json.loads(KEYFILE.read_text())
            return k["appId"], k["jsKey"], k["apiUrl"], str(KEYFILE)
        except (ValueError, KeyError, TypeError) as e:
            raise RuntimeError("key file %s is unreadable: %s: %s" % (KEYFILE, type(e).__name__, e))
    st, raw = _get(BUNDLE)
    text = raw.decode("utf-8", "replace")
    m = KEYS_RE.search(text) if st == 200 else None
    if m:
        return m.group(1), m.group(2), m.group(3), "bundle"
    if st == 200 and text.lstrip()[:200].lower().startswith(("<!doctype html", "<html")):
        raise RuntimeError("%s returned the Hub's HTML shell (%d bytes), not a JS bundle, and "
                           "there is no key file at %s" % (BUNDLE, len(raw), KEYFILE))
    raise RuntimeError("bundle no longer exposes parse:{appId,jsKey,apiUrl} (HTTP %s) and there "
                       "is no key file at %s" % (st, KEYFILE))


def pull(dest=None):
    """Fetch every session for the stored user and every sessionData file we do not hold.

    Returns (n_sessions, n_new_files, note). Raises on a route that is no longer open, so the
    caller can fall back; returns normally -- possibly with 0 new files -- when it worked.

    A per-second file the files route refuses does NOT raise: the index is written anyway, naming
    that ride, and the refusal appears in the note and in the journal at err. sessions.json is an
    index of what the Hub holds, not a manifest of what raw/ holds.
    """
    dest = Path(dest or DEST)
    uid = _user_id()
    if not uid:
        raise RuntimeError("no user objectId: %s/sessions.json is absent or empty and "
                           "WATTBIKE_USER_ID is unset" % dest)
    app, jsk, api, src = _keys()
    st, rows = _query(api, app, jsk,
                      {"user": {"__type": "Pointer", "className": "_User", "objectId": uid}})
    if st in (401, 403) and src != "bundle":
        raise RuntimeError("the old Parse API (%s) refused the pinned keys from %s with HTTP %s: "
                           "Wattbike has closed it or rotated the keys. The next step is the new "
                           "API (v2.api.wattbike.com, OAuth login)" % (api, src, st))
    if st != 200 or not rows:
        raise RuntimeError("RideSession query returned HTTP %s with %s results"
                           % (st, 0 if not rows else len(rows)))

    # The user pointer cannot see an upload made with the app unpaired; ask by serial as well.
    polar_in = Path(os.environ.get("WATTBIKE_POLAR_IN")
                    or (dest.parent / "polar" / "incoming"))
    stored = _stored_rows(dest)
    try:
        recovered, anon_note = _anonymous_pass(api, app, jsk, rows, polar_in, stored=stored)
    except Exception as e:
        # The user pass already succeeded; losing it because the recovery pass broke would be a
        # regression. Loud, then carry on with what we have.
        errlog.err("wattbike: anonymous recovery pass failed, user-associated rides unaffected", e)
        recovered, anon_note = [], "anonymous pass failed: %s" % type(e).__name__
    # The index below is rewritten wholesale from the user query, which by construction cannot
    # return a row recovered earlier -- so carry those forward or the first write after a recovery
    # drops the ride again, and this time silently, because _anonymous_pass now counts it as held.
    live = {r.get("objectId") for r in rows}
    kept = [s for s in stored if "wattbike_recovered" in s and s.get("objectId") not in live]
    rows = list(rows) + kept + recovered

    (dest / "raw").mkdir(parents=True, exist_ok=True)
    _sweep_tmps(dest)
    new, missed, no_wbs = [], [], False
    for s in rows:
        for ext, local, ent in _files_of(s):
            p = dest / "raw" / local
            if p.exists():
                continue
            code, data = _get(api + "/files/" + ent["name"])
            if code != 200 or not data:
                # `local`, not objectId.ext: a .wbss segment is held as <objectId>_<span>.wbss,
                # so objectId.ext names a file that never exists and merges a ride's segments.
                missed.append("%s(%s)" % (local, code))
                no_wbs = no_wbs or ext == "wbs"
                continue
            tmp = _tmp_beside(p)
            try:
                tmp.write_bytes(data)
                tmp.replace(p)
            finally:
                if tmp.exists():
                    tmp.unlink()                 # a failed write leaves no litter behind
            new.append(p.name)
    # sessions.json is an INDEX of what the Hub holds, NOT a manifest of what raw/ holds. A row
    # is written exactly as the Hub returned it even when the files route refused one of its
    # files (`missed`), on purpose: dropping the row would lose the ride's summary, and the row
    # is what `kept` above and _user_id() read. Such a file is retried by every later pull,
    # because the loop above skips only files that exist. Readers must test for the file itself
    # (private-data agents/coach/lib/wattbike.py has_raw()) and never infer it from the row
    # (decided i-20261128-143721).
    #
    # Written last all the same, for the crash case only: a pull that dies mid-fetch leaves the
    # old index rather than one naming files it never got to. Via tmp+replace, like the files
    # above: write_text truncates in place, so a concurrent reader can read a PREFIX of it -- and
    # the reader that matters is _stored_rows() in another pull, which on an unreadable index
    # returns [] and so carries no `wattbike_recovered` row forward through the `kept` filter
    # above, dropping a summary-only ride from the index for good.
    idx = dest / "sessions.json"
    itmp = _tmp_beside(idx)
    try:
        itmp.write_text(json.dumps(rows, indent=1) + "\n")
        itmp.replace(idx)
    finally:
        if itmp.exists():
            itmp.unlink()
    note = "%d sessions, %d new files" % (len(rows), len(new))
    # Measured, not assumed: the coach is handed per-stroke instructions, so every .wbs this run
    # landed reports how many of its revolutions actually carry a curve. Scoped to the new files
    # because the note describes this pull, and re-parsing the whole archive costs 2.7 MB a ride.
    cover = []
    for name in sorted(n for n in new if n.endswith(".wbs")):
        got = force_coverage(dest / "raw" / name)
        if got:
            cover.append("%s %d/%d (%.2f%%)" % ((name[:-4],) + got + (100.0 * got[0] / got[1],)))
    if cover:
        note += ", force curves per revolution: %s" % "; ".join(cover)
    if recovered:
        note += ", %d summary-only recovered by serial" % len(recovered)
    if anon_note:
        note += " [anon: %s]" % anon_note
    if missed:
        note += ", %d unreadable: %s" % (len(missed), ",".join(missed[:6]))
        # The note is a PRIORITY=6 success line, so until now a file the Hub refused reached the
        # journal at no level at all. The index above has been written naming it all the same:
        # the row is kept on purpose (see the comment above that write), so sessions.json naming
        # a file raw/ lacks is an intended state, not a broken one. The err is still wanted,
        # because the refusal itself is unexpected: an unexpected condition reaches the journal
        # at err level (CLAUDE.md), and a quiet day's note is byte-identical with this route open
        # or shut, so the "quiet or stalled" oracle wattbike-pull.service documents cannot show a
        # closed files route (moprox-memory/wattbike-pull-files-route-closure-invisible).
        #
        # Loud, NOT fatal, which is the same call _anonymous_pass's caller makes above: the user
        # pass succeeded and landed every other file, and failing the unit would throw that away.
        # The summary-only rows the serial route recovers cannot reach here -- they carry no
        # sessionData, so _files_of yields nothing for them, and the store bears that out (13
        # rows, 47 files named, 47 held), so this does not fire on the known 404 those names take.
        errlog.err("wattbike: the files route refused %d per-second file(s) the index now names, "
                   "so sessions.json is ahead of raw/ for %s%s"
                   % (len(missed), ",".join(missed),
                      # Only the .wbs is the per-revolution file (it is all coach's has_raw()
                      # tests), so the sentence is true only when one of those was refused.
                      " -- the ride is in the index with no per-revolution data behind it"
                      if no_wbs else ""))
    return len(rows), len(new), note


def _run_ssh(state):
    """The pre-2026-10-04 route: drive the Hub in a browser on the webscout box, rsync back."""
    r = subprocess.run(SSH + [BOX, REMOTE], capture_output=True, text=True, timeout=HARD_S)
    state["out"] = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0:
        state["err"] = "fetch exited %s" % r.returncode
        return
    DEST.mkdir(parents=True, exist_ok=True)
    # -u so a file we already hold is never overwritten by an older copy; the remote is the
    # source of truth for NEW sessions only.
    rs = subprocess.run(
        ["rsync", "-a", "-u", "-e", " ".join(SSH),
         "%s:/var/lib/webscout/wattbike/" % BOX, str(DEST) + "/"],
        capture_output=True, text=True, timeout=180)
    if rs.returncode != 0:
        state["err"] = "rsync exited %s: %s" % (rs.returncode, (rs.stderr or "")[:120])


def _run(state):
    t0 = time.time()
    try:
        try:
            _, _, note = pull()
            state["out"] = "WATTBIKE: %s (direct, no credential)\n" % note
        except Exception as e:
            state["route"] = "ssh after direct failed: %s: %s" % (type(e).__name__, str(e)[:120])
            _run_ssh(state)
    except subprocess.TimeoutExpired:
        state["err"] = "timed out after %ds" % HARD_S
    except Exception as e:
        state["err"] = "%s: %s" % (type(e).__name__, str(e)[:120])
    finally:
        state["secs"] = round(time.time() - t0, 1)
        state["done"] = True


_STARTED  = None                # the one pull this process runs; see start()
_DEADLINE = None                # one wall-clock budget for waiting on it; see _leash()


def _leash(budget):
    """Seconds still available to wait for the pull, out of ONE budget for the whole process.

    The waits are NOT independent. join_line() is reached on polar_fetch's posting path and
    drain() at the end of every run, so without this a pull that never finishes is waited for
    twice -- the coach handoff's leash, then the drain's -- and JOIN_S, which the module docstring
    above calls "the one the operator feels", would quietly mean 2 x 120 s on a unit
    polar-fetch.timer fires every 300 s. Measured against a never-finishing pull at
    WATTBIKE_JOIN_S=3: 6.008 s with two relative leashes, 3.008 s with this one. With two posted
    rides in the run it was three.

    Pinned at the first WAIT and not at start(), because the constant is about what the operator
    waits for, not how long the pull may take -- that ceiling is HARD_S, enforced inside _run().
    A run that spends two minutes fetching HR before it posts should still get its full handoff
    leash. Later callers get what is left, which is normally all of it (the pull finished and
    nobody waits at all) and is zero exactly when the budget is already spent.
    """
    global _DEADLINE
    if _DEADLINE is None:
        _DEADLINE = time.monotonic() + budget
    return max(0.0, _DEADLINE - time.monotonic())


def start():
    """Fire the pull and return immediately. Call the moment a ride is recognised.

    SINGLE-FLIGHT, and not as an optimisation. pull() is a WHOLE-STORE sync: it lists every
    RideSession the stored user has and downloads every file private-data/wattbike does not
    already hold. It takes no argument naming a ride and there is nothing per-ride about it, so a
    second call in the same process repeats the first one's crawl and can only fetch what the first
    already fetched. polar_fetch calls this once per NEW ride, from inside its loop, so a cold
    start over the 11 INDOOR_CYCLING exercises already on disk fired 11 of them inside 0.01 s --
    11 Parse queries, 11 concurrent crawls of the Hub and 11 writers of one index (measured;
    moprox-memory/polar-wattbike-fourth-exit-and-coldstart-fanout).

    Handing every caller the first handle also leaves ONE thread to wait for instead of N, which
    is what makes draining it affordable at all: joining at each of the abandoning exits was
    priced at 11 x the leash -- 88 s at an 8 s harness leash, so up to 22 min at the shipped
    JOIN_S=120 -- for a unit on a 5-minute timer. See drain() and _leash().
    """
    global _STARTED
    if _STARTED is not None:
        return _STARTED
    state = {"done": False, "out": "", "err": None, "secs": None, "route": "direct"}
    t = threading.Thread(target=_run, args=(state,), daemon=True)
    t.start()
    _STARTED = (t, state)
    return _STARTED


def join_line(handle, timeout=None):
    """Wait up to `timeout` (default JOIN_S) and return ONE line for the coach prompt, or "".

    Returns "" when there was no ride to fetch, so the caller can concatenate unconditionally.
    """
    if not handle:
        return ""
    t, state = handle
    budget = JOIN_S if timeout is None else timeout
    t.join(_leash(budget))              # shared with drain(); see _leash()
    if not state["done"]:
        return ("\n\nWATTBIKE: pull still running after %ds and was not waited for further, so the "
                "per-revolution data may not be on disk yet for this session. Do not treat its "
                "absence as meaning the ride lacked power data.\n" % budget)
    if state["err"]:
        return ("\n\nWATTBIKE: pull failed (route=%s, %s). Read the session from the Polar HR alone "
                "and say nothing about pedal mechanics.\n" % (state.get("route"), state["err"]))
    summary = ""
    for ln in (state["out"] or "").splitlines():
        if ln.startswith("WATTBIKE:"):
            summary = ln.split("WATTBIKE:", 1)[1].strip()
    return ("\n\nWATTBIKE: full-fidelity ride data pulled in %ss (%s). Per-revolution power, "
            "cadence, balance, per-leg pedal effectiveness and a force curve per stroke "
            "are under private-data/wattbike/raw/<sessionId>.wbs, with the session index in "
            "private-data/wattbike/sessions.json. The curve is laps[0].data[i].polar.force, a "
            "comma-separated string of polar.cnt samples at a FIXED 100 Hz, so its length is "
            "6000/cadence (58..190 points, median 69 over the 16298 strokes held on "
            "2026-10-04), and curves at different cadences must be resampled to a common "
            "length before they are compared. polar.lcnt is how many of those leading samples "
            "are the left leg, and the crank angle is PER HALF, not uniform over the "
            "revolution: left sample k is 180*k/lcnt deg, right sample j (force[lcnt+j]) is "
            "180+180*j/(cnt-lcnt) deg. That reproduces the published anglePeakForce angles on "
            "32596/32596 peaks; a uniform 360*k/cnt grid is wrong by a median 2.6 deg (max 98) "
            "because lcnt is a time split with median share 0.4853, not cnt/2. Resample each "
            "half separately. Two of the derived fields are arithmetic, not measurement: "
            "pes.combinedCoefficient is the UNWEIGHTED mean of leftCoefficient and "
            "rightCoefficient (16298/16298 strokes, exact at 4 dp where that mean is "
            "representable), so cite two PES numbers and not three; and `balance` is "
            "100*sum(force[:lcnt])/sum(force) to a median 0.019 pts, so balance CAN be recomputed "
            "over any sub-interval of the ride. The per-leg coefficients canNOT: they are not the "
            "half-curve's mean/peak ratio (median residual 0.125 left, 0.141 right), so there is "
            "no per-interval PES. Use it if this session is the matching ride.\n"
            % (state["secs"], summary or "no summary line"))


def drain(timeout=None):
    """Wait for the one pull this process started, and say what became of it.

    Nothing else waits for it on three of the four ways out of polar_fetch's loop. The pull runs in
    a DAEMON thread, join_line() is reached only on the posting path, and the interpreter kills a
    daemon thread wherever it had got to when main() returns. Measured over the four exits a
    started pull can reach: only the posting one joins, and on the other three -- below the HR
    gate, a backfill, and post_session raising -- main() returned in 0.00 s with the thread still
    alive and the pull's product not on disk (moprox-memory/
    polar-wattbike-fourth-exit-and-coldstart-fanout).

    That is a loss and not a delay. Two of those exits add the exercise to polar_fetch's `seen`
    set, so no later run starts a pull for that ride either: its per-revolution data waits for the
    next ride to come along, which on the estate's own record was 4.03 d.

    Adds NOTHING to the run's worst case: start() is single-flight so there is one thread, and the
    wait comes out of the single budget _leash() hands out, which join_line() has already drawn on
    if the posting path was taken. A run therefore waits at most JOIN_S for the pull in total,
    however many of these calls it makes.

    Loud either way, because at this point nobody is going to look at the handle again: still
    running when the budget is gone is a warn, and FAILED is an err. Until now a failed pull
    reached only the coach prompt built by join_line() -- which is not the journal, and on three of
    the four exits is not built at all -- so the estate could not see a Hub outage at any level.
    """
    if _STARTED is None:
        return
    t, state = _STARTED
    budget = JOIN_S if timeout is None else timeout
    if not state["done"]:
        t.join(_leash(budget))
    if not state["done"]:
        errlog.warn("wattbike: the pull is still running after this run's %ds wattbike budget and "
                    "this process is about to kill its thread, so this run's ride files may not "
                    "have landed; the next ride refetches whatever is missing" % budget)
        return
    if state["err"]:
        errlog.err("wattbike: the pull failed, so this run's rides have no per-revolution data "
                   "(route=%s): %s" % (state.get("route"), state["err"]))
        return
    note = ""
    for ln in (state["out"] or "").splitlines():
        if ln.startswith("WATTBIKE:"):
            note = ln.split("WATTBIKE:", 1)[1].strip()
    print("wattbike: pull drained in %ss -- %s" % (state.get("secs"), note or "no note"))


if __name__ == "__main__":
    import sys
    try:
        n, new, note = pull()
        print("WATTBIKE: %s" % note)
    except Exception as e:
        # wattbike-pull.service runs this: a fatal exit must reach the journal at err (CLAUDE.md).
        errlog.die("wattbike: direct pull failed", e)
