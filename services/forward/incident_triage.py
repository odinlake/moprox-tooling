#!/usr/bin/env python3
"""incident_triage.py — hand every never-triaged incident to the `triage` agent; post only what needs him.

Operator, 2026-10-28, on the daily #watchdog digest: "The messages are all but useless. They say
things like '8 error-shaped lines' with no concrete example. I don't think this is the level at
which I want to be involved at all. Error and warning messages should go to a dev agent for
triaging and categorization. ... Actionable things can be dealt with without my oversight. If an
agent determines that something is genuinely new, important, and needs my input it can be posted
right away on telegram."

Each run (incident-triage.timer, hourly):
  1. reads the incident queue (14 d, acked included) and picks the keys not yet in the ledger,
     plus any whose incident has RECURRED since the verdict (at most one re-look per RECHECK_H);
  2. hands up to BATCH of them to one `claude -p` triage run (Max subscription, logview MCP only),
     which finds a real example line, assigns a cause-category, and acks noise / files issues on
     the dev or planner queue (services/queue); what may need the operator goes to the planner
     as urgent, never to him directly;
  3. records each verdict in the ledger.

The weekly roundup in incident_digest.py is built from this ledger: categories, counts, examples.

    incident_triage.py            one pass (what the timer runs)
    incident_triage.py --dry      list what would be triaged; run nothing, send nothing
"""
import json, os, re, sys, time, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import errlog  # noqa: E402

URL = os.environ.get("INCIDENT_URL",
                     "http://logview.lan:8016/api/incidents?window=14d&limit=200&include_acked=1")
LEDGER = Path(os.environ.get("TRIAGE_LEDGER", Path.home() / ".local/state/incident-triage.json"))
BATCH = int(os.environ.get("TRIAGE_BATCH", "8"))
MAX_TG = 2                      # per run: a runaway verdict must not become a flood
DISPOSITIONS = {"noise", "known", "actionable", "operator"}
# Where a category sits in the weekly roundup (incident_digest.TIERS). The agent judges it: whether
# the cause is understood, whether it matters, how long it has stood.
TIERS = {"new", "unexplained", "fixing", "standing", "explained"}
# How long after a verdict the same key may be looked at again. The gate used to be membership
# alone -- `k not in led["keys"]`, with nothing ever removing a key -- so a unit was triaged once
# for the lifetime of the ledger, and logview's deliberate re-surfacing of an acked incident that
# came back (`recurred_after_ack`, +2 score, `acked` back to false) was discarded by the one
# consumer meant to act on it. It has already cost one: logscan-claude-dev-dashboard-update.service
# was acked `noise` at 2026-10-28T19:55:55Z and recurred 67.8 min later, never to be re-examined.
# The cooldown is what keeps the fix bounded. This timer is hourly and the stale lanes raise
# hourly, so re-opening on recurrence alone would hand the same key to a fresh `claude -p` run ~24
# times a day; nothing downstream can use that, since a verdict either acks or files an issue and
# the fixer behind the issue works in hours.
RECHECK_H = float(os.environ.get("TRIAGE_RECHECK_H", "24"))


def key(i):
    """Same identity as incident_digest.key(): a lane is one thing whichever box saw it."""
    unit = i.get("unit", "?")
    return unit if unit.startswith("lane-") else f"{i.get('host', '?')}/{unit}"


