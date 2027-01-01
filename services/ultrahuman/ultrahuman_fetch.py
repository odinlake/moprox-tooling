#!/usr/bin/env python3
"""Ultrahuman ring fetcher — nightly RHR + sleep (incl. stage split) into private-data.

The route here is the **partner OAuth API**, documented at
https://vision.ultrahuman.com/developer/docs?type=oauth. Register an app in the Vision UI
(Developer -> Create OAuth Application), which yields a confidential client:

  authorize  GET  https://auth.ultrahuman.com/authorise
                    ?response_type=code&client_id&redirect_uri&scope&state      (NO PKCE)
  token      POST https://partner.ultrahuman.com/api/partners/oauth/token       (client_secret)
  data       GET  https://partner.ultrahuman.com/api/partners/v1/user_data/metrics?date=YYYY-MM-DD
             GET  .../user_data/user_info
  scopes     profile ring_data cgm_data

TRAP, cost us a lot of time on 2026-08-02: api.ultrahuman.com ALSO publishes
`/.well-known/oauth-authorization-server`, advertising an entirely DIFFERENT OAuth server for an
MCP endpoint (`sleep:read`-style scopes, open dynamic client registration, PKCE). That path
registers clients and issues refreshable tokens happily, but `POST api.ultrahuman.com/mcp` then
rejects them with `invalid bearer token` even though the same server's /oauth/introspect calls them
active. Do NOT follow discovery here — it is not the API that serves data. This file is the one
that works.

Mirrors technogym_fetch.py / polar_fetch.py: creds in ~/.config/claude-dev, writes into
private-data, NO git commit (private-data-sync.timer sweeps it), NO Telegram post (pure ETL).

Storage, per the 2026-08-02 sizing (53 KiB/day compact, 8.6 KiB gzipped, ~19 MiB/yr raw):
  raw/YYYY/YYYY-MM-DD.json.gz   full API response, gzipped — ~90% of it is the intra-night
                                hr/hrv/temp/movement/sleep graphs. Kept deliberately: those series
                                are what made the earlier ring analysis possible, and dropping them
                                to save ~18 MiB/yr would be a false economy.
  daily.jsonl                   one flat scalar record per day — what the dashboard reads.

  --backfill        refetch days already on disk (default: skip them)
  --since YYYY-MM-DD  start of the window (default: today-10d; account opened 2026-03-21)
  --until YYYY-MM-DD  end of the window (default: today)
"""
import argparse, gzip, json, sys, time
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog
from tokenlock import token_lock, write_atomic

ENV    = Path.home() / ".config/claude-dev/ultrahuman.env"
TOKEN  = Path.home() / ".config/claude-dev/ultrahuman-partner-token.json"
OUT    = Path.home() / "projects/private-data/ultrahuman"
RAW    = OUT / "raw"
DAILY  = OUT / "daily.jsonl"

TOKEN_URL = "https://partner.ultrahuman.com/api/partners/oauth/token"
API       = "https://partner.ultrahuman.com/api/partners/v1/user_data"
POLITE_S  = 1.2          # gap between day requests — no documented rate limit, so don't find one
SKEW_S    = 300          # refresh this long before expiry rather than waiting for a 401
# A day is only FINAL once we fetched it well after the day ended. The cloud lags the ring: on
# 2026-08-09 a 10:34 fetch returned HR through 04:03 only, and the 19:20 run skipped the day because
# the file already existed — so every day from 2026-08-02 froze at ~4 h of coverage while the ring
# was worn and syncing normally. Refetching 08-08 afterwards returned 85 points over 23.9 h: the
# data was always there, we just never went back for it. 06:00 the next morning is the margin.
SETTLE_HOUR = 6


def env():
    d = {}
    for ln in ENV.read_text().splitlines():
        if "=" in ln and not ln.startswith("#"):
            k, v = ln.split("=", 1); d[k] = v.strip()
    return d


