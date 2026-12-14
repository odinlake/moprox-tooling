#!/usr/bin/env python3
"""Adaptive cadence for a loop agent: how many cycles a day it has earned.

Operator, 2026-12-14: the analyst took 58% of all agent spend at a fixed ~9 cycles a day. Cut it
"by a lot", but let it earn cycles back "if something happens and it starts generating good
findings", with "a ceiling and a floor" and a "precaution against it gaming the system".

THE RULE
  Three levels, cycles per day (cadence.json, per agent): floor, normal, ceiling.
  A finding earns a CREDIT only when someone other than the agent JUDGES it worth having:
    - the operator marks it up (`analyst-mark up <slug>`), or
    - coach or valet keeps it as material to their work (services/forward/findings_route.py).
  More than one credit per fact never; from coach and valet, one per topic (first word of the
  slug) in 7 days. A fact the operator marked down earns nothing from anyone.
  Two credits in 7 days move it up a level. It then holds for 7 days. 5 days without a credit
  (7 after a rise) move it down one.

WHY A LANDED FIX IS NOT A CREDIT
  That was the first design, and the replay killed it before it shipped. Measured 2026-12-14 over
  2026-10-01..12-14: fixes by other agents citing an analyst fact came to 70 credits, 5 to 11
  distinct topics a week even without burndown. burndown and the dev queue fix nearly everything
  the analyst publishes, with no judgement of whether it mattered, so "a fix landed" measures the
  analyst's volume. The level would have sat at the ceiling for the whole period. landed() still
  computes it: the Monday roundup draws its two spot-check findings from there, which is how the
  operator gets to judge a sample without reading the store.

WHY IT IS A REPLAY AND KEEPS NO STATE
  level() recomputes the whole history from the start date, on a fixed hourly grid, from the marks
  file. There is no stored level for a cycle to edit, and the answer is the same on every box. The
  agent's own audit verdicts are not an input anywhere.

  The score is deliberately NOT put in the agent's prompt. In a 2026 study of research agents,
  detailed feedback on why work was rejected doubled the rate of evasion (arXiv 2609.28614). This
  file sits under services/loop/, which the loop's change gate already refuses to patch. The marks
  file is in private-data, which a loop agent CAN patch through its change gate; a mark is only
  honoured from the three writers in JUDGES, and loop.py's DENY_PATHS refuses the file.

    python3 cadence.py analyst          # level, credits and why, for a human
"""
import json, re, subprocess, sys, time, urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import errlog

HOME = Path.home()
CONF = Path(__file__).resolve().parent / "cadence.json"
MEMORY = HOME / "projects/moprox-memory"
MARKS = HOME / "projects/private-data/estate/analyst-marks.jsonl"
REPOS = [HOME / "projects/moprox-tooling", HOME / "projects/private-data"]
ISSUES_URL = "http://logview.lan:8016/api/issues?status=all&limit=2000"
DAY = 86400
WINDOW_D, UP_AT, HOLD_UP_D, HOLD_D = 7, 2, 7, 5
WAKE_FROM_H, WAKE_TO_H = 7, 24          # loop@.timer fires hourly 07..23
# The description wording of a fact that answers an audit objection or withdraws a claim. Used by
# landed() only (through the value _facts() returns); credits() does not look at it.
ANSWER = re.compile(r"objections? (is|are) (CONCEDED|UPHELD|REFUTED)|\bWITHDRAWN\b")
ISSUE_ID = re.compile(r"\bi-\d{8}-\d{6}\b")
MIN_SLUG = 12                           # shorter slugs match ordinary words in a commit message


def conf(agent):
    """This agent's cadence settings, or None when it has none (then nothing here applies)."""
    try:
        c = json.loads(CONF.read_text()).get(agent)
    except FileNotFoundError:
        return None
    if not c:
        return None
    lv = c.get("levels")
    if not (isinstance(lv, list) and len(lv) == 3 and all(isinstance(x, int) and x > 0 for x in lv)
            and lv == sorted(lv)):
        raise ValueError(f"{CONF}: {agent}.levels must be three rising positive integers, got {lv!r}")
    start = datetime.fromisoformat(c["start"]).timestamp()
    return {"levels": lv, "start": start}