def recheck(prev, i, now):
    """Should this row reach the agent? `prev` is its ledger entry, or None if never triaged.

    `last_seen` is MICROSECONDS (as in incident_digest, which divides it by 1e6); `prev["at"]` is
    seconds. Comparing them raw makes the "newer than the verdict" test vacuously true, which would
    re-open keys whose last occurrence PREDATES the verdict the agent gave with that occurrence in
    front of it -- 2 of the 6 recurred keys in the live queue on 2026-10-29.

    The COOLDOWN compares `now` with `at`, and both are a run-START instant of this same hourly
    timer (main() takes `now = int(time.time())`; apply() stores it as `at`). The start moves
    inside the minute `OnCalendar=*-*-* *:45:00` names -- measured on claude-dev 2026-11-10..12-05,
    608 starts, all at :45, start second 0..33 -- so `now - at >= 24 h` is decided by the
    difference of two start jitters, and since the period divides the gate exactly, a miss by
    seconds waits a whole further hour. Of the 584 same-hour start pairs 24 h apart, the later run
    starts earlier in its minute in 256 (43.8%). It has cost one: lane-technogym-cardio's verdict
    was stamped by the 2026-12-03T12:45:10Z run, the 12-04T12:45:00Z run was 86390 s later, 10 s
    short, and printed `nothing new`; the 13:45:16Z run took it and acked at 13:45:36Z, 1.00 h
    late. So compare the minute SLOTS the timer spec names, not the raw seconds: two runs of the
    same slot then measure as exactly RECHECK_H apart whichever of them jittered further. The
    cooldown's floor drops from 86400 s to 86400 - (second of the minute `at` landed in), i.e. at
    worst 86341 s = 23.98 h, so the ~24-a-day flood the paragraph above bounds stays bounded."""
    if not prev:
        return True
    if not i.get("recurred_after_ack"):
        return False                                # known and quiet, or never acked: nothing new
    at = int(prev.get("at") or 0)
    slot, now_slot = at // 60 * 60, int(now) // 60 * 60
    return int(i.get("last_seen") or 0) / 1e6 > at and now_slot - slot >= RECHECK_H * 3600


def fetch():
    with urllib.request.urlopen(URL, timeout=30) as r:
        return json.loads(r.read().decode()).get("incidents") or []


def load():
    try:
        return json.loads(LEDGER.read_text())
    except (FileNotFoundError, ValueError):
        return {"keys": {}, "categories": {}}


def save(led):
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER.with_suffix(".tmp")
    tmp.write_text(json.dumps(led, indent=1, ensure_ascii=False))
    tmp.replace(LEDGER)


RELOOK = (
    "SOME OF THESE YOU HAVE JUDGED BEFORE. A row carrying `your_previous_verdict` is one you\n"
    "already gave a verdict for; logview re-surfaced it because the incident came back after your\n"
    "ack, so your instructions' \"never been triaged before\" does not hold for that row. Decide\n"
    "whether the verdict still holds: return the same category and disposition if it does, a\n"
    "different one if it does not, and reuse its `issue` instead of filing a second one.\n\n")


def _msg(i):
    """The incident's `last_message` as text.

    logview's /api/incidents returns this field in journald's BYTE-ARRAY form for some rows: a
    JSON list of 0..255 ints rather than a string. Measured on the live 14 d queue (2026-11-04,
    41 rows), two arrive as 300-int lists and both decode cleanly as UTF-8, while a same-host
    sibling of the identical 300-byte shape arrives as a str -- the form is not determined by the
    content, so a reader cannot tell in advance which rows carry it.

    `str()` on such a list yields "[99, 108, 97, ...]", i.e. the message re-rendered as decimal
    numbers, which then loses two thirds of itself to the caller's truncation. The same expression
    stood at the other reader of this field (incident_digest._msg).
    """
    v = i.get("last_message")
    if isinstance(v, list):
        try:
            return bytes(v).decode("utf-8", "replace")
        except (TypeError, ValueError) as exc:
            # A list this cannot read as bytes is a shape nobody has seen: say so at err level and
            # fall back to the old rendering rather than dropping the only description there is.
            errlog.err("incident %s: last_message is a list of non-bytes" % key(i), exc)
            return str(v)
    return str(v or "")