def access_token():
    """Return a valid bearer, refreshing (and re-saving) when it is close to expiry.

    The token file is the single source of truth for the refresh token: the server ROTATES it on
    every refresh, so a stale copy is worthless. Write it back before returning, and 0600 it —
    it is a bearer credential for health data.
    """
    def fresh(tok):
        return time.time() < tok["created_at"] + tok["expires_in"] - SKEW_S

    tok = json.loads(TOKEN.read_text())
    if fresh(tok):
        return tok["access_token"]
    # Rotation makes a concurrent refresh fatal (the second one replays a spent token), so the
    # refresh is one critical section with the staleness check repeated inside it -- see tokenlock.
    with token_lock(TOKEN):
        tok = json.loads(TOKEN.read_text())
        if fresh(tok):
            return tok["access_token"]
        e = env()
        r = requests.post(TOKEN_URL, timeout=30, data={
            "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
            "client_id": e["UH_CLIENT_ID"], "client_secret": e["UH_CLIENT_SECRET"]})
        r.raise_for_status()
        tok = r.json()
        write_atomic(TOKEN, json.dumps(tok))
    print("refreshed access token", file=sys.stderr)
    return tok["access_token"]


def fetch_day(bearer, d):
    r = requests.get(f"{API}/metrics", params={"date": d.isoformat()},
                     headers={"Authorization": f"Bearer {bearer}"}, timeout=60)
    if r.status_code == 401:
        # errlog.die, not `raise SystemExit(msg)`: SystemExit's argument is printed to stderr with
        # no level prefix and journald files that at info, so the ring lane would go stale with the
        # word "token" nowhere a priority query can reach.
        errlog.die("ultrahuman: 401 from metrics — token rejected; re-run the authorize flow")
    r.raise_for_status()
    return r.json()


def report_tz(payload):
    """The zone the vendor stamps its readings in, as the payload itself declares it.

    The night_rhr staleness test in scalars() compares a vendor epoch to a calendar date, and it
    used `date.fromtimestamp()` — naive HOST-local. The vendor stamps each reading at MIDNIGHT in
    its own reporting zone, so midnight-in-London on a BST day is 23:00 UTC the day before and the
    test's answer was a property of the fetch host rather than of the data. Measured 2026-10-19
    over the 209-day archive (2026-03-21..10-15), same payloads, same predicate, TZ varied:

        Europe/London 12 stale   Europe/Stockholm 12   Asia/Tokyo 12   UTC 183   New_York 188

    171 of 209 days flip fresh -> STALE between London and UTC, never the reverse, every one of
    them a BST day carrying a real non-null reading a UTC run would have nulled; the 8 GMT days in
    the archive flip under no zone at all. Nothing has been lost because ultrahuman-fetch.service
    runs on this box and this box is Europe/London — daily.jsonl agrees with the zone-aware verdict
    on 209/209 and with the shipped-under-UTC one on 38/209. The exposure is a host move, a
    container with TZ=UTC, or a replay off-box. The payload declares the zone on 209/209 days.

    When it does not declare one, fall back to host-local — which is exactly today's behaviour, and
    on this host today's answer is right — rather than to UTC, which is the wrong answer measured
    above. But say so at err: on any other host that fallback IS the defect this removes, and a
    guard that has quietly gone back to being host-dependent is indistinguishable from one working.
    """
    name = (payload.get("data") or {}).get("latest_time_zone")
    if not name:
        errlog.err("ultrahuman: payload declares no data.latest_time_zone — the night_rhr "
                   "staleness verdict falls back to host-local time and is a property of this host")
        return None
    try:
        return ZoneInfo(name)
    except Exception as exc:
        # Not a raise: this kills the whole day's record — HR/HRV/sleep series included — over one
        # scalar's freshness flag, and the day would then be skipped as already-on-disk-absent.
        errlog.err(f"ultrahuman: data.latest_time_zone {name!r} is not a known zone — the "
                   f"night_rhr staleness verdict falls back to host-local time", exc)
        return None