def _facts(agent):
    """slug -> False when the fact's description answers an audit objection or withdraws a claim
    (ANSWER), else True. Only facts this agent published, read from its journal.

    The value is read by landed() alone, to keep answers out of the Monday spot-check sample.
    credits() tests membership only, on purpose: there the judge is the filter.
    """
    out = {}
    jf = MEMORY / "journals" / f"{agent}.jsonl"
    skips = errlog.Skips(f"parsing {jf.name}")
    lines = jf.read_text().splitlines()
    for ln in lines:
        try:
            slug = json.loads(ln).get("slug")
        except Exception as exc:
            skips.add(exc); continue
        if not slug:
            continue                    # a journal row of another kind (an `op` row), not damage
        if len(slug) < MIN_SLUG or slug in out:
            continue
        try:
            head = (MEMORY / f"{slug}.md").read_text()[:1500]
        except FileNotFoundError:
            continue                    # retired or renamed: it cannot earn anything
        m = re.search(r"^description:\s*(.*)$", head, re.M)
        out[slug] = not ANSWER.search(m.group(1) if m else "")
    skips.report(total=len(lines))
    return out


def _issue_text():
    """issue id -> title+body, so a commit that cites only the issue still reaches the fact."""
    try:
        with urllib.request.urlopen(ISSUES_URL, timeout=20) as r:
            rows = json.loads(r.read().decode()).get("issues") or []
    except Exception as exc:
        errlog.warn("cadence: cannot read the issue board, so commits that cite only an issue "
                    "earn no credit this run", exc)
        return {}
    return {i.get("id"): f"{i.get('title', '')}\n{i.get('body', '')}" for i in rows}