def prompt(batch, cats, keys):
    """The agent's whole input. `keys` is the ledger's verdicts, so a re-look can read its own.

    A row reaches the agent a second time only through recheck(), i.e. because logview says the
    incident came back AFTER the verdict -- and the verdict is the one thing that makes that look
    different from the first one. Until this carried it, the agent re-derived a category from
    scratch for a key it had already categorised, with its instructions still asserting it is
    "handed the incidents that have never been triaged before". The ledger entry is taken rather
    than the queue's own `ack_verdict`: the queue string is one of four words, while the ledger
    holds the category and the issue id this agent itself wrote, which is what a re-look needs and
    what the weekly roundup aggregates.

    `at` comes from `verdict_at`, NOT from `at`: `at` is the cooldown clock recheck() reads, and
    apply() bumps it to `now` on every re-look the agent answers nothing for, so it drifts away
    from the verdict without bound while the verdict itself is untouched. An entry written before
    `verdict_at` existed carries no time at all rather than that one -- a missing field is a thing
    the agent can see, a wrong instant is not. It is formatted in UTC, because the host zone must
    not change what moment the agent is told."""
    rows = []
    for i in batch:
        k = key(i)
        r = {"key": k, "host": i.get("host"), "unit": i.get("unit"), "kind": i.get("kind"),
             "count_14d": i.get("count"), "first_seen": i.get("first_seen_iso"),
             "last_seen": i.get("last_seen_iso"), "acked": i.get("acked"),
             "recurred_after_ack": i.get("recurred_after_ack"),
             "summary": _msg(i)[:600]}
        prev = keys.get(k)
        if prev:
            r["your_previous_verdict"] = v = {
                "category": str(prev.get("category") or ""),
                "disposition": str(prev.get("disposition") or ""),
                "issue": str(prev.get("issue") or "")}
            if prev.get("verdict_at"):
                v["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                        time.gmtime(int(float(prev["verdict_at"]))))
        rows.append(r)
    known = [{"category": c, "desc": v.get("desc", ""), "disposition": v.get("disposition", "")}
             for c, v in sorted(cats.items())]
    relook = RELOOK if any("your_previous_verdict" in r for r in rows) else ""
    return ("Triage these incidents, following your CLAUDE.md. Today is %s.\n\n%s"
            "EXISTING CATEGORIES (reuse when the cause matches):\n%s\n\nINCIDENTS:\n%s\n"
            % (time.strftime("%Y-%m-%d %H:%M"), relook,
               json.dumps(known, ensure_ascii=False, indent=1),
               json.dumps(rows, ensure_ascii=False, indent=1)))


def parse(text):
    """The agent's final message should be bare JSON; tolerate a fence or prose around it."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError("no JSON object in triage output: %r" % (text or "")[:300])
    return json.loads(m.group(0)).get("items") or []


def apply(led, batch, items, now):
    """Fold verdicts into the ledger. -> [telegram texts]. A key the agent skipped stays untriaged.

    An ALREADY-triaged key is not untriaged, though: it has a verdict and reached the agent only
    because recheck() let it through, so its cooldown is refreshed whatever comes back. Without
    that, a re-look the agent declines to answer leaves `at` at the old verdict, recheck() passes
    again on the next run, and the key goes to a fresh `claude -p` run every hour -- the flood the
    cooldown above exists to bound. A never-triaged key still gets no entry and is picked up again.
    """
    given = {key(i) for i in batch}
    msgs = []
    answered = set()
    for it in items:
        k = it.get("key")
        if k not in given:
            errlog.warn("incident-triage: agent returned an unknown key %r, ignored" % k)
            continue
        disp = it.get("disposition")
        if disp not in DISPOSITIONS:
            # Substituting a plausible verdict for one the agent did not give is the hard rule's
            # second clause, and `known` is the worst available substitution: it reads as "the
            # cause is understood", it sets the category's disposition for incident_digest's
            # weekly roundup, and it comes back as `your_previous_verdict` on every re-look --
            # indistinguishable from a verdict the agent actually returned. The live queue shows
            # this agent does use words outside the set: claude-dev/lane-notifications carries
            # ack_verdict `monitoring`. err and not the unknown-key branch's warn-and-`continue`
            # above: that branch DISCARDS the item, which is safe for a key already in the ledger,
            # while discarding a never-triaged one leaves it untriaged, so the next hourly run
            # hands it to a fresh `claude -p` -- the flood RECHECK_H exists to bound. So the
            # substitution stays and stops being silent.
            errlog.err("incident-triage: %s: disposition %r is not one of %s; recorded as `known`"
                       % (k, disp, sorted(DISPOSITIONS)))
            disp = "known"
        cat = (it.get("category") or "uncategorised").strip()[:80]
        answered.add(k)
        led["keys"][k] = {"category": cat, "disposition": disp, "at": now,
                          "verdict_at": now,     # `at` is the cooldown and gets bumped; this does not
                          "example": str(it.get("example") or "")[:240],
                          "issue": str(it.get("issue") or "")}
        c = led["categories"].setdefault(cat, {"first": now})
        c.update(desc=str(it.get("category_desc") or c.get("desc", ""))[:200], disposition=disp,
                 example=led["keys"][k]["example"] or c.get("example", ""), last=now)
        if it.get("tier") in TIERS:
            c["tier"] = it["tier"]
        # Triage no longer writes to the operator (2026-11-16): an `operator` verdict is an urgent
        # item on the planner's queue, and the planner alone decides what reaches him. A `telegram`
        # an older persona still returns is dropped here, deliberately.
    unanswered = sorted(k for k in given - answered if k in led["keys"])
    for k in unanswered:
        led["keys"][k]["at"] = now                  # cooldown holds; the verdict is left alone
    if unanswered:
        errlog.warn("incident-triage: re-examined with no verdict returned, cooldown refreshed: %s"
                    % ", ".join(unanswered))
    return msgs


def main():
    dry = "--dry" in sys.argv[1:]
    try:
        rows = fetch()
    except Exception as exc:
        errlog.err("incident-triage: could not read the queue at %s" % URL, exc)
        return 1
    led = load()
    now = int(time.time())
    newest = {}
    for i in rows:                          # one row per key, the most recent
        k = key(i)
        if k not in newest or i.get("last_seen", 0) > newest[k].get("last_seen", 0):
            newest[k] = i
    fresh = {k: i for k, i in newest.items() if recheck(led["keys"].get(k), i, now)}
    todo = sorted(fresh.values(), key=lambda i: -int(i.get("score") or 0))
    if not todo:
        print("incident-triage: nothing new (%d keys triaged)" % len(led["keys"]))
        return 0
    batch = todo[:BATCH]
    if dry:
        for i in batch:
            print("would triage:", key(i), i.get("kind"))
        print("(%d more waiting)" % (len(todo) - len(batch)))
        return 0
    import run
    try:
        out = run.run_agent("triage", prompt(batch, led["categories"], led["keys"]),
                            timeout=1200)
        items = parse(out)
    except Exception as exc:
        errlog.err("incident-triage: triage run failed, %d incident(s) stay untriaged" % len(batch), exc)
        return 1
    again = sum(1 for i in batch if key(i) in led["keys"])      # before apply() folds them in
    msgs = apply(led, batch, items, now)
    save(led)                               # before Telegram: a send failure must not re-triage
    if msgs:
        import tg
        for m in msgs[:MAX_TG]:
            try:
                tg.send(m, agent="watchdog")
            except Exception as exc:
                errlog.err("incident-triage: operator alert not delivered: %r" % m[:120], exc)
        if len(msgs) > MAX_TG:
            errlog.warn("incident-triage: %d operator alerts beyond the per-run cap, not sent" % (len(msgs) - MAX_TG))
    print("incident-triage: triaged %d (%s), %d re-examined, %d to operator, %d still waiting"
          % (len(items), ", ".join("%s=%d" % (d, sum(1 for x in items if x.get("disposition") == d))
                                   for d in sorted(DISPOSITIONS)), again, len(msgs),
             len(todo) - len(batch)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