def scalars(d, payload):
    """Flatten one day's response to the numbers the dashboard actually plots.

    Everything else stays in the gzipped raw file. `sleep_stages` carries seconds AND percent per
    stage; we keep seconds (percent is derivable and rounds badly).
    """
    by = {m["type"]: m.get("object") for m in payload.get("data", {}).get("metric_data", [])}
    rec = {"date": d.isoformat()}

    def val(k):
        o = by.get(k)
        return o.get("value") if isinstance(o, dict) else None

    rec["sleep_rhr"]       = val("sleep_rhr")
    rec["avg_sleep_hrv"]   = val("avg_sleep_hrv")
    rec["recovery_index"]  = val("recovery_index")
    rec["movement_index"]  = val("movement_index")
    rec["vo2_max"]         = val("vo2_max")
    rec["active_minutes"]  = val("active_minutes")

    # `morning_alertness` is the vendor's display title and it asserts the wrong polarity. The
    # object is labelled `unit: "minutes"` on 177/177 archived days and the values run 2..107, so
    # it is sleep INERTIA — minutes from waking to being alert — and higher is worse. Ultrahuman
    # grades it itself in the same payload (Sleep.sleep_inertia_interpretation.title): its "good"
    # titles span 2..13, its "bad" ones 47..107, no overlap. Stored under that name with no unit
    # anywhere in the row, the only reading left to a later consumer is the inverted one. So the
    # unit goes in the key, as it already does elsewhere in this record (hr_gap_max_min, *_s).
    #
    # `status` travels with it because a null here has five distinguishable causes and they are
    # not the same fact: non_wear_interrupt (3) and charging_interrupt (2) say the ring was off,
    # low_activity (4) and missing_data_interrupt (7) say the night was not scorable, and `pending`
    # (3) says the cloud has not computed it yet and the day is worth refetching. The bare
    # passthrough collapsed all five, plus the 32 days with no status at all, into one None.
    ma = by.get("morning_alertness")
    ma = ma if isinstance(ma, dict) else {}
    rec["morning_inertia_min"]    = ma.get("value")
    rec["morning_inertia_status"] = ma.get("status")

    # night_rhr is ECHOED, not recomputed: when the ring stops delivering, the partner API keeps
    # serving the last real reading — same value, same ORIGINAL timestamp — for every later date.
    # Measured 2026-08-21: 08-18..08-21 all returned avg 52 stamped 2026-08-17T00:00, on days whose
    # hr/steps/hrv/Sleep were all empty. Taken at face value that reads as "RHR 52 every night" and,
    # worse, it is one of the five fields the freshness lane accepts as proof a row has data — so a
    # dead lane could never go stale. Keep the value only if its own timestamp falls in the day.
    nr = by.get("night_rhr") if isinstance(by.get("night_rhr"), dict) else {}
    rec["night_rhr_avg"] = nr.get("avg")
    # The series is a trailing window stamped at each day's midnight and, on a live day, it ENDS on
    # the requested date. So the test is simply: does it contain this date at all? — resolved in
    # the zone the payload declares, NOT the host's, see report_tz().
    stamps = [v.get("timestamp") for v in (nr.get("values") or []) if isinstance(v, dict)]
    if rec["night_rhr_avg"] is not None and stamps:
        tz = report_tz(payload)
        if not any(datetime.fromtimestamp(s, tz).date() == d for s in stamps if s):
            rec["night_rhr_avg"] = None
            rec["night_rhr_stale"] = True
    st = by.get("steps") or {}
    rec["steps"] = st.get("total") if isinstance(st, dict) else None
    hv = by.get("hrv") or {}
    rec["hrv_avg"] = hv.get("avg") if isinstance(hv, dict) else None

    # Coverage of the intra-day HR series. Recorded because the failure this lane actually had was
    # not a missing day — every day was present, with a sleep summary, and only the series behind it
    # was truncated. A freshness check can see this; a row-count cannot.
    #
    # hr_span_h is FIRST-TO-LAST and so is blind to everything between: on 2026-08-14 it reads 23.90
    # off 84 samples whose largest single hole is 894 min. It answers "was the day truncated?", which
    # was the 2026-08-09 fault, and nothing about whether the day was actually sampled. The two
    # fields below are the interior view, on the same timestamps:
    #   hr_cov_5m       fraction of the 5-min bins between first and last sample that hold a sample
    #   hr_gap_max_min  largest gap between consecutive samples
    # Span and coverage disagree hard in the current regime — over the 92 archive days with
    # span >= 23 h, median hr_cov_5m is 0.44 and median hr_gap_max_min is 480.
    hro = by.get("hr") or {}
    hrv_ = (hro.get("values") if isinstance(hro, dict) else None) or []
    tss = sorted(x["timestamp"] for x in hrv_ if isinstance(x, dict) and x.get("timestamp"))
    rec["hr_points"] = len(hrv_)
    rec["hr_span_h"] = round((tss[-1] - tss[0]) / 3600.0, 2) if len(tss) > 1 else 0.0
    if len(tss) > 1:
        bins = len({t // 300 for t in tss})
        total = (tss[-1] // 300) - (tss[0] // 300) + 1
        rec["hr_cov_5m"] = round(bins / total, 3)
        rec["hr_gap_max_min"] = round(max(b - a for a, b in zip(tss, tss[1:])) / 60.0, 1)
    else:
        rec["hr_cov_5m"] = 0.0
        rec["hr_gap_max_min"] = None

    # Skin temperature, counted and not averaged, because the only consumer is the freshness lane's
    # `require` and what it needs is "did the ring report at all". It is here because temp is the one
    # series this flat row did not expose, and on 2026-05-25 it is the ONLY evidence the ring
    # reported: 10 temp samples at 30.6 degC, hr/hrv/steps/Sleep all empty, so every one of that
    # lane's four certifiers is null except `steps`, which reads 0.0. Tighten `steps` alone and that
    # day becomes a measurement the lane cannot see. Unique in the 209-day archive, measured
    # 2026-10-15.
    #
    # Non-zero bins, not len(): an echoed all-zero grid is exactly how `steps` certified five empty
    # days (see has_measurement). temp has never arrived all-zero, so this is hygiene against the
    # class rather than a fix for an observed break. hr_points stays a plain count — the
    # ultrahuman-coverage lane calibrates a density floor on it and 0 is a real HR reading's
    # neighbour there, not a missing one.
    #
    # "Not averaged" stays true of this WHOLE-DAY series (it is forward-filled on 360 s-grid days,
    # so its mean is not a reading). The temperature VALUE this row publishes is the vendor's own
    # sleep-window summary, `sleep_skin_temp_*_c` below, and it is not a substitute for this count:
    # it comes from the Sleep object and is null on exactly the days this certifier exists for.
    tmo = by.get("temp") or {}
    rec["temp_points"] = sum(
        1 for v in ((tmo.get("values") if isinstance(tmo, dict) else None) or [])
        if isinstance((v.get("value") if isinstance(v, dict) else v), (int, float))
        and (v.get("value") if isinstance(v, dict) else v) != 0)

    s = by.get("Sleep") or {}
    if isinstance(s, dict):
        rec["bedtime_start"] = s.get("bedtime_start")
        rec["bedtime_end"]   = s.get("bedtime_end")
        for st_ in s.get("sleep_stages") or []:
            rec[f"{st_['type']}_s"] = st_.get("stage_time")
        # quick_metrics titles are display strings; map the ones we rely on
        qm = {q.get("title"): q.get("value") for q in (s.get("quick_metrics") or [])
              if isinstance(q, dict)}
        rec["time_in_bed_s"] = qm.get("TIME IN BED")
        rec["total_sleep_s"] = qm.get("TOTAL SLEEP")
        rec["efficiency"]    = qm.get("EFFICIENCY")
        rec["sleep_avg_hr"]  = qm.get("AVG HEART RATE")
        rec["sleep_avg_hrv"] = qm.get("AVG HRV")

    # The vendor's nightly skin-temperature summary, Sleep.temp_graph.gist_object {avg,min,max},
    # published as-is (degC) and NOT recomputed: the mean of temp_graph.data differs from the gist
    # by up to 0.9 C on some nights. All three keys on every row, None on a night without a gist
    # (empty Sleep, or temp_graph null as on 2026-07-06).
    #
    # What is and is not known (2026-11-29, 211 nights), so nobody over-reads it: this is FINGER
    # SKIN temperature over the sleep window, not core temperature. Its archive maximum is
    # 2026-11-27 (avg 36.45; runner-up 35.44, other nights mean 34.73, sd 0.45), the morning of an
    # ear reading over 38 C. But it was FLAT through the 2026-08-28 flu (33.95..35.05). That is
    # one episode and one night: a normal value is NOT evidence of no illness, and nothing may
    # alarm, gate or advise on these fields yet. They are here so the evidence can accumulate.
    # `date` is the WAKING date. Sleep.spo2 is deliberately not published
    # (moprox-memory/ultrahuman-spo2-collapse-2026-07-20).
    #
    # VINTAGE, for any consumer of this row (issue i-20261129-191221): every Sleep-derived key of
    # row D (sleep_rhr, avg_sleep_hrv, recovery_index, total_sleep_s, the stage and bedtime keys,
    # morning_inertia_*, sleep_skin_temp_*) is final only after the morning fetch of D+1. Before
    # that it is null (the norm since 2026-11-15: the vendor serves the day's HR without a Sleep
    # object, on 10 of 11 worn days) or provisional (recovery_index was later revised on 74 of the
    # 75 nights that had a same-day value, by up to 30). Null there with hr_points > 0 means "the
    # night is not in yet", not "ring not worn". Read row D-1, or state the vintage.
    # EXCEPTION to that deadline (issue i-20261130-081444, measured over 567 archived revisions):
    # a row that is ALL-EMPTY at the D+1 fetch (hr_points 0 AND last_sample_ts None) is not final
    # and not "the ring gave nothing": the vendor has not served the day yet. 16 of 16 such rows
    # later filled, 12 with a scored night arriving D+2..D+6 (is_final() keeps them open). So
    # hr_points 0 alone is no emptiness test: 2026-11-13 has hr_points 0 with temp_points 241 and
    # a clock. All-empty is WHY row D-1 can be nightless at that fetch; it is not the fallback's
    # gate (issue i-20261130-151309). The gate is the missing night: a consumer whose row D-1 has
    # no sleep_rhr / recovery_index, all-empty or not, falls back to the newest row with
    # date < D-1 and a non-null sleep_rhr / recovery_index. Gated on all-empty the fallback is
    # entered on only 13 of the 18 mornings of 2026-10-25..11-29 where row D-1 has no night; on
    # the other 5 the row has a clock. The walk-back is bounded because it runs backwards:
    # unbounded, "the newest row with a sleep value" IS row D, the row the deadline above has just
    # declared provisional. On 2026-10-31 that is what it picks, and row D read recovery_index 77
    # with 5.40 h of sleep at the 11:04Z fetch against a final 91 and 7.88 h, while the newest
    # already-final night was 2026-10-28 (recovery_index 77, three rows back). Bounded, the
    # pick is the newest already-final night on 15 of the 18 mornings of 2026-10-25..11-29 where
    # row D-1 has no night (issue i-20261130-114324). The other 3 are the mornings of
    # 2026-10-25..27, where the pick is 2026-10-23 and is_final() holds that row OPEN:
    # `morning_alertness.status` was "pending" — the vendor saying it is still computing the day —
    # and it is one of the 4 archived days that never resolved. That is a SECOND exception to the
    # D+1 deadline, independent of the all-empty one above, and only is_final() has it. A consumer
    # that needs a settled night must ask alertness_status() too; on those mornings the newest
    # night is_final() certifies is 2026-10-22 (recovery_index 75), one row further back. It has
    # cost nothing yet — 0 of the 18 picks' recovery_index / sleep_rhr / total_sleep_s differ from
    # daily.jsonl, 2026-10-23's 70 included — but 64 of the 68 days that have held `pending` moved
    # off it (is_final()'s own census), so that is hindsight and not readable at the cut.
    # NOT "the newest row with a clock" (issue i-20261130-090859):
    # last_sample_ts, hr_points and temp_points are whole-day activity keys and do not imply a
    # scored night. Over the 36 morning cuts of 2026-10-25..11-29 the clock-keyed walk-back landed
    # on a nightless row on 8 of the 13 all-empty mornings (2026-11-07, 2026-11-18; the scored
    # night was one row further back); keyed on a sleep key it misses 0. Because the gate above
    # is the missing night, the same sleep-keyed walk-back also covers the 5 mornings where row
    # D-1 has a clock but no night (2026-10-30, 11-07, 11-13, 11-14, 11-18), so a consumer needs
    # no second gate.
    tg = s.get("temp_graph") if isinstance(s, dict) else None
    gist = tg.get("gist_object") if isinstance(tg, dict) else None
    for k in ("avg", "min", "max"):
        v = gist.get(k) if isinstance(gist, dict) else None
        rec[f"sleep_skin_temp_{k}_c"] = (
            v if isinstance(v, (int, float)) and not isinstance(v, bool) and v != 0 else None)

    # The newest instant in this row that the RING set. Every other clock here is the fetch loop's
    # own calendar date, which is why the freshness lane — `field: "date"`, resolved by check.py's
    # parse_ts to 00:00 UTC of the day DESCRIBED — reports a calendar offset and never
    # elapsed-since-the-ring-reported. Over the 226 archived days carrying a reading the last one
    # lands a median 22.97 h after that anchor (p05 3.98, p95 23.98). Epoch seconds, as bedtime_*
    # already are; None on a day the ring said nothing.
    #
    # Zero is not a reading. `steps` is a 5-min grid the vendor fills with zeros across the whole
    # day whether or not the ring was on — 51011 of its 57224 archived bins are 0 — and on
    # 2026-06-21, 07-03 and 07-04 a 284-288-bin all-zero grid is the ONLY thing in the payload, so
    # a max over raw timestamps would stamp those dark days at 22:59/23:59 and certify them. hr,
    # temp and hrv carry no 0 and no null on any archived day, so one numeric-and-nonzero rule over
    # the four series IS the steps-only filter and needs no per-series exception.
    #
    # `bedtime_end` is the fifth candidate because the series are not the only thing the ring
    # stamps, and dropping it does not merely lose precision: on 2026-07-06 the payload carries a
    # complete scored night (TOTAL SLEEP 23100 s, sleep_rhr 45, bedtime 20:51->04:01Z) and NO
    # non-zero hr/temp/hrv/steps bin at all, so a series-only rule yields None on a day this row's
    # own consumer — the ultrahuman lane, whose `require` names `total_sleep_s` — counts as data.
    # It is also the newest ring instant on 11 further days (2026-03-30..06-29, by 1.57-4.41 h).
    # With it folded in, `last_sample_ts is None` holds on exactly the 18 days has_measurement()
    # refuses, over all 244 payloads archived to 2026-11-19. `bedtime_start` is not a candidate: it
    # is never later than bedtime_end and never present without it on any of those days.
    # `night_rhr` is excluded on purpose: it is the trailing series above, stamped at each day's
    # midnight, and it keeps serving a dead ring's last reading.
    #
    # NOT YET READ BY ANYTHING. Pointing the ultrahuman freshness lane's `field` at this is the
    # other half (i-20261118-144201) and is deliberately a separate change: the field only exists
    # on rows the fetcher has rewritten since, so re-pointing the lane in the same commit would make
    # it breach "no usable 'last_sample_ts' value" until the next run.
    last = None
    for key in ("hr", "temp", "hrv", "steps"):
        o = by.get(key)
        for x in ((o.get("values") if isinstance(o, dict) else None) or []):
            if not isinstance(x, dict):
                continue
            t, v = x.get("timestamp"), x.get("value")
            if t and isinstance(v, (int, float)) and v != 0:
                last = t if last is None else max(last, t)
    be = rec.get("bedtime_end")
    if isinstance(be, (int, float)) and not isinstance(be, bool) and be:
        last = be if last is None else max(last, be)
    rec["last_sample_ts"] = last
    return rec


def has_measurement(payload):
    """Does this payload contain anything the ring actually measured?

    Deliberately not "is the response non-empty": a dead day still returns all 16 metric_data
    entries, and night_rhr still carries an echoed value (see scalars()). Only the series-bearing
    metrics count.

    Nor is a PRESENT series enough. On a day the ring never reported, the steps grid still arrives
    fully binned with every value 0.0, and a truthiness test on `values` accepted that as proof the
    ring measured — sealing five empty days (2026-06-21, 06-22, 07-03, 07-04, 07-05) as final
    against the very ten-day re-fetch window is_final() keeps open for this case. A series counts
    only if some bin carries a non-zero sample. Measured 2026-10-15 over all 209 archived payloads:
    `steps` is the only metric that ever arrives all-zero (15 days), so this costs hr/hrv/temp no
    verdict, and the 10 all-zero-steps days that did sample still certify on hr or temp.

    The SCALAR arm below is held to the same rule, and was not. A metric object may carry a whole-day
    `value` instead of a grid, and `value is not None` accepted a scalar 0 as proof the ring
    reported — the defect above, one field over, in the arm that runs FIRST and returns before any
    bin is looked at. This costs no archived verdict: over all 287 payloads to 2027-01-01 none of
    these four metrics has ever carried a scalar at all (`value` is None on 287/287 for each). But
    the shape is this API's, not a hypothetical: 9 of the 16 metrics carry a scalar and three of them
    arrive as 0 — active_minutes on 124 days, weekly_active_minutes on 32, inactive_time on 23. And
    active_minutes is the precedent that settles how to read one: it was dropped from the freshness
    lane's `require` in 8b296af for certifying days that hold no measurement, with a value of exactly
    0 (moprox-memory/ultrahuman-active-minutes-certifies-empty-days). A scalar 0 from this vendor is
    what a dead day looks like, so the day one of these four gains a day total is the day the five
    sealed days come back. Same hygiene as temp_points in scalars(), and the same rule: a non-numeric
    scalar is not a reading either, because "present" was never the test.
    """
    by = {m.get("type"): m.get("object") for m in
          (payload.get("data") or {}).get("metric_data") or []}
    for k in ("hr", "steps", "hrv", "temp"):
        o = by.get(k)
        if not isinstance(o, dict):
            continue
        scalar = o.get("value")
        if isinstance(scalar, (int, float)) and scalar != 0:
            return True
        for v in o.get("values") or []:
            x = v.get("value") if isinstance(v, dict) else v
            if isinstance(x, (int, float)) and x != 0:
                return True
    s = by.get("Sleep")
    return bool(isinstance(s, dict) and s)


def alertness_status(payload):
    """`morning_alertness.status`, or None when the metric or the field is absent.

    The only `status` field these payloads carry anywhere: of 226 archived days, 189 have one
    (calculated 137, missing_data_interrupt 24, low_activity 19, pending 4, non_wear_interrupt 3,
    charging_interrupt 2) and 37 have none. Absent and `pending` are NOT the same answer, which is
    why this returns the field rather than a verdict — see is_final().
    """
    by = {m.get("type"): m.get("object") for m in
          (payload.get("data") or {}).get("metric_data") or []}
    ma = by.get("morning_alertness")
    return ma.get("status") if isinstance(ma, dict) else None


def is_final(f, d):
    """Was this day fetched late enough that it cannot still be filling in — AND did it arrive?

    `f.exists()` is NOT the test — that is what froze eight days of partial data. A file written at
    10:34 on the day itself holds whatever the cloud had by then, which is typically only the
    overnight stretch.

    An EMPTY day is never final either, and that is not a nicety. 2026-08-18..21 were fetched the
    following morning, after the settle hour, while the ring was not syncing to the phone at all —
    so by mtime alone they were sealed as complete, holding nothing. The moment the ring syncs,
    Ultrahuman backfills those dates and this fetcher would have skipped every one of them: the
    nights would exist upstream and be permanently absent here, recoverable only by someone
    remembering to pass --backfill. A day with no measurement in it stays open for the ten-day
    window main() scans; the cost is a handful of extra API calls, against silently losing nights.

    Nor is a day final while the cloud says it is still computing it. `morning_alertness.status ==
    "pending"` is the vendor saying exactly that, and has_measurement() cannot see it: the hr/Sleep
    series a pending day already carries satisfy it, so the day was sealed at its FIRST post-settle
    fetch and the ten-day window above never reached it again. Measured over all 436 git versions
    of ultrahuman/raw at private-data 8f53ec94: 68 days have held `pending`, 64 moved off it (37 ->
    calculated, 14 -> low_activity, 13 -> missing_data_interrupt) and NONE ever moved back, so the
    status is a one-way transient and re-asking is the only way to collect the resolution. The 4
    that did not resolve are the ones this sealed; 2026-10-23 is the one that priced it -- written
    at 2026-10-24T10:03:38Z and never again, across the 16 later runs of this unit that all still
    had it inside their own ten-day window and all reported it done.

    ONLY `pending`, and not "anything unresolved": 37 archived days carry no status at all and 20
    of those carry a measurement. Re-opening those would re-fetch them for the whole window every
    run, forever, for a field the vendor is never going to send. Replayed over the archive's span
    at the timer's two firings a day, this clause costs 210 extra day-fetches across 182 runs --
    1.15 per run, 0 on 34 of them, 7 at the worst -- and it has never cost a byte: across those
    436 versions no day's payload ever lost its measurement or any non-zero sample on a re-fetch.
    """
    if not f.exists():
        return False
    settled = datetime.combine(d + timedelta(days=1), dtime(SETTLE_HOUR, 0)).timestamp()
    if f.stat().st_mtime < settled:
        return False
    try:
        payload = json.loads(gzip.decompress(f.read_bytes()))
        if not has_measurement(payload):
            return False
        return alertness_status(payload) != "pending"
    except Exception as exc:
        errlog.warn(f"ultrahuman: cannot read stored payload {f.name} ({exc}) — will re-fetch")
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since"); ap.add_argument("--until")
    ap.add_argument("--backfill", action="store_true")
    a = ap.parse_args()

    until = date.fromisoformat(a.until) if a.until else date.today()
    since = date.fromisoformat(a.since) if a.since else until - timedelta(days=10)

    RAW.mkdir(parents=True, exist_ok=True)
    bearer = access_token()

    # Three different numbers, and the summary line used to report only the first one as if it
    # were the third. is_final() deliberately keeps a day with no measurement in it OPEN for the
    # whole ten-day window, so while the ring is not syncing the same empty days are re-fetched on
    # every run -- and each one was counted as a day "fetched new". At 2026-10-27T10:33:25 this
    # unit printed "fetched 4 new day(s); daily.jsonl has 221 rows". ONE of those four days was
    # new to disk (2026-10-27; the table went 220 -> 221 rows) and NONE of the four carried a
    # measurement: 2026-10-24..10-27 are the ring's current silence, re-fetched because is_final()
    # keeps them open. Three hours later the ultrahuman lane was at err about exactly that --
    # "newest record carrying data is 110.0 h old (limit 36 h), at 2026-10-23". The lane is the
    # alarm and stays the alarm; this line just has to stop contradicting it.
    got = first_time = blank = 0
    # has_measurement() reads a shape; a FRESH payload that does not have it is a vendor change,
    # not a day without a ring reading, and the two must not be added together. It is also not a
    # reason to lose the rebuild below -- daily.jsonl is what the dashboard reads -- so this is the
    # module's own per-record idiom: aggregate, keep going, speak once, and escalate to err if
    # EVERY fetched day was unclassifiable (errlog.Skips). is_final() guards the same call for the
    # same reason on stored files.
    skips = errlog.Skips("ultrahuman: classifying fetched payload")
    days = [since + timedelta(days=i) for i in range((until - since).days + 1)]
    for d in days:
        f = RAW / f"{d.year}" / f"{d.isoformat()}.json.gz"
        if is_final(f, d) and not a.backfill:
            continue
        try:
            payload = fetch_day(bearer, d)
        except requests.HTTPError as ex:
            print(f"{d}: HTTP {ex.response.status_code}", file=sys.stderr); continue
        fresh = not f.exists()      # BEFORE the write, or every day reads as one we already had
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(gzip.compress(json.dumps(payload, separators=(",", ":")).encode()))
        got += 1
        first_time += int(fresh)
        try:
            blank += int(not has_measurement(payload))
        except Exception as exc:
            skips.add(exc)
        time.sleep(POLITE_S)

    # Rebuild daily.jsonl from whatever raw days exist — idempotent, so a re-run after a backfill
    # repairs the flat table rather than appending duplicates.
    rows = []
    # The write below is unconditional, so a stored day that stops decompressing is DELETED from
    # the published table on this run and stays deleted -- and this except used to say so with a
    # bare stderr print, which journald files at PRIORITY=6, below every priority query the estate
    # owns. is_final() already catches the identical gzip/json failure at <4> sixty lines up; this
    # is the same condition and gets the module's prescribed per-record idiom.
    #
    # Its OWN counter, not the `skips` above, for two reasons: that one's context says "classifying
    # fetched payload", which this is not, and it is reported against `got` -- the ten-day fetch
    # window, 11 days at most -- while this loop walks every archived day (250 at 2026-11-25). Fold
    # them together and the 12th unreadable archive makes report() take its ALL-records branch and
    # print "ALL 12 of 11 records unusable - treat the input as broken" about a tree where 238 days
    # read perfectly. A false err is not an improvement on a true silence.
    stored = errlog.Skips("ultrahuman: reading a stored payload for the daily rebuild")
    archived = sorted(RAW.rglob("*.json.gz"))
    for f in archived:
        try:
            rows.append(scalars(date.fromisoformat(f.stem.replace(".json", "")),
                                json.loads(gzip.decompress(f.read_bytes()))))
        except Exception as ex:
            stored.add(ex)
    DAILY.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
    skips.report(total=got)
    stored.report(total=len(archived))
    # Named only when it happened: has_measurement() reads all 221 archived payloads without
    # raising (measured 2026-10-27), and a clause that says "0 unreadable" every hour trains the
    # eye to skip the line. When it DOES happen the count may not hide inside `blank`, or the line
    # is back to denying what it cannot see.
    unread = f", {skips.n} unreadable" if skips.n else ""
    # Same discipline, and the reason the row count needs it: "daily.jsonl has 249 rows" is a
    # sentence about a 250-day archive that reads as success, because nothing in it is a number the
    # reader can check. The dropped days are the difference.
    lost = f" ({stored.n} archived day(s) dropped, unreadable)" if stored.n else ""
    print(f"fetched {got} day(s), {first_time} first-time, "
          f"{blank} still carrying no measurement{unread}; daily.jsonl has {len(rows)} rows{lost}")


if __name__ == "__main__":
    main()