def _commits(since, agent):
    """(ts, message, paths) for commits by anyone but this agent, oldest first."""
    out = []
    for repo in REPOS:
        r = subprocess.run(
            ["git", "log", "origin/main", f"--since={int(since)}", "--name-only",
             "--format=%x1e%ct%x1f%cn%x1f%B%x1f"],
            cwd=str(repo), capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            raise RuntimeError(f"git log failed in {repo}: {r.stderr.strip()[:200]}")
        for rec in r.stdout.split("\x1e")[1:]:
            ts, who, msg, paths = rec.split("\x1f", 3)
            if f"loop@{agent}" in who:
                continue
            out.append((int(ts), msg, [p for p in paths.split("\n") if p.strip()]))
    return sorted(out, key=lambda c: c[0])


JUDGES = ("operator", "coach", "valet")


def _marks():
    """-> (up: slug -> (ts, by), down: set). `down` is the operator's alone and beats every up."""
    up, down = {}, set()
    if not MARKS.exists():
        return up, down
    skips = errlog.Skips(f"parsing {MARKS.name}")
    lines = MARKS.read_text().splitlines()
    for ln in lines:
        try:
            e = json.loads(ln)
            slug, mark, ts, by = e["slug"], e["mark"], float(e["ts"]), e["by"]
            if mark not in ("up", "down") or by not in JUDGES:
                raise ValueError(f"mark {mark!r} by {by!r} is not one this file accepts")
        except Exception as exc:
            skips.add(exc); continue
        if by == "operator" and mark == "down":
            down.add(slug)
        elif by == "operator":
            down.discard(slug); up[slug] = (ts, by)
        elif mark == "up":
            up.setdefault(slug, (ts, by))
    skips.report(total=len(lines))
    return up, down


def landed(agent, start, now, *, facts=None, commits=None, issues=None):
    """[(ts, slug)] oldest first: facts a commit by someone else cites. Information, not credit."""
    facts = _facts(agent) if facts is None else facts
    commits = _commits(start, agent) if commits is None else commits
    issues = _issue_text() if issues is None else issues
    if not facts:
        return []
    pat = re.compile(r"(?<![a-z0-9-])(" + "|".join(map(re.escape, sorted(facts, key=len, reverse=True)))
                     + r")(?![a-z0-9-])")
    # A fix confined to services/loop/ or the agent's own persona directory is its own machinery
    # being repaired: real work, but not evidence that it found something about the estate.
    own = ("services/loop/", f"agents/{agent}/")
    raw = {}                                            # slug -> ts, earliest wins
    for ts, msg, paths in commits:
        if not (start <= ts <= now):
            continue
        if paths and all(p.startswith(own) for p in paths):
            continue                                    # its own machinery being repaired
        text = msg + "".join("\n" + issues.get(i, "") for i in set(ISSUE_ID.findall(msg)))
        for slug in set(pat.findall(text)):
            if facts[slug]:
                raw.setdefault(slug, ts)
    return sorted((ts, slug) for slug, ts in raw.items())


def credits(agent, start, now, *, facts=None, marks=None):
    """[(ts, slug, by)] oldest first. The keyword arguments exist for the tests.

    An answer-fact (flag False in `facts`) is credited like any other fact when a judge keeps it:
    the disputed claim was never published, so the answer is the finding's only published form,
    and audit verdicts are not an input to the cadence.
    """
    facts = _facts(agent) if facts is None else facts
    up, down = _marks() if marks is None else marks
    out, last_topic = [], {}
    for slug, (ts, by) in sorted(up.items(), key=lambda kv: kv[1][0]):
        if slug in down or slug not in facts or not (start <= ts <= now):
            continue
        topic = slug.split("-")[0]
        if by != "operator":
            if ts - last_topic.get(topic, -1e18) < WINDOW_D * DAY:
                continue
            last_topic[topic] = ts
        out.append((ts, slug, by))
    return out


def mark(slug, how, by, now=None):
    """Append one mark. Raises on a slug that is not a published fact, so a typo cannot pass."""
    if how not in ("up", "down") or by not in JUDGES:
        raise ValueError(f"mark must be up|down by one of {JUDGES}, got {how!r} by {by!r}")
    if how == "down" and by != "operator":
        raise ValueError("only the operator marks a finding down")
    if not (MEMORY / f"{slug}.md").exists():
        raise ValueError(f"no published fact named {slug!r} in {MEMORY}")
    MARKS.parent.mkdir(parents=True, exist_ok=True)
    with open(MARKS, "a") as fh:
        fh.write(json.dumps({"ts": int(time.time() if now is None else now), "slug": slug,
                             "mark": how, "by": by}) + "\n")


def replay(cred_ts, start, now):
    """-> (level index 0..2, time of the last change). Pure; hourly grid anchored on `start`."""
    lvl, changed, rose = 1, start, False
    cred_ts = sorted(cred_ts)
    t = start
    while t <= now:
        seen = [c for c in cred_ts if c <= t]
        fresh = [c for c in seen if c > max(changed, t - WINDOW_D * DAY)]
        if len(fresh) >= UP_AT and lvl < 2:
            lvl, changed, rose = lvl + 1, t, True
        elif lvl > 0:
            quiet_since = max([changed] + seen[-1:])
            if t - quiet_since >= (HOLD_UP_D if rose else HOLD_D) * DAY:
                lvl, changed, rose = lvl - 1, t, False
        t += 3600
    return lvl, changed


def slot_start(n, now):
    """Start of the current one-of-n slot of the waking day, or None outside it."""
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    lo, hi = midnight + WAKE_FROM_H * 3600, midnight + WAKE_TO_H * 3600
    if not (lo <= now < hi):
        return None
    width = (hi - lo) / n
    return lo + int((now - lo) // width) * width


def gate(agent, cycle_ts, now=None):
    """-> (may_run, one line saying why). `cycle_ts`: start times of this agent's past cycles.

    One cycle per slot, the waking day cut into as many slots as the level allows. A slot rule and
    not a minimum interval, because an interval compared against an hourly timer loses a whole
    period whenever a wake lands a few seconds early.
    """
    c = conf(agent)
    if c is None:
        return True, ""
    now = time.time() if now is None else now
    try:
        lvl, _ = replay([ts for ts, _, _ in credits(agent, c["start"], now)], c["start"], now)
    except Exception as exc:
        # Fail to NORMAL, not open and not shut: an unreadable repo must neither starve the agent
        # nor hand it the ceiling.
        errlog.err(f"cadence: cannot compute {agent}'s level, so running at the normal level", exc)
        lvl = 1
    n = c["levels"][lvl]
    s = slot_start(n, now)
    if s is None:
        return True, f"cadence: outside the waking day, level {lvl} ({n}/day)"
    if any(ts >= s for ts in cycle_ts):
        return False, f"cadence: this slot's cycle has run, level {lvl} ({n}/day), skipping"
    return True, f"cadence: level {lvl} ({n}/day)"


def main():
    agent = sys.argv[1] if len(sys.argv) > 1 else "analyst"
    c = conf(agent)
    if c is None:
        print(f"{agent}: no cadence configured in {CONF.name}"); return 0
    now = time.time()
    cr = credits(agent, c["start"], now)
    lvl, changed = replay([t for t, _, _ in cr], c["start"], now)
    iso = lambda t: datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")
    print(f"{agent}: level {lvl} of 0..2 = {c['levels'][lvl]} cycles/day (levels {c['levels']}), "
          f"since {iso(changed)}; counting from {iso(c['start'])}")
    for ts, slug, how in cr[-15:]:
        print(f"  credit {iso(ts)}  {how:10}  {slug}")
    if not cr:
        print("  no credits yet")
    week = landed(agent, now - WINDOW_D * DAY, now)
    print(f"  for information, not credit: {len(week)} facts had a fix landed by others in the last "
          f"{WINDOW_D} days")
    return 0


if __name__ == "__main__":
    sys.exit(main())
