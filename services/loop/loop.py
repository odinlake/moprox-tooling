#!/usr/bin/env python3
"""The continuous-agent harness: one bounded cycle per invocation, run as a systemd oneshot.

Not a `while True`. Each wake is a fresh `claude -p`, seeded from a durable ledger, wrapped in four
things the agent cannot opt out of because they happen *around* it:

  1. BUDGET gate      — spend in the last window vs a cap, before anything is spawned.
  2. LIVENESS         — we consume `--output-format stream-json` and reset an idle timer on every
                        event. A long task that keeps emitting is fine; SILENCE is what gets killed.
                        Measuring silence rather than duration is what lets slow work and stuck work
                        be told apart at all.
  3. PROOF            — the agent writes proposals as files; the harness RUNS their verifier scripts.
                        The model never grades its own homework.
  4. LEDGER           — what is in flight is checkpointed, so killing a cycle costs minutes, not work.
                        That is what makes the watchdog safe to be blunt.

Published narration: we re-emit the model's own `thinking` / `text` / `tool_use` as short readable
lines on stdout, which systemd puts in the journal and the fleet lane ships to logview (mo.lan/logs).
`tool_result` is deliberately DROPPED — it is the only block that reaches megabytes, and the UI
collapses it too. Full fidelity stays in ~/.claude/projects/<slug>/*.jsonl on the box for
`cleanupPeriodDays` (90, set in ~/.claude/settings.json on claude-loop; the CLI default is 30).
"""
import fcntl, json, os, queue, re, shutil, signal, subprocess, sys, threading, time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from errlog import err, warn, Skips        # repo hard rule: no silent errors
import notify                              # the loop's one outward voice (firehose group)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import cadence                             # how many cycles a day an agent has earned

HOME     = Path.home()
ROOT     = HOME / ".local/share/moprox/loop"    # shared by every loop agent: the lock and STOP
LOCK     = ROOT / "loop.lock"           # cross-agent mutex; see hold_lock()
STOP     = ROOT / "STOP"                # touch to halt every loop agent; checked first
# Per-agent state. These five are REBOUND by bind_state() before anything reads them, because a
# second instance (loop@burndown) now exists and one ledger for two agents is one agent's ledger
# with another's work in it. They stay module globals rather than becoming a parameter threaded
# through fifteen functions; bind_state() is called once, first thing in main().
STATE    = ROOT
LEDGER   = ROOT / "ledger.json"
PROPOSALS= ROOT / "proposals"           # the agent drops {claim, verify, expect} files here
VERIFIERS= ROOT / "verifiers"           # every verifier ever run, verbatim, one file per cycle
OBJECTIONS= ROOT / "objections"         # every audit objection ever raised, verbatim, one per lens
PATCHES  = ROOT / "patches"             # every change proposal's diff, verbatim, one per cycle
WORK     = ROOT / "work"                # the cycle's scratch worktree, handed to the agent
USAGE    = HOME / ".local/share/moprox/agent-usage.jsonl"   # shared with run.py
AGENTS   = HOME / "projects/private-data/agents"
MEMORY   = HOME / "projects/moprox-memory"
CLAUDE   = os.environ.get("CLAUDE_BIN") or str(HOME / ".local/bin/claude")

IDLE_MAX_S   = int(os.environ.get("LOOP_IDLE_MAX_S", 600))    # silence before we call it stuck
HARD_MAX_S   = int(os.environ.get("LOOP_HARD_MAX_S", 5400))   # backstop; systemd caps this too
BUDGET_H     = float(os.environ.get("LOOP_BUDGET_WINDOW_H", 5))   # Max plan resets on ~5 h windows
BUDGET_CAP   = float(os.environ.get("LOOP_BUDGET_CAP_USD", 8.0))  # THIS agent's share of that window
# The loop's total draw across every agent, which is what crowds coach/valet/the dev sessions. 0 =
# off, which is the historical behaviour and stays the default: with one agent the per-agent cap
# already bounded the total, and switching it on silently would change when the analyst skips.
TOTAL_CAP    = float(os.environ.get("LOOP_TOTAL_CAP_USD", 0))
# NB: spent_recently() sums EVERY loop-* ledger row, refuters included since 9eddaf9c98. The
# deployed cap lives in loop@.service (16) — this default is for a hand-run loop, not production.
MAX_STRIKES  = int(os.environ.get("LOOP_MAX_STRIKES", 3))     # consecutive bad cycles before halting
# A credential death the CLI reports but creds_expired() cannot see. Its predicate is
# `refreshTokenExpiresAt` in the PAST, and that is not the only way the grant dies: on
# 2026-10-01/02 claude-dev rotated the shared refresh token out from under this box's copy, so the
# field the guard tests sat 27 days in the FUTURE while all three spawns came back
# "Failed to authenticate". Cycles 520-522 each took a strike, the latch closed at 08:10:50Z and
# the ledger had to be hand-edited — the outage e845e4584c was written to make impossible. So the
# symptom is classified too, not only the cause. Matched against the raw stream-json line.
AUTH_DEAD    = re.compile(r"Failed to authenticate|OAuth (?:session|token) (?:expired|has expired)"
                          r"|Invalid (?:API key|bearer token)|Please run /login|Not logged in",
                          re.I)
VERIFY_MAX_S = int(os.environ.get("LOOP_VERIFY_MAX_S", 300))
ADVERSARIAL  = os.environ.get("LOOP_ADVERSARIAL", "1") != "0"
REFUTE_MAX_S = int(os.environ.get("LOOP_REFUTE_MAX_S", 420))
# Verifier source, as shown to a refuter and as archived in the ledger. Both were bounded well
# under what the agent actually writes (the longest so far is 10934 chars), so both were cutting.
# Generous on purpose: the ledger digest never carries this field, so the only cost is disk.
SRC_MAX      = int(os.environ.get("LOOP_SRC_MAX", 40000))
# An audit objection, as captured from the refuter. This was _clip(..., 300) at the point of
# capture, so the ledger never held more: 32 of the 34 objections ever raised came back at exactly
# the cap, 36.6% of their text discarded, and for 15 of them the consequence clause — the part that
# says what the defect MEANS for the claim — fell entirely in the discarded tail. The agent is told
# answering an objection is a full increment while being shown two thirds of one.
OBJ_MAX      = int(os.environ.get("LOOP_OBJ_MAX", 4000))
# Attempts per lens before a death is final. A dead lens blocks (a01ce81, and rightly), but the
# analyst objection archive holds 32 deaths over 27 cycles — 21 silent (timeout or non-zero exit),
# 11 parse — and in 5 of those cycles BOTH archived objections were deaths. This comment used to
# price the retry off that 5, which the cycle-609 audit refuted on two counts and correctly: the
# retried class is the SILENT deaths, and only c600 has both of its deaths in it (c402 and c416 are
# parse+parse, never retried; c550 and c602 are silent+parse and keep a final parse death). Worse,
# c550 and c602 are the two cycles whose parse death left a reply on disk, and both replies are
# delivered refutations — so those cycles were not short of readable criticism, only of a parser
# that could read it, which is _closures' job and not this knob's.
#
# That gave n=1, and n=1 was wrong too — but NOT because the archive could not see the rest, as
# this comment claimed at c612 and the cycle-612 audit correctly refuted. The filter was wrong:
# "both ARCHIVED objections are deaths" is met in the silent class by c600 alone, and a lens that
# raises no objection writes no file (see the `if d:` below), so the ABSENCE of a sibling file is
# itself the record that the other lens let the claim stand. Filter instead on "every archived
# objection in this cycle is a death whose parenthetical is a silent one" and the archive alone
# returns all ten: c524 c526 c529 c530 c548 c549 c563 c592 c596 (one file each — the other lens
# passed) plus c600 (both dead). The journal agrees exactly and adds only that the pass is recorded
# positively rather than inferred from absence; over c26..c611 it gives the same 27 death cycles
# and the same 21/11 split, and shows 15 cycles disputed with no substantive objection at all. So
# the retry's warrant is 10 of 27 death cycles, not 1 — those ten cost $22.64 of journalled cycle
# spend and returned 0 accepted between them.
# Whether a completed retry would then have found nothing is of course unknown; what is measured is
# that it was the only blocker. Retried ONLY when the dead lens said nothing inspectable (see
# adversarial) — worst case 2 lenses x 2 timeouts = 1680 s, which still fits loop@.service's
# TimeoutStartSec=7200 beside HARD_MAX_S=5400.
LENS_TRIES   = int(os.environ.get("LOOP_LENS_TRIES", 2))

# Server-level MCP grants: `mcp__<server>` allows every tool that server exposes. Naming tools
# individually is how the analyst ended up with 2 of the estate's 11 servers and a job
# description citing lanes it could not open — an allowlist quietly became a capability policy
# nobody had reviewed. If a server should be off limits, remove it here deliberately.
TOOLS = ("Bash,Read,Write,Edit,Grep,Glob,WebSearch,WebFetch,Task,TodoWrite,NotebookEdit,"
         "mcp__logview,mcp__corpus-search,mcp__mcp-google,mcp__agent-write,"
         "mcp__email-search,mcp__docsearch,mcp__notif-search,mcp__finance-search,"
         "mcp__news-search,mcp__webscout,mcp__totolo")


# --- journal-friendly output ------------------------------------------------
# systemd parses a leading <N> severity prefix on stdout, so logview gets priority colouring and
# filtering for free — no structured-field plumbing needed.
def say(text, pri=6, agent=""):
    tag = f"loop[{agent}] " if agent else "loop "
    for line in str(text).splitlines() or [""]:
        print(f"<{pri}>{tag}{line}", flush=True)


def _clip(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _src(s, n):
    """Bound a block of SOURCE CODE. Keeps newlines, and says out loud when it cut.

    _clip() is for log lines and prose: it folds all whitespace, newlines included, to single
    spaces. Run a Python program through it and what comes out is not a Python program — it is
    either a syntax error or, if the file opened with a `#!` line, one enormous comment that parses
    to an empty module. Both were happening: the refuter was shown an unmarked 6000-char slice
    (11 of 13 verifiers cut mid-statement) and the ledger kept a _clip'd copy (0 of 33 executable).
    Line structure is the payload here, not decoration.
    """
    s = str(s)
    if len(s) <= n:
        return s
    return s[:n] + (f"\n\n# ---- TRUNCATED HERE: {len(s) - n} of {len(s)} chars were cut. "
                    f"What you are reading is NOT the whole program. ----")


def _wrap(s, width=96):
    words, out, cur = str(s).split(), [], ""
    for w in words:
        if len(cur) + len(w) + 1 > width:
            out.append(cur); cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        out.append(cur)
    return out


# --- per-agent state, and the mutex between agents --------------------------
def bind_state(agent):
    """Point the state globals at this agent's own directory, migrating the legacy layout once.

    Until 2026-09-04 every path here was shared, because `loop@analyst` was the only instance ever
    installed. The unit file has said "Templated: loop@analyst, loop@burndown" since the box was
    built, and the second instance is what makes the sharing a defect rather than a shortcut. Two
    agents on one ledger.json is not a merge, it is a last-writer-wins overwrite of `cycle`,
    `strikes` and `inflight`, and one agent's `tried` list read as the other's finished work.

    The migration MOVES the analyst's existing state rather than copying it: a copy leaves a second
    ledger that keeps accruing nothing and looks live. It runs under the lock (main() takes the lock
    first), so it cannot race a cycle already in flight.
    """
    global STATE, LEDGER, PROPOSALS, VERIFIERS, OBJECTIONS, PATCHES, WORK
    STATE = ROOT / agent
    legacy = ROOT / "ledger.json"
    if agent == "analyst" and legacy.exists() and not (STATE / "ledger.json").exists():
        STATE.mkdir(parents=True, exist_ok=True)
        for name in ("ledger.json", "proposals", "verifiers", "objections"):
            src = ROOT / name
            if src.exists():
                shutil.move(str(src), str(STATE / name))
        say(f"migrated legacy shared state into {STATE} (one ledger per agent from here on)", 5, agent)
    LEDGER    = STATE / "ledger.json"
    PROPOSALS = STATE / "proposals"
    VERIFIERS = STATE / "verifiers"
    OBJECTIONS= STATE / "objections"
    PATCHES   = STATE / "patches"
    WORK      = STATE / "work"


def hold_lock(agent):
    """Take the cross-agent mutex, or return None if another agent's cycle is running.

    Reinstated 2026-09-04. It was added in 6925660 and deleted in a4ec02a (2026-08-09) by a commit
    whose message describes only an addition; `loop.lock` sat on disk, 0 bytes, orphaned, for a
    month. It was inert while one instance existed. It is not inert now.

    NON-BLOCKING, and a failed acquire is a clean exit, not a wait: nothing waits on these agents,
    so a skipped cycle costs an hour of latency on work nobody is blocked on, while a queued one
    would sit holding a systemd job slot and could still be waiting when its own next timer fires.
    The lock is held for the WHOLE cycle including verification and landing, because the expensive
    conflict is not two agents writing one file, it is two agents pushing to the same repo from
    two worktrees at once.
    """
    ROOT.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.write(f"{agent} pid={os.getpid()} since={datetime.now().isoformat(timespec='seconds')}\n")
    fh.flush()
    return fh


def agent_conf(agent):
    """Per-agent harness settings, declared beside the persona in the agent's own directory.

    Absent file = the analyst's historical behaviour exactly, so adding a second agent changes
    nothing for the first. Keys: `inject` (which pull surfaces are pushed into the prompt) and
    `budget_cap_usd` (this agent's share of the window). Same principle as capabilities.json:
    stated where a human can read it, checked from outside the agent.
    """
    p = AGENTS / agent / "loop.json"
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        return {}
    except Exception as exc:
        err(f"agent_conf: {p} is unreadable, so running on defaults, which may not be what you meant",
            exc)
        return {}


# --- ledger -----------------------------------------------------------------
def load_ledger():
    if LEDGER.exists():
        try:
            return json.loads(LEDGER.read_text())
        except Exception as exc:
            # Falling back to a blank ledger would silently discard every tried/accepted item and
            # the loop would cheerfully re-derive months of dead ends. Preserve and refuse instead.
            bad = LEDGER.with_suffix(".corrupt")
            LEDGER.rename(bad)
            err(f"ledger unreadable, preserved at {bad} — REFUSING to start with a blank one", exc)
            raise SystemExit(1)
    return {"cycle": 0, "strikes": 0, "open": [], "tried": [], "accepted": [], "inflight": None}


def save_ledger(l):
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER.with_suffix(".tmp")
    tmp.write_text(json.dumps(l, indent=1))
    tmp.replace(LEDGER)


# --- budget -----------------------------------------------------------------
def spent_recently(hours, agent=None):
    """Spend in the window: this agent's own if named, every loop agent's if not.

    Both are needed once there are two agents. A single shared measure against a single cap means
    whichever agent wakes first spends the window and the other starves, and it starves silently,
    since a budget skip is a clean exit. A per-agent measure alone loses the thing the shared one
    was actually for: the Max window is shared with coach, valet and the dev sessions, so the loop's
    TOTAL draw is the number that crowds them. main() gates on both and says which one bit.
    """
    if not USAGE.exists():
        return 0.0
    want = f"loop-{agent}" if agent else None
    cut, tot = time.time() - hours * 3600, 0.0
    lines = USAGE.read_text().splitlines()
    skips = Skips("parsing agent-usage.jsonl")
    for ln in lines:
        try:
            r = json.loads(ln)
        except Exception as exc:
            skips.add(exc); continue
        a = str(r.get("agent", ""))
        hit = (a == want) if want else a.startswith("loop")
        if hit and (r.get("ts") or 0) >= cut:
            tot += float(r.get("cost_usd") or 0)
    skips.report(total=len(lines))
    return tot


def log_usage(agent, res, outcome):
    USAGE.parent.mkdir(parents=True, exist_ok=True)
    u = (res or {}).get("usage") or {}
    rec = {"ts": int(time.time()), "agent": f"loop-{agent}", "outcome": outcome,
           "cost_usd": (res or {}).get("total_cost_usd") or 0,
           "turns": (res or {}).get("num_turns"), "ms": (res or {}).get("duration_ms"),
           # All three input counters, because the sole reader (agents/usage.py) computes
           # ctx = in + cache_read + cache_write. Writing only `in` — the UNCACHED remainder —
           # reported a fraction of the real context and made the loop look far cheaper per turn
           # than it is. The estate's own telemetry was the least trustworthy data it held.
           "in": u.get("input_tokens", 0), "out": u.get("output_tokens", 0),
           "cache_read": u.get("cache_read_input_tokens", 0),
           "cache_write": u.get("cache_creation_input_tokens", 0),
           # agents/usage.py computes ctx = in + cache_read + cache_write, and run.py writes all
           # three. This writer used to emit only `in` (the UNCACHED remainder), so usage.py read
           # the missing keys as 0 and reported loop-analyst's standing context as 47 tokens at
           # 0% cache — 707 input tokens against 324,716 output over 457 turns. Keep all three.
           "cache_read": u.get("cache_read_input_tokens", 0),
           "cache_write": u.get("cache_creation_input_tokens", 0),
           "error": (res or {}).get("is_error")}
    with open(USAGE, "a") as f:
        f.write(json.dumps(rec) + "\n")


# --- the model's narration → readable lines ---------------------------------
def emit_event(e, agent, state):
    """Re-emit one stream event as human-readable lines. Returns True if it was worth printing."""
    t = e.get("type")
    if t == "assistant":
        printed = False
        for c in (e.get("message") or {}).get("content") or []:
            if not isinstance(c, dict):
                continue
            k = c.get("type")
            if k == "thinking":
                for ln in _wrap(_clip(c.get("thinking", ""), 300)):
                    say(f"~ {ln}", 6, agent); printed = True
            elif k == "text" and c.get("text", "").strip():
                for ln in _wrap(_clip(c["text"], 400)):
                    say(f"> {ln}", 6, agent); printed = True
            elif k == "tool_use":
                inp = c.get("input") or {}
                # one-line target, never the payload
                target = inp.get("command") or inp.get("file_path") or inp.get("pattern") \
                         or inp.get("url") or inp.get("description") or ""
                say(f"· {c.get('name','?'):<6} {_clip(target, 80)}", 6, agent); printed = True
                state["tools"] += 1
        return printed
    if t == "result":
        return False          # summarised by the caller
    return False              # system/user(tool_result)/rate_limit — deliberately not published


# --- spawning ---------------------------------------------------------------
def run_cycle_agent(agent, prompt):
    """Spawn claude, stream it, enforce idle + hard timeouts.

    -> (result_dict|None, outcome, auth_dead) where auth_dead is the matched credential-failure
    phrase from the CLI's own output, or None.
    """
    cwd = AGENTS / agent
    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")}
    env.update({
        "PATH": f"{HOME}/.local/bin:" + env.get("PATH", "/usr/bin:/bin"),
        # Nothing may wait on a human: no pagers, no prompts, no interactive apt/ssh.
        "PAGER": "cat", "GIT_PAGER": "cat", "GIT_TERMINAL_PROMPT": "0",
        "DEBIAN_FRONTEND": "noninteractive", "CI": "1",
        # work.sh reads these, so the agent never has to know its own name or state path to make
        # itself a worktree. Also what makes an agent's shell able to tell which loop it is in.
        "LOOP_AGENT": agent, "LOOP_STATE": str(STATE),
    })
    cmd = [CLAUDE, "-p", prompt, "--output-format", "stream-json", "--verbose",
           "--permission-mode", "bypassPermissions", "--allowedTools", TOOLS,
           "--add-dir", str(HOME / "projects/moprox-tooling"),
           str(HOME / "projects/private-data"), str(HOME / "projects/moprox-memory"),
           str(STATE)]
    p = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, bufsize=1, start_new_session=True)

    q, done = queue.Queue(), object()

    def pump():
        # iter(readline) NOT `for ln in p.stdout` — file-object iteration uses an internal read-ahead
        # buffer that blocks until it fills, so events arrive in clumps or not at all. That silence
        # looks exactly like a hung agent to the watchdog below, and cost one 9-minute false "stuck".
        try:
            for ln in iter(p.stdout.readline, ""):
                q.put(ln)
        finally:
            q.put(done)

    def pump_err():
        # NEVER discard stderr: a claude that fails to start is otherwise indistinguishable from one
        # that is merely quiet, and you wait out the whole idle timeout to learn nothing.
        try:
            for ln in iter(p.stderr.readline, ""):
                if ln.strip():
                    say(f"! {_clip(ln, 200)}", 4, agent)
        except Exception as exc:
            err("stderr pump died — claude errors will be invisible for this cycle", exc)

    threading.Thread(target=pump, daemon=True).start()
    threading.Thread(target=pump_err, daemon=True).start()

    state = {"tools": 0}
    stream_skips = Skips("parsing stream-json events")
    result, outcome, started, last = None, "ok", time.time(), time.time()
    while True:
        budget_left = HARD_MAX_S - (time.time() - started)
        if budget_left <= 0:
            outcome = "hardcap"; break
        try:
            item = q.get(timeout=min(15, max(1, IDLE_MAX_S)))
        except queue.Empty:
            idle = time.time() - last
            if idle > IDLE_MAX_S:
                outcome = "stuck"; break
            # Heartbeat so a quiet agent is visibly distinct from a dead harness.
            if int(idle) and int(idle) % 60 < 16:
                say(f"… waiting {int(idle)}s (idle limit {IDLE_MAX_S}s)", 6, agent)
            continue
        if item is done:
            break
        last = time.time()
        try:
            e = json.loads(item)
        except Exception as exc:
            stream_skips.add(exc); continue
        if e.get("type") == "result":
            result = e
        else:
            emit_event(e, agent, state)
        # Scanned on the RAW event line, not on a parsed field: on 2026-10-01T23:03:18Z the CLI
        # reported its own credential death as an `assistant`/`text` block, and nothing says the
        # next shape will be the same. Checked here and acted on in main(), where cost is known.
        if AUTH_DEAD.search(item):
            state["auth_dead"] = AUTH_DEAD.search(item).group(0)

    stream_skips.report()
    if outcome != "ok":
        say(f"KILLED ({outcome}) after {int(time.time()-started)}s, {state['tools']} tool calls "
            f"— last activity {int(time.time()-last)}s ago", 3, agent)
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGTERM); time.sleep(3)
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass          # benign: it already exited between the SIGTERM and the SIGKILL
    p.wait(timeout=30)
    return result, outcome, state.get("auth_dead")


# --- proof ------------------------------------------------------------------
def verify(prop, cyc, agent):
    """Run the proposal's own check. The harness executes it; the agent only wrote it."""
    script = prop.get("verify")
    if not script:
        return False, "no verify script"
    # Keep the source before running it. The ledger's copy is bounded and lives inside a JSON
    # digest; this one is the program itself, on disk, forever. Cycles 26-59 were archived only in
    # the ledger, where _clip() folded every newline and cut 32 of 34 at 4000 chars — 46% of the
    # source gone — and the only reason those are recoverable at all is that /tmp had not been
    # swept. Nothing here should depend on the agent remembering to save its own work.
    try:
        VERIFIERS.mkdir(parents=True, exist_ok=True)
        # A cycle may drop more than one proposal; never let the second silently erase the first.
        dst, n = VERIFIERS / f"c{cyc}.py", 1
        while dst.exists() and dst.read_text() != str(script):
            n += 1
            dst = VERIFIERS / f"c{cyc}-{n}.py"
        dst.write_text(str(script))
    except OSError as exc:
        warn(f"could not archive verifier for cycle {cyc}: {exc}")
    # A verifier that touches nothing cannot fail, so it proves nothing: `print("ok")` with
    # expect="ok" passes trivially. Require evidence that it actually consults the world. This is a
    # HEURISTIC, not a proof — a determined tautology still gets through, which is why the digest
    # reports evidence alongside every accepted claim for you to eyeball.
    if not any(tok in script for tok in (
            "open(", "glob", "json.load", "read_text", "subprocess", "Path(", "os.listdir",
            "os.walk", "os.scandir", "sqlite3", "requests", "urllib", "csv.", "pandas")):
        return False, "verifier performs no I/O — it cannot fail, so it proves nothing"
    try:
        r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                           timeout=VERIFY_MAX_S, stdin=subprocess.DEVNULL,
                           cwd=str(HOME), env={**os.environ, "PAGER": "cat"})
    except subprocess.TimeoutExpired:
        return False, f"verifier timed out after {VERIFY_MAX_S}s"
    out = (r.stdout or "").strip()
    if r.returncode != 0:
        return False, f"verifier exit {r.returncode}: {_clip(r.stderr or out, 200)}"
    expect = str(prop.get("expect", "")).strip()
    ok = (expect.lower() in out.lower()) if expect else bool(out)
    return ok, _clip(out, 200)


# Two lenses, deliberately different. A verifier the agent wrote can pass for two unrelated
# reasons: the CHECK is hollow (it does not actually test the claim), or the CHECK is fine but the
# CLAIM says more than the evidence supports. One skeptic asked twice catches the first kind twice
# and the second kind never, so the lenses are split along that seam.
LENSES = [
    ("check", "Does the verifier actually test the stated claim? Look for: an `expect` string that "
              "would appear whatever the data said; a script that recomputes something narrower "
              "than the claim; hard-coded values; a filter that quietly selects the confirming "
              "cases; arithmetic that cannot come out any other way."),
    ("claim", "Is the claim's inference sound given the evidence produced? Look for: correlation "
              "stated as mechanism; a changepoint that is one of many equally good ones; n too "
              "small for the confidence expressed; the non-matching cases never examined; a "
              "generalisation wider than the window actually measured."),
]


# The change lenses. Same seam as the claim lenses (is the CHECK hollow, or does the WORK
# outrun it), but a diff fails in ways a claim cannot, so the second lens asks about the change itself
# rather than about an inference. Fixing the symptom while the cause stands is the failure this
# whole agent is most likely to produce, so it is named first.
CHANGE_LENSES = [
    ("check", "Does the check actually test the fix? It failed before the patch and passed after, "
              "so it is sensitive to SOMETHING in the diff, but to what? Look for: a check that "
              "greps for a string the patch happens to add rather than testing behaviour; a check "
              "that would pass on any edit to that file; an `expect` that matches the patch's own "
              "comment; a test of the happy path only, when the bug was in the error path."),
    ("change", "Does the diff fix the item's CAUSE, and nothing else? Look for: the symptom "
               "patched while the cause stands; an error swallowed rather than handled; a new "
               "failure mode introduced; edits unrelated to the item riding along; a narrower fix "
               "than the item describes, presented as the whole thing; anything that changes "
               "behaviour the item never mentioned."),
]


def _subject(prop, evidence, tree):
    """The thing being audited, as a prompt block. A claim and a change read differently."""
    if prop.get("patch"):
        return (f"THE ITEM: {prop.get('item')}\n\nWHY IT MATTERS: {prop.get('why')}\n\n"
                f"THE PATCH:\n```diff\n{_src(prop.get('patch'), SRC_MAX)}\n```\n\n"
                f"THE CHECK THE HARNESS RAN (it FAILED without the patch and PASSED with it; "
                f"that differential is already established, do not re-argue it):\n"
                f"```python\n{_src(prop.get('check'), SRC_MAX)}\n```\n\n"
                f"EXPECTED SUBSTRING: {prop.get('expect')}\n\n"
                f"RESULT: {_clip(evidence, 1500)}\n\n"
                f"The patched tree is at {tree}. Read it, run things in it, it is a throwaway "
                f"worktree. Nothing you do there is published.\n\n")
    return (f"CLAIM: {prop.get('claim')}\n\nWHY IT MATTERS: {prop.get('why')}\n\n"
            f"EXPECTED SUBSTRING: {prop.get('expect')}\n\n"
            f"THE VERIFIER THAT PASSED:\n```python\n{_src(prop.get('verify'), SRC_MAX)}\n```\n\n"
            f"ITS OUTPUT:\n{_clip(evidence, 1500)}\n\n")


class LensFailed(Exception):
    """A refuter that never returned a verdict. NOT an approval.

    Until cycle 378 every failure path in refute() — timeout, non-zero exit, no JSON verdict,
    unparseable verdict — returned None, the same value as "this lens found nothing". adversarial()
    tested only `if d:`, so there was no flow control anywhere that could tell a dead skeptic from a
    satisfied one, and the gate published on one lens while CLAUDE.md warranted two. It failed open
    hardest on the hardest claims, because the refuter doing the most reading is the one that hits
    REFUTE_MAX_S: measured over 2026-08-08..09-06, 8 of 248 audited cycles logged only one of their
    two refuter runs and 6 of those were published as accepted estate facts.
    """


def _closures(text):
    """A candidate verdict, then the same text with the minimal missing closers appended.

    Only the shapes actually observed, in the order they were observed. Nothing here edits the
    skeptic's words; each variant only terminates a string or an object the skeptic left open.
    """
    yield text
    stripped = text.rstrip()
    if stripped.endswith("}"):
        # `{"refuted": true, "defect": "...sentence.}` — the closing quote was omitted, so the final
        # brace is part of the string. Four of the seven archived replies are this one.
        yield stripped[:-1].rstrip() + '"}'
    yield text + '"}'      # cut off inside the defect string
    yield text + "}"       # cut off after the closing quote (c571-claim)
    yield text + '"'


# How a verdict opens, as the refuter prompt asks for it. _VERDICT_OPENS is the looser test: any
# object whose first key is "refuted" is the skeptic's attempt at a verdict, parseable or not.
_VERDICT_HEAD = re.compile(r'\{\s*"refuted"\s*:\s*(true|false)\s*,\s*"defect"\s*:\s*"')
_VERDICT_TAIL = re.compile(r'"\s*\}[\s`]*\Z')
_VERDICT_OPENS = re.compile(r'\{\s*"refuted"')


def _requoted(cand):
    """A COMPLETE verdict whose only fault is bare `"` inside the defect string, or None.

    c681-claim and c1007-claim: `{"refuted": true, "defect": "` ... `."}` with four unescaped
    quotes in the sentence (the skeptic quoting the claim's wording; in c1007 shell artefacts of
    the form '"'"', and the object is followed by a closing code fence). json.loads dies at the
    first of them with "Expecting ',' delimiter" and no closer appended by _closures can help,
    because the fault is in the middle. Both were recorded as "re-propose it unchanged".

    So take the defect as the text between the fixed head and the final `"}`. `refuted` is the
    skeptic's own literal and the defect is their text verbatim. Deliberately narrow, and only
    ever tried after the strict parse and the closers have failed for the same candidate:
    - a payload containing a backslash is refused, because then some quotes are escaped and some
      are not and there is no telling which `"` ends the string;
    - a payload with no `"` is refused, because then bare quotes are not why it failed;
    - the object must be closed (`"}` then only whitespace or backticks to the end of the reply).
    """
    m, t = _VERDICT_HEAD.match(cand), _VERDICT_TAIL.search(cand)
    if not m or not t or t.start() < m.end():
        return None
    payload = cand[m.end():t.start()]
    if "\\" in payload or '"' not in payload:
        return None
    return {"refuted": m.group(1) == "true", "defect": payload}


def _verdict(out):
    """The refuter's verdict: the last JSON object in its reply. Raises LensFailed if there is none.

    This was `out[out.rfind("{"):out.rfind("}") + 1]`, which is not brace-balanced. A defect
    sentence that itself contains a brace — a set `{0,61}`, a dict, an f-string, a regex quantifier
    — puts the last `{` INSIDE the verdict, so the slice starts mid-string and json.loads dies with
    `Expecting property name enclosed in double quotes: line 1 column 2`. That failure is fail-closed
    (a01ce81): the lens is recorded as dead and files an objection of its own, so one brace in a
    skeptic's own sentence can dispute a claim that skeptic was letting stand. Before 97df320 the
    raw reply was not archived on that path either, so for every death up to then what the skeptic
    actually said is gone; since 97df320 it is kept (c440-check-reply.txt, the only one so far).
    Most lens-deaths in the analyst
    ledger carry that parse signature, but NOT all: through c440 the objection archive holds 8
    deaths, 7 parse and 1 timeout (c428-claim, "timed out after 420s"). Count them by matching the
    template in adversarial() anchored at offset 0 — a bare `"LENS DID NOT COMPLETE" in text` also
    catches every objection that merely quotes the phrase, which is 2 of 10 matches through c441,
    both of them substantive objections about this machinery (c419-claim, c441-check).

    Scan candidate openings right to left with raw_decode instead, and take the last one that is
    actually a verdict. Same "last JSON object" intent, minus the assumption that no brace ever
    appears inside it.

    That is still not enough, because the remaining parse deaths are not the parser's fault and are
    not "no verdict" either: the skeptic writes the whole verdict and drops its last one or two
    characters. Five dead-lens replies the archive held in 2026-10 (c440-check, c550-claim,
    c571-claim, c601-check, c602-claim — replies are kept only since 97df320, and these were then
    every parse death that could be inspected) open the rightmost brace with `{"refuted": true, "defect": "` and carry a
    complete defect sentence ending in a full stop. Four omit the closing `"` before the final `}`,
    which leaves the `}` inside the string; one is cut off after the closing `"` with no `}`. Every
    one was recorded as "the claim was not audited on this lens ... re-propose it unchanged" — the
    opposite of the truth, since all five were delivered refutations naming a specific defect.
    So append the minimal missing closers (see _closures) before giving up. Nothing is invented: the
    defect text published is the skeptic's own, and `refuted` is always read, never defaulted. The
    cost of being wrong is a defect sentence truncated mid-word, which is strictly better than a
    refutation thrown away and relabelled as an audit that never ran.

    By 2026-12 the archive held seven replies, and the two new ones (c681-claim, c1007-claim) are a
    third shape: a complete, closed verdict with bare `"` inside the defect. When strict parse and
    closers have both failed for a candidate, _requoted reads that shape (see there for its limits).

    And once a candidate that OPENS as a verdict (`{"refuted"`) has failed all three, the scan
    stops: the lens is dead. It used to carry on leftwards and return any earlier object with a
    "refuted" key, so a skeptic that echoed the reply format and then wrote an unparseable
    refutation — `Format {"refuted": false, "defect": ""} ok.` followed by a verdict with mixed
    escaping — was read as refuted=False and the claim published over it. A rightmost brace that
    merely sits inside the defect sentence does not open with "refuted", so that case (b90d40d)
    still scans on to the real verdict.

    The reported diagnostic is the RIGHTMOST candidate's error, preferring one that at least opens a
    "refuted" key. It used to be `last` after the loop, i.e. the LEFTMOST brace in the whole reply —
    which for c601-check pointed at `{lens[0]}` inside a quoted git diff on line 10, nowhere near
    the verdict on line 35. Its line/column are now relative to the candidate, not to the reply,
    because each candidate is decoded from offset 0 (the closers have to go on its end, not the
    reply's).
    """
    first, best, i = None, None, out.rfind("{")
    while i >= 0:
        for cand in _closures(out[i:]):
            try:
                v, _ = json.JSONDecoder().raw_decode(cand, 0)
            except ValueError as exc:
                failure = exc
            else:
                if isinstance(v, dict) and "refuted" in v:
                    return v
                failure = ValueError("JSON object carried no 'refuted' key")
            first = first if first is not None else failure
            if best is None and "refuted" in cand[:64]:
                best = failure
        v = _requoted(out[i:])
        if v is not None:
            return v
        if _VERDICT_OPENS.match(out[i:]):
            break       # the skeptic's verdict, unreadable: a dead lens, not a licence to look left
        i = out.rfind("{", 0, i)
    if first is None:
        raise LensFailed("returned no JSON verdict")
    raise LensFailed(f"verdict was not valid JSON ({best if best is not None else first})")


TRANSCRIPTS = HOME / ".claude/projects/-home-mikael"   # refute() runs claude with cwd=$HOME
TAIL_RESULTS = 8          # tool_result blocks kept from a dead lens's transcript
TAIL_BLOCK = 6000         # chars per kept block
# Transcript tails of killed attempts whose lens a LATER attempt rescued, for the most recent
# adversarial() call only. The rescue's verdict replaces the death notice that named the file, so
# without this list an accepted claim's tail is on disk with nothing naming it (c993-check).
ORPHANED_TAILS = []


def _dead_transcript(prompt, t0):
    """_find_dead_transcript, which must never turn a LensFailed into a crash of the cycle."""
    try:
        return _find_dead_transcript(prompt, t0)
    except Exception as exc:
        err("dead-lens transcript: recovery failed, the death notice goes out without it", exc)
        return ""


def _find_dead_transcript(prompt, t0):
    """The bounded tail of the session a dead refuter left on disk, or "" if it cannot be found.

    A timeout discards the child's stdout, so before this the only record of a killed lens was the
    harness's own one-line death notice — and its advice, "re-propose it unchanged", had the analyst
    publish over refutations that were on screen when the lens was killed (c987's [claim] slot). The
    claude CLI keeps the session anyway: cwd=$HOME puts it in TRANSCRIPTS/<uuid>.jsonl, ~30 days.

    Matched exactly, never newest-file: the session's first record carries the prompt verbatim
    (a `queue-operation` enqueue, or the first user message), restricted to files written since the
    subprocess started at t0 — the LENS_TRIES retry sends the identical prompt, and the earlier
    attempt's file stopped changing before this one began. Kept: every assistant text, a one-line
    note per tool call, and the last TAIL_RESULTS tool results — these files run 200-300 KB.
    """
    try:
        cands = [f for f in TRANSCRIPTS.glob("*.jsonl") if f.stat().st_mtime >= t0 - 2]
    except OSError as exc:
        warn(f"dead-lens transcript: cannot list {TRANSCRIPTS}: {exc}")
        return ""
    hit = None
    for f in sorted(cands, key=lambda f: f.stat().st_mtime, reverse=True):
        try:
            with open(f, errors="replace") as fh:
                for _, ln in zip(range(12), fh):
                    rec = json.loads(ln)
                    first = rec.get("content") if rec.get("type") == "queue-operation" else \
                        (rec.get("message") or {}).get("content") if rec.get("type") == "user" else None
                    if isinstance(first, str):
                        if first == prompt:
                            hit = f
                        break
        except (OSError, ValueError) as exc:
            # A session being written concurrently can end mid-line; it is not ours, or not yet.
            warn(f"dead-lens transcript: skipped {f.name}: {exc}")
            continue
        if hit:
            break
    if not hit:
        warn(f"dead-lens transcript: no session in {TRANSCRIPTS} since t0 carries this prompt")
        return ""
    events, skips = [], Skips(f"parsing dead-lens transcript {hit.name}")
    with open(hit, errors="replace") as fh:
        for ln in fh:
            try:
                rec = json.loads(ln)
            except ValueError as exc:
                skips.add(exc)
                continue
            msg = rec.get("message") or {}
            c = msg.get("content")
            if not isinstance(c, list) or rec.get("type") not in ("assistant", "user"):
                continue
            for b in c:
                t = b.get("type")
                if t == "text" and rec["type"] == "assistant":
                    events.append(("text", b.get("text", "")))
                elif t == "tool_use":
                    events.append(("call", f"{b.get('name')} {_clip(json.dumps(b.get('input')), 400)}"))
                elif t == "tool_result":
                    r = b.get("content")
                    if isinstance(r, list):
                        r = "\n".join(x.get("text", "") for x in r if isinstance(x, dict))
                    events.append(("result", str(r or "")))
    skips.report()
    results = [i for i, (k, _) in enumerate(events) if k == "result"]
    keep = set(results[-TAIL_RESULTS:])
    out = [f"# dead lens session {hit.name} ({len(results)} tool results, last "
           f"{len(keep)} kept)\n"]
    for i, (k, v) in enumerate(events):
        if k == "result" and i not in keep:
            continue
        if k == "result" and len(v) > TAIL_BLOCK:
            v = v[:TAIL_BLOCK] + f"\n… [{len(v) - TAIL_BLOCK} more chars cut]"
        out.append(f"--- {k}\n{v}\n")
    return "\n".join(out)


def refute(prop, evidence, lens, agent, tree=None):
    """Spawn one independent skeptic. Returns a defect string, or None if it found nothing.

    Raises LensFailed if the skeptic did not deliver a verdict at all. That is not a defect in the
    claim and not an endorsement of it — it is an audit that did not happen, and the caller must
    treat it as blocking.

    Read-oriented tools only, and it is told plainly that vague doubt is not refutation — an
    adversary that can reject on a feeling rejects everything, which is as useless as accepting
    everything. It must name something specific and checkable.
    """
    name, focus = lens
    what = "change" if prop.get("patch") else "finding"
    prompt = (
        f"You are auditing another agent's {what}. Your job is to REFUTE it if it is refutable.\n\n"
        + _subject(prop, evidence, tree) +
        f"YOUR LENS — {name}: {focus}\n\n"
        f"You may read files and run read-only commands to check. Change nothing.\n"
        f"Only refute if you can name a SPECIFIC, CHECKABLE defect — say what is wrong and how you "
        f"know. Vague doubt, 'more data would help', and style objections are NOT refutations; if "
        f"the finding survives your lens, say so.\n\n"
        f"Your last line must be exactly one JSON object and nothing else:\n"
        f'{{"refuted": true|false, "defect": "one sentence, empty if not refuted"}}'
    )
    # --output-format json for the usage envelope: two refuters run per cycle, each a full agent
    # doing real reading, and NEITHER was ledgered anywhere — log_usage was called once per cycle,
    # for the cycle agent only. Roughly 238 invocations to cycle 119 that no ledger on any host had
    # ever seen, which is also why the Stats page could look plausible while being wrong.
    cmd = [CLAUDE, "-p", prompt, "--output-format", "json",
           "--permission-mode", "bypassPermissions",
           "--allowedTools", "Read,Grep,Glob,Bash,mcp__logview,mcp__corpus-search",
           "--add-dir", str(HOME / "projects/moprox-tooling"),
           str(HOME / "projects/private-data"), str(HOME / "projects/moprox-memory")
           ] + ([str(tree)] if tree else [])
    t0 = time.time()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=REFUTE_MAX_S,
                           stdin=subprocess.DEVNULL, cwd=str(HOME))
    except subprocess.TimeoutExpired:
        warn(f"refuter[{name}] timed out after {REFUTE_MAX_S}s — claim not audited on this lens")
        exc = LensFailed(f"timed out after {REFUTE_MAX_S}s")
        exc.transcript = _dead_transcript(prompt, t0)    # adversarial() archives it
        raise exc from None
    out = (r.stdout or "").strip()
    if r.returncode != 0:
        err(f"refuter[{name}] exited {r.returncode} — claim not audited on this lens",
            RuntimeError(_clip(r.stderr or out, 200)))
        exc = LensFailed(f"exited {r.returncode}: {_clip(r.stderr or out, 200)}")
        exc.transcript = _dead_transcript(prompt, t0)
        raise exc
    # Unwrap the json envelope: {result, usage, total_cost_usd, ...}. The verdict is the last JSON
    # object inside `result`, exactly as before. If the format ever changes, fall back to reading
    # stdout raw — the audit still runs, it just goes unledgered, and that says so.
    try:
        envelope = json.loads(out)
    except Exception:
        envelope = None
    if isinstance(envelope, dict) and "result" in envelope:
        log_usage(agent, envelope, f"refute[{name}]")
        out = (envelope.get("result") or "").strip()
    else:
        warn(f"refuter[{name}] gave no json envelope — verdict read raw, tokens NOT ledgered")
    try:
        v = _verdict(out)
    except LensFailed as exc:
        # Carry the reply out with the exception so adversarial() can archive it. Most lens-deaths
        # on record are parse failures but not all — see _verdict's docstring for the split — and
        # before this line existed the only surviving trace of any of them was the exception
        # message: what the skeptic actually SAID was gone, so nobody could tell a model that wrote
        # a malformed verdict from a parser that mangled a well-formed one, which is the whole
        # reason c418/c419 had to argue the point from brace rates instead of reading it off. A
        # timeout leaves `out` empty, so a reply survives only on the paths that produced output.
        exc.reply = out
        warn(f"refuter[{name}] {exc} — claim not audited on this lens")
        raise
    if v.get("refuted") and str(v.get("defect", "")).strip():
        return f"[{name}] {_clip(str(v['defect']).strip(), OBJ_MAX)}"
    return None


def adversarial(prop, evidence, agent, cyc=0, tree=None):
    """Run every lens. Returns the objections raised, empty if the finding survived EVERY lens.

    Empty means audited and unrefuted — never merely un-run. A lens that raises LensFailed blocks
    with an objection of its own, so the claim comes back disputed rather than published: the whole
    warrant on a published fact is that two independent skeptics looked at it and let it stand, and
    a skeptic that died did not let anything stand. The cost of failing closed is one re-proposal
    (cheap, the claim and its verifier are already written); the cost of failing open is an estate
    fact that says it was audited twice and was not.

    "Cheap" was asserted, never measured, and it is not cheap: a re-proposal is a whole cycle. 10
    of the 27 death cycles in the analyst journal were disputed by a silent death alone — in 9 of
    them the other lens had already passed the claim — so the retry is worth attempting on far more
    than the n=1 the first cross-tab reported; see LENS_TRIES for the cross-tab, for the archive
    filter that also returns all ten, and for why the parse deaths are a parser problem, not a
    retry problem.
    So a silent death is retried first (LENS_TRIES) — see the loop body for why only a silent one.

    Each objection is also written to disk verbatim, for the same reason verifiers are: the ledger
    is a bounded digest, and a disputed claim is published nowhere else, so the ledger's copy of the
    objection was the only copy — and it was cut at 300 chars.
    """
    del ORPHANED_TAILS[:]
    if not ADVERSARIAL:
        return []
    objections = []
    for lens in (CHANGE_LENSES if prop.get("patch") else LENSES):
        reply, tails, archived = None, [], None
        for attempt in range(1, max(1, LENS_TRIES) + 1):
            try:
                d = refute(prop, evidence, lens, agent, tree=tree)
            except LensFailed as exc:
                d = (f"[{lens[0]}] LENS DID NOT COMPLETE — the claim was not audited on this lens "
                     f"({exc}). This is not a defect in the claim: re-propose it unchanged.")
                reply = getattr(exc, "reply", None)
                if getattr(exc, "transcript", ""):
                    tails.append(f"#### attempt {attempt}/{max(1, LENS_TRIES)}: {exc}\n"
                                 + exc.transcript)
                # A killed lens has no verdict, but its session does: what it read and what it was
                # writing when killed. Archive the tail beside the objection and point the death
                # notice at it, so the next cycle reads the work before "re-propose it unchanged"
                # publishes over a refutation that was on screen (c987 [claim]).
                if tails:
                    tp = OBJECTIONS / f"c{cyc}-{lens[0]}-timeout-transcript.txt"
                    try:
                        OBJECTIONS.mkdir(parents=True, exist_ok=True)
                        tp.write_text("\n\n".join(tails))
                        archived = tp
                        d = (f"[{lens[0]}] LENS DID NOT COMPLETE — the claim was not audited on "
                             f"this lens ({exc}). The killed run's transcript tail is at {tp}: "
                             f"READ IT before re-proposing — if it shows the skeptic finding a "
                             f"defect, answer that; otherwise re-propose it unchanged.")
                    except OSError as e:
                        warn(f"could not archive dead-lens transcript for cycle {cyc}: {e}")
                # Retry ONLY a lens that said nothing inspectable — timeout, non-zero exit, empty
                # stdout. There the skeptic refuted nothing and endorsed nothing, so re-running it
                # is a re-run, not an override. A lens that DID speak and could not be parsed even
                # after _closures is final: its reply may carry a real refutation nobody can read,
                # and a retry that came back "no objection" would publish over it. That is the
                # a01ce81 fail-open in a new costume, so the dividing line is whether there are
                # words on disk, not whether the failure feels transient.
                # A dead credential is silent too, and it will be just as dead 420 s later.
                if not reply and not AUTH_DEAD.search(str(exc)) and attempt < max(1, LENS_TRIES):
                    say(f"  ↻ refute[{lens[0]}] died ({exc}) and said nothing — retry "
                        f"{attempt + 1}/{max(1, LENS_TRIES)}", 6, agent)
                    continue
            break
        # The pointer to the archive lives in the death notice, and a later attempt that completes
        # replaces that notice with its own verdict. Carry the path out: onto the objection if the
        # rescue raised one, and to the caller's accepted entry (ORPHANED_TAILS) if it did not. It
        # adds no objection, so no verdict changes.
        if archived and not (d and str(archived) in d):
            note = (f"a killed refute[{lens[0]}] attempt was rescued on a later attempt; the dead "
                    f"run's transcript tail is at {archived} and nothing else names it")
            ORPHANED_TAILS.append(str(archived))
            say(f"  ⚠ {note}", 4, agent)
            if d:
                # FIRST after the lens tag, never at the end: ledger_digest clips an objection to
                # 400 chars on its last rung, and an appended pointer survived on 2 of 18 live
                # objections. The tag stays at offset 0 because death_defect and
                # ledger_digest.objection read the lens name from it. Short form, so the
                # skeptic's own defect keeps most of that budget.
                tag, sep, rest = d.partition("] ")
                ptr = f"[a killed earlier attempt left its transcript tail at {archived}]"
                d = f"{tag}] {ptr} {rest}" if sep and d.startswith("[") else f"{ptr} {d}"
        say(f"  {'✗' if d else '·'} refute[{lens[0]}]: {d or 'no objection'}", 6, agent)
        if reply:
            # Next to the objection it caused, for the same reason the objection is kept at all: a
            # disputed claim is published nowhere, and a lens-death's synthetic objection says only
            # that the parse failed, never what was being parsed. Timeouts and non-zero exits have
            # no reply and write nothing.
            try:
                OBJECTIONS.mkdir(parents=True, exist_ok=True)
                (OBJECTIONS / f"c{cyc}-{lens[0]}-reply.txt").write_text(reply)
            except OSError as exc:
                warn(f"could not archive dead-lens reply for cycle {cyc}: {exc}")
        if d:
            objections.append(d)
            try:
                OBJECTIONS.mkdir(parents=True, exist_ok=True)
                dst, n = OBJECTIONS / f"c{cyc}-{lens[0]}.txt", 1
                while dst.exists() and dst.read_text() != d:
                    n += 1
                    dst = OBJECTIONS / f"c{cyc}-{lens[0]}-{n}.txt"
                dst.write_text(d)
            except OSError as exc:
                warn(f"could not archive objection for cycle {cyc}: {exc}")
    return objections


# --- changes ----------------------------------------------------------------
# A claim proposal is proved by running its verifier once. A CHANGE cannot be: every check a fix
# could be given passes trivially on the tree that already has the fix. So the harness runs the
# check TWICE, in a worktree it made itself, at origin/main:
#
#   leg A, before the patch: the check must NOT pass. A check that passes here is testing
#           something the change did not change, and would have "confirmed" an empty diff.
#   leg B, after the patch:   the check must pass.
#
# The agent never says whether its own fix worked, and it cannot get a pass by writing an agreeable
# check, because the same script has to come out both ways on two trees. This is the differential
# the burndown is built around; nothing else in it is load-bearing.
REPO_DIRS = {name: HOME / "projects" / name
             for name in ("moprox-tooling", "private-data", "moprox-memory")}

# Paths a change proposal may not touch, and why. Both are "a machine owns this file" rules.
DENY_PATHS = {
    "moprox-tooling": [("services/loop/",
                        "the harness that is running you. A bad patch here breaks every future "
                        "cycle including the one that would fix it, and nothing else on this box "
                        "supervises it. Propose harness changes as a finding instead.")],
    "private-data": [("estate/analyst-marks.jsonl",
                      "the operator's, coach's and valet's judgements of the analyst's findings, "
                      "which set its cadence (cadence.py). Not a loop agent's to write.")],
    "moprox-memory": [("MEMORY.md", "the reconciler owns it"),
                      ("CHANGES.md", "the reconciler owns it"),
                      ("CONFLICTS.md", "the reconciler owns it"),
                      ("DIGEST.md", "the steward owns it")],
}


def _git(args, cwd, timeout=180):
    return subprocess.run(["git"] + args, cwd=str(cwd), capture_output=True, text=True,
                          timeout=timeout, stdin=subprocess.DEVNULL)


def run_check(script, tree, expect):
    """Run a change proposal's check against one tree. -> (passed, output).

    The tree is given twice, as $TREE and as argv[1], because a check that hardcodes
    ~/projects/... is measuring the live tree instead of the one under test, so it then passes on
    both legs and is rejected as non-discriminating, which is the right outcome but a confusing
    one to debug. Saying it two ways makes the intended path hard to miss.
    """
    try:
        r = subprocess.run([sys.executable, "-c", script, str(tree)], capture_output=True,
                           text=True, timeout=VERIFY_MAX_S, stdin=subprocess.DEVNULL,
                           cwd=str(tree),
                           # DONTWRITEBYTECODE because a check that imports the code under test
                           # leaves __pycache__ behind in the tree it is inspecting, and the next
                           # thing that reads that tree should not have to know that.
                           env={**os.environ, "TREE": str(tree), "PAGER": "cat",
                                "PYTHONDONTWRITEBYTECODE": "1"})
    except subprocess.TimeoutExpired:
        return False, f"check timed out after {VERIFY_MAX_S}s"
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    if r.returncode != 0:
        return False, f"exit {r.returncode}: {_clip(out, 300)}"
    expect = str(expect or "").strip()
    ok = (expect.lower() in out.lower()) if expect else bool(out)
    return ok, _clip(out, 300)


def syntax_check(tree, files):
    """Cheap breakage guard on the files the patch actually touched.

    Not a test suite, since moprox-tooling has none. This catches the class of damage that is both most
    likely and most expensive here: a service that no longer parses, landing on a box where the
    next thing to notice is a unit failure hours later.
    """
    bad = []
    for rel in files:
        p = tree / rel
        if not p.exists():          # deletions are legitimate
            continue
        if rel.endswith(".py"):
            r = subprocess.run([sys.executable, "-m", "py_compile", str(p)],
                               capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                bad.append(f"{rel}: {_clip(r.stderr, 160)}")
        elif rel.endswith(".sh"):
            r = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                bad.append(f"{rel}: {_clip(r.stderr, 160)}")
        elif rel.endswith(".json"):
            try:
                json.loads(p.read_text())
            except Exception as exc:
                bad.append(f"{rel}: {_clip(exc, 160)}")
    return bad


def denied(repo, files):
    for rel in files:
        for prefix, why in DENY_PATHS.get(repo, []):
            if rel == prefix or rel.startswith(prefix):
                return f"{rel} is off limits: {why}"
    return None


def change_gate(prop, cyc, agent):
    """Differential-check a change proposal, audit it, and land it. -> (status, detail, extra).

    status is 'accepted' | 'rejected' | 'disputed', matching the claim path so the ledger and the
    firehose report stay common code. Everything happens in one throwaway worktree at origin/main,
    which is also what gets committed and pushed: the agent's own working trees are never the thing
    that lands, so a stray edit it left behind cannot ride along in the commit.
    """
    repo = str(prop.get("repo") or "").strip()
    d = REPO_DIRS.get(repo)
    if not d:
        return "rejected", f"unknown repo {repo!r}, expected one of {sorted(REPO_DIRS)}", {}
    patch = str(prop.get("patch") or "")
    check = str(prop.get("check") or "")
    if not patch.strip():
        return "rejected", "change proposal carries no patch", {}
    if not check.strip():
        return "rejected", "change proposal carries no check. A fix you cannot check is not a fix", {}

    try:
        PATCHES.mkdir(parents=True, exist_ok=True)
        dst, n = PATCHES / f"c{cyc}.diff", 1
        while dst.exists() and dst.read_text() != patch:
            n += 1
            dst = PATCHES / f"c{cyc}-{n}.diff"
        dst.write_text(patch)
    except OSError as exc:
        warn(f"could not archive patch for cycle {cyc}: {exc}")

    r = _git(["fetch", "-q", "origin"], d)
    if r.returncode != 0:
        return "rejected", f"git fetch failed in {repo}: {_clip(r.stderr, 160)}", {}
    head = _git(["rev-parse", "origin/main"], d).stdout.strip()
    base = str(prop.get("base") or "").strip()
    drift = f" (proposal declared base {base[:12]}, landing on {head[:12]})" \
            if base and not head.startswith(base[:12]) else ""

    wt = STATE / f"gate-c{cyc}"
    shutil.rmtree(wt, ignore_errors=True)
    _git(["worktree", "prune"], d)
    r = _git(["worktree", "add", "-q", "--detach", str(wt), "origin/main"], d)
    if r.returncode != 0:
        return "rejected", f"could not make a worktree at origin/main: {_clip(r.stderr, 160)}", {}
    try:
        # leg A: the check must fail on the unmodified tree.
        okA, outA = run_check(check, wt, prop.get("expect"))
        if okA:
            return "rejected", (f"the check ALREADY PASSES at origin/main{drift}. Either this is "
                                f"done, or the check does not test the change [{outA}]"), {}

        pf = wt / ".loop-patch.diff"
        pf.write_text(patch if patch.endswith("\n") else patch + "\n")
        # --index: apply to the working tree AND stage it, in one step. The staged set is then
        # exactly what the patch touched, which is what makes the file list below trustworthy. With
        # a plain apply + `git add -A`, anything a check dropped in the tree while running gets
        # swept into the commit: the gate's own test landed a __pycache__/*.pyc that leg A had
        # created a moment earlier. Also what makes the deny check meaningful, since it can only
        # refuse paths it can see.
        r = _git(["apply", "--index", "--whitespace=nowarn", str(pf)], wt)
        pf.unlink(missing_ok=True)
        if r.returncode != 0:
            return "rejected", (f"patch does not apply to origin/main{drift}. It is stale, so redo it "
                                f"on a fresh worktree: {_clip(r.stderr, 200)}"), {}

        # From the INDEX, not the working tree. `git diff --name-only` lists modifications to
        # TRACKED files only, so a patch that adds a file read as "changed nothing" and an added
        # file was invisible to the deny check below. Caught by the gate's own test, not by a live
        # cycle.
        files = [f for f in _git(["diff", "--cached", "--name-only"], wt).stdout.splitlines()
                 if f.strip()]
        if not files:
            return "rejected", "the patch applied but changed nothing", {}
        stop = denied(repo, files)
        if stop:
            return "rejected", f"REFUSED: {stop}", {}
        bad = syntax_check(wt, files)
        if bad:
            return "rejected", "the change does not parse: " + "; ".join(bad), {}

        # leg B: the same check, same tree, now with the change in it.
        okB, outB = run_check(check, wt, prop.get("expect"))
        if not okB:
            return "rejected", f"the change does not make its own check pass: {outB}", {}

        detail = f"check fails at {head[:8]}, passes with the patch [{outB}]{drift}"
        say(f"✓ differential PASS  {len(files)} file(s): {', '.join(files[:6])}", 6, agent)

        objections = adversarial(prop, detail, agent, cyc, tree=wt)
        tails_killed = list(ORPHANED_TAILS)
        if objections:
            return "disputed", detail, {"objections": objections, "files": files,
                                        "killed_lens_tails": tails_killed}

        sha, why = land(prop, wt, files, head, cyc, agent)
        if not sha:
            return "rejected", f"verified but NOT landed: {why}", {"files": files, "unlanded": True,
                                                                  "killed_lens_tails": tails_killed}
        return "accepted", detail, {"files": files, "sha": sha,
                                    "killed_lens_tails": tails_killed}
    finally:
        _git(["worktree", "remove", "--force", str(wt)], d)
        _git(["worktree", "prune"], d)
        shutil.rmtree(wt, ignore_errors=True)


INTENT = Path(__file__).resolve().parents[1] / "audit" / "estate_intent.py"


def intent(*args):
    """Announce this cycle on the estate-intent ledger (services/audit), so a dev session about to
    merge into a repo this cycle may land in sees it. Advisory: a failure warns and the cycle goes on."""
    try:
        r = subprocess.run([sys.executable, str(INTENT), *args], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip()[:200])
        return r.stdout.strip()
    except Exception as e:
        warn(f"estate-intent {args[0]} failed; this cycle is invisible to other agents", e)
        return ""


def land(prop, wt, files, head, cyc, agent):
    """Commit the verified worktree and push it. -> (sha, None) or (None, reason).

    Pushes HEAD:main from the detached worktree rather than merging into the box's checkout: the
    checkout may hold the other agent's unpushed work, and this way the only thing that reaches
    origin is the patch that just passed the differential. The box picks it up on the next
    refresh_repos().
    """
    d = REPO_DIRS[str(prop.get("repo"))]
    subject = _clip(prop.get("subject") or prop.get("item") or "fix", 72)
    body = (f"{_clip(prop.get('why') or '', 600)}\n\n"
            f"Item: {_clip(prop.get('source') or 'unfiled', 200)}\n"
            f"Checked by the loop harness: the change's own check failed at {head[:12]} and passed "
            f"with this patch applied. Cycle {cyc}.\n")
    for cmd in (["add", "-A", "--"] + files,      # already staged by the gate; keeps this callable alone
                # Author = the estate AI account (global config); committer = this unit, from the
                # 50-moprox-agent drop-in's GIT_COMMITTER_NAME (services/audit).
                ["-c", "user.name=odinlake-ai", "-c", "user.email=agent@odinlake.net",
                 "commit", "-q", "-m", f"{subject}\n\n{body}\nAgent: loop@{agent}"]):
        r = _git(cmd, wt, timeout=300)
        if r.returncode != 0:
            err(f"land: `git {cmd[0]}` failed for cycle {cyc}, so the change is NOT on origin",
                RuntimeError(_clip(r.stderr or r.stdout, 200)))
            return None, f"git {cmd[0]}: {_clip(r.stderr or r.stdout, 160)}"
    # A cycle takes 10-20 min, and anyone pushing to main meanwhile made this push "rejected (fetch
    # first)" and threw the verified patch away (cycle 174, 2026-10-26). Rebase onto the new main and
    # retry, but ONLY while the newcomers touch none of our files: the differential proved the patch
    # against its own head, not against someone else's edit of the same file.
    for attempt in range(3):
        r = _git(["push", "-q", "origin", "HEAD:main"], wt, timeout=300)
        if r.returncode == 0:
            return _git(["rev-parse", "HEAD"], wt).stdout.strip()[:12], None
        why = r.stderr or r.stdout
        if "fetch first" not in why and "non-fast-forward" not in why or attempt == 2:
            break
        f = _git(["fetch", "-q", "origin", "main"], wt, timeout=300)
        theirs = set(_git(["diff", "--name-only", "HEAD~1", "FETCH_HEAD"], wt).stdout.split()) \
            if f.returncode == 0 else None
        mine = set(_git(["diff", "--name-only", "HEAD~1", "HEAD"], wt).stdout.split())
        if theirs is None or theirs & mine:
            why = (f"main moved and also changed {sorted(theirs & mine)[:3]}; not rebasing a patch "
                   f"verified against another version of those files") if theirs else f.stderr
            break
        rb = _git(["rebase", "-q", "FETCH_HEAD"], wt, timeout=300)
        if rb.returncode != 0:
            _git(["rebase", "--abort"], wt)
            why = rb.stderr or rb.stdout
            break
    err(f"land: `git push` failed for cycle {cyc}, so the change is NOT on origin",
        RuntimeError(_clip(why, 200)))
    return None, f"git push: {_clip(why, 160)}"


def promote(prop, evidence, agent):
    """Land a VERIFIED finding as a memory fact + journal line, then push.

    Deliberately the harness's job, not the agent's: the agent writes its proposal before it knows
    whether the claim survives, so anything it wrote itself would be a finding published on its own
    say-so. This runs only after the verifier passed.
    """
    slug = str(prop.get("novelty_key") or "").strip() or None
    body = str(prop.get("fact") or "").strip()
    if not slug or not body:
        warn(f"accepted claim has no slug/fact body — not promoted to memory ({_clip(prop.get('claim'), 60)})")
        return False
    scope = str(prop.get("scope") or "global")
    doc = (f"---\nname: {slug}\n"
           f"description: \"{_clip(prop.get('claim',''), 180)}\"\n"
           f"metadata:\n  node_type: memory\n  type: project\n  scope: {scope}\n"
           f"  salience: normal\n  agents: [{agent}]\n---\n\n{body}\n\n"
           f"**Verified {datetime.now().date().isoformat()}** by the loop harness — the claim's own "
           f"check was executed, not taken on assertion: `{_clip(evidence, 300)}`\n")
    (MEMORY / f"{slug}.md").write_text(doc)
    jline = {"ts": datetime.now().date().isoformat(), "agent": agent, "slug": slug,
             "action": "add", "scope": scope, "salience": "normal",
             "note": _clip(prop.get("claim", ""), 90)}
    jf = MEMORY / "journals" / f"{agent}.jsonl"
    jf.parent.mkdir(parents=True, exist_ok=True)
    with open(jf, "a") as fh:
        fh.write(json.dumps(jline) + "\n")
    for cmd in (["git", "add", f"{slug}.md", f"journals/{agent}.jsonl"],
                ["git", "commit", "-q", "-m", f"{agent}: {_clip(prop.get('claim',''), 72)}"],
                ["git", "pull", "-q", "--rebase", "origin", "main"],
                ["git", "push", "-q", "origin", "main"]):
        r = subprocess.run(cmd, cwd=str(MEMORY), capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            err(f"promote: `{' '.join(cmd[:2])}` failed for {slug} — fact is written but unpushed",
                RuntimeError(_clip(r.stderr or r.stdout, 200)))
            return False
    return True


CAPS = Path(__file__).resolve().parent / "capabilities.json"


# --- tool exercise ----------------------------------------------------------
# Operator, 2026-11-02: "I think loop agent ought to exercise all tools from time to time."
# Because thread-search was dead from 2026-07-06 to 2026-11-02 and nothing noticed: a tool that
# fails only when someone uses it looks healthy to every monitor, preflight() included, which asks
# only whether a server ANSWERS. So each cycle the agent is handed the few tools that have gone
# longest unused and asked to use them as a real user would, and the harness records the verdict.
EXERCISE_N = int(os.environ.get("LOOP_EXERCISE_N", 3))


def _mcp(url, body, sid=None, timeout=15):
    """One streamable-http JSON-RPC call -> (message, session id). SSE or plain JSON body."""
    import urllib.request
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if sid:
        h["Mcp-Session-Id"] = sid
    with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), h),
                                timeout=timeout) as r:
        text, sid = r.read().decode(), r.headers.get("Mcp-Session-Id") or sid
    for line in text.splitlines():
        if line.startswith("data:"):
            text = line[5:]
    return (json.loads(text) if text.strip() else {}), sid


def mcp_inventory(caps):
    """{mcp__<server>__<tool>: description} for every tool the declared servers expose NOW, plus a
    list of servers that could not be listed. Live rather than declared, so a tool added to a server
    joins the rotation the next cycle without anyone remembering to register it."""
    tools, bad = {}, []
    for srv, url in (caps.get("mcp") or {}).items():
        try:
            _, sid = _mcp(url, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                           "clientInfo": {"name": "loop-exercise", "version": "1"}}})
            _mcp(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
            msg, _ = _mcp(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid)
            for t in (msg.get("result") or {}).get("tools") or []:
                tools[f"mcp__{srv}__{t['name']}"] = (t.get("description") or "").strip().split("\n")[0][:160]
        except Exception as exc:
            bad.append(srv)
            err(f"exercise: could not list the tools of MCP {srv} at {url}, so they are out of "
                f"this cycle's rotation", exc)
    return tools, bad


def exercise_block(led, agent):
    """Pick the EXERCISE_N least-recently exercised tools and say how to exercise them.

    Never-exercised first, then oldest. Which tools must not be called for real (they write to the
    operator's mail, calendar or the issue board) is declared in capabilities.json `exercise.hold`;
    sandbox recipes for the ones that may are in `exercise.how`. The picks are stored as
    led["exercise_due"] so record_exercise() can tell an unreported tool from an exercised one."""
    try:
        caps = json.loads(CAPS.read_text())
    except Exception as exc:
        err(f"exercise: cannot read {CAPS}, so no tool is exercised this cycle", exc)
        return ""
    tools, bad = mcp_inventory(caps)
    if not tools:
        return ""
    ex = caps.get("exercise") or {}
    hold, how = ex.get("hold") or {}, ex.get("how") or {}
    seen = led.get("exercised") or {}
    due = sorted(tools, key=lambda t: (seen.get(t, {}).get("at", 0), t))[:EXERCISE_N]
    led["exercise_due"] = due
    (Path(STATE) / "exercise.json").unlink(missing_ok=True)     # a killed cycle's report is stale
    rows = []
    for t in due:
        last = seen.get(t)
        when = (f"last {datetime.fromtimestamp(last['at']).date()} "
                f"{'ok' if last.get('ok') else 'FAILED' if last.get('ok') is False else 'held'}"
                if last else "never exercised")
        if t in hold:
            rows.append(f"- {t} ({when}) HOLD, do not call it: {hold[t]}. Read its schema and "
                        f"description instead, and report ok=null with what you checked.")
        else:
            rows.append(f"- {t} ({when}): {tools[t]}" + (f"\n    how: {how[t]}" if t in how else ""))
    out = Path(STATE) / "exercise.json"
    return ("\n\nTOOL EXERCISE (before or alongside your increment; small, but not optional). "
            "Use each tool below the way a real agent in this estate would, with a realistic input, "
            "and judge the RESULT, not just that it returned: an error, a timeout, an empty or "
            "truncated answer to a question that has one, or output that contradicts its own "
            "description is a failure. A tool not on HOLD whose description says it writes, sends "
            "or deletes and has no `how` recipe: do not call it; report ok=null and say it needs a "
            "recipe in capabilities.json.\n" + "\n".join(rows)
            + (f"\n(Not listable this cycle: {', '.join(bad)}.)" if bad else "")
            + f"\nWrite {out} as a JSON list, one object per tool above: "
              '{"tool": "<exact name>", "ok": true|false|null, "note": "<what you did and saw, '
              'one or two sentences>"}. For each failure, also fix it or file it on the issue '
              "board (file_issue: owner=dev when you can name the fix, else owner=planner; never "
              "owner=operator); never work around a broken tool and say nothing.")


def record_exercise(led, cyc, agent):
    """Fold the agent's exercise report into the ledger; a failure goes out at err level.

    err() is what puts it in the journal and so in the incident queue, which is the whole point:
    the agent's tool output alone is where thread-search's crash sat unread for four months. A due
    tool the report does not mention is NOT stamped, so it stays at the head of the queue."""
    due = led.pop("exercise_due", None) or []
    f = Path(STATE) / "exercise.json"
    if not due:
        f.unlink(missing_ok=True)
        return
    try:
        rows = json.loads(f.read_text()) if f.exists() else []
        if not isinstance(rows, list):
            raise ValueError(f"expected a JSON list, got {type(rows).__name__}")
    except Exception as exc:
        err(f"exercise: cycle {cyc} wrote an unreadable {f}, so none of {', '.join(due)} counts "
            f"as exercised", exc)
        rows = []
    f.unlink(missing_ok=True)
    now = int(time.time())
    got = {r.get("tool"): r for r in rows if isinstance(r, dict)}
    seen = led.setdefault("exercised", {})
    for t in due:
        r = got.get(t)
        if r is None:
            warn(f"exercise: cycle {cyc} did not report on {t}; it stays due")
            continue
        ok, note = r.get("ok"), _clip(str(r.get("note") or ""), 400)
        seen[t] = {"at": now, "cycle": cyc, "ok": ok if ok in (True, False) else None, "note": note}
        if ok is False:
            err(f"exercise: {t} FAILED when used: {note}", RuntimeError("tool exercise failed"))
            notify.log(f"TOOL BROKEN: {t}\n{note}", agent, "tool-broken")
        else:
            say(f"  exercised {t}: {'ok' if ok else 'held/unsandboxed'}", 6, agent)


INCIDENTS_URL = os.environ.get("LOOP_INCIDENTS_URL",
                               "http://logview.lan:8016/api/incidents?window=7d&limit=8")


def _triaged(i):
    """" — triaged "noise" 4 h ago, recurred since", or "" for a row nobody has dispositioned.

    `acked_at` is journald's MICROSECOND epoch, like `first_seen`/`last_seen` and unlike
    `age_hours`; rendered as an age for the same reason those are. A verdict with an unreadable or
    future `acked_at` still shows — the verdict is the load-bearing part — just without the age.
    """
    v = str(i.get("ack_verdict") or "").strip()
    if not v:
        return ""
    try:
        h = (time.time() - float(i.get("acked_at")) / 1e6) / 3600.0
    except (TypeError, ValueError):
        h = -1.0
    when = "" if h < 0 else (f" {h:.0f} h ago" if h < 48 else f" {h / 24:.0f} d ago")
    return f' — triaged "{_clip(v, 24)}"{when}{", recurred since" if i.get("recurred_after_ack") else ""}'


def open_incidents():
    """The estate's open incident queue, as a prompt block. Empty string when there is nothing.

    The queue is a PULL surface and nothing was pulling: in 72 cycles the analyst called
    open_incidents() six times, and no timer, service or digest anywhere in the estate reads it at
    all. So detections landed in a room with nobody in it — the freshness checker's lane breaches
    and, since 2026-08-13, logscan's error-shaped-log findings. Injecting it makes the queue a
    standing input rather than something the agent has to remember to ask about, the same way the
    DEGRADED block turned capability gaps from invisible into unavoidable.

    Not fatal, and deliberately not a task list: the agent decides whether an incident is the best
    increment this cycle. It cannot ack them (that grant is withheld on purpose), so an incident it
    investigates stays open until a human closes it.

    The per-row `triaged` mark and the count in the closing sentence are the remedy named in
    moprox-memory/incident-block-drops-the-verdict (analyst c952, verified 2026-11-16). Until this,
    the block read six of the row's nineteen fields and then asserted "nobody has triaged them" —
    a sentence that was true when it landed on 2026-08-14 and stopped being true on 2026-10-28,
    when incident_triage.py started recording a verdict per key. Measured at cycle 1128: the
    top-ranked row of the five shown, claude-dev/lane-polar, had been acked `noise` 4.3 h earlier
    and is ranked 13 rather than 11 BECAUSE of that ack (logview's scorer adds 2 for
    `recurred_after_ack`, moprox-memory/incident-score-terms-and-the-lane-importance-gap), so the
    block was promoting a row on the strength of a disposition it then denied existed.

    An ack does not hold: these lanes re-breach hourly, which clears `acked` and sets
    `recurred_after_ack`. So the mark says "somebody already decided this, and it came back", which
    is the thing worth knowing before spending a cycle on it; `acked: true` with no recurrence is
    rendered as plain `triaged`.
    """
    import urllib.request
    try:
        with urllib.request.urlopen(INCIDENTS_URL, timeout=10) as r:
            d = json.loads(r.read().decode())
    except Exception as exc:
        # NOT "": that is what a clean estate returns, so a dead queue read used to be
        # indistinguishable from nothing-is-wrong. On 2026-08-28 six of twelve cycles took this
        # path (TimeoutError, 10s) while the fleet's monitoring stack was itself collapsing —
        # logscan.service failing, logview.service oom-killed — and every one of those cycles was
        # told, in effect, that the queue was clear. Say it in the prompt instead.
        err("open_incidents: could not read the incident queue — it is UNCHECKED this cycle", exc)
        return ("\n\nOPEN INCIDENTS — UNAVAILABLE this cycle. The queue could not be read "
                f"({type(exc).__name__}: {_clip(str(exc), 120)}), so this is NOT a statement that "
                "the estate is healthy — it is the absence of one. The reader that failed is part "
                "of the same monitoring stack the queue reports on, so a failure here is itself "
                "weak evidence something is wrong. Treat the queue as unknown, not empty.")
    rows = d.get("incidents") or []
    if not rows:
        return ""
    lines = []
    for i in rows:
        # age_hours, not last_seen: the API's raw field is journald's MICROSECOND epoch, which
        # renders as an 16-digit integer nobody can read at a glance.
        try:
            age = float(i.get("age_hours"))
            when = f", last {age:.0f} h ago" if age < 48 else f", last {age / 24:.0f} d ago"
        except (TypeError, ValueError):
            when = ""
        lines.append(f"- [{i.get('score', '?')}] {i.get('host', '?')}/{i.get('unit', '?')} "
                     f"({i.get('kind', '?')}) x{i.get('count', '?')}{when}{_triaged(i)}")
    n = sum(1 for i in rows if str(i.get("ack_verdict") or "").strip())
    who = ("none of them carries a verdict, so nobody has looked at any of these yet"
           if not n else
           f"{n} of {len(rows)} carry a verdict somebody already recorded — the rest nobody has "
           "looked at")
    return ("\n\nOPEN INCIDENTS (the estate's queue — unit failures, stale lanes, and services "
            "logging errors below err level; highest score first):\n" + "\n".join(lines)
            + f"\nThese are NOT assignments, and {who}. Investigating one is a "
              "legitimate increment; so is ignoring them for something better. You cannot "
              "acknowledge them, so say plainly in your closing line if one looks urgent.")


ISSUES_URL = os.environ.get("LOOP_ISSUES_URL", "http://logview.lan:8016/api/issues?status=open")


def open_issues():
    """The estate's curated work list, as a prompt block. Same pull-surface argument as incidents.

    mo.lan/issues is the one place in the estate where a human says "this is worth doing, here is
    who owns it and what the next step is". Two issues have ever been filed. That is not because
    there is no work. It is because filing was a thing someone had to remember to do, and reading
    it was too. Injecting it makes the list a standing input for the one agent whose whole job is
    to empty it.
    """
    import urllib.request
    try:
        with urllib.request.urlopen(ISSUES_URL, timeout=10) as r:
            rows = (json.loads(r.read().decode()) or {}).get("issues") or []
    except Exception as exc:
        err("open_issues: could not read the issue board, so it is UNCHECKED this cycle", exc)
        return ("\n\nOPEN ISSUES: UNAVAILABLE this cycle. The board could not be read "
                f"({type(exc).__name__}: {_clip(str(exc), 120)}). This is not a statement that the "
                "board is empty; treat it as unknown and work from your ledger instead.")
    if not rows:
        return ("\n\nOPEN ISSUES: none on the board. That is a real answer, not a missing one: "
                "the board was read and it is empty. Work from your ledger, from the incident "
                "queue, or from the findings block below.")
    out = []
    for i in rows:
        # The note is the latest event's, served whole, and opens with the verdict: take its head.
        by = f" (by {i.get('by')})" if i.get("by") else ""
        out.append(f"- [{i.get('id')}] owner={i.get('owner') or '?'} · {_clip(i.get('title'), 140)}"
                   + (f"\n    next: {_clip(i.get('next_step'), 200)}" if i.get("next_step") else "")
                   + (f"\n    {_clip(i.get('body'), 400)}" if i.get("body") else "")
                   + (f"\n    latest note{by}: {_clip(i.get('note'), 600)}" if i.get("note") else ""))
    return ("\n\nOPEN ISSUES (mo.lan/issues, filed by a human or an agent, and closed only "
            "deliberately):\n" + "\n".join(out)
            + "\nBody and note above are shown only in part (the first 400 and 600 characters); "
              "the note is the newer of the two, and get_issue(id) serves both in full, so read the "
              "whole issue before acting on it or updating it."
              "\nAn issue with owner=operator is NOT yours to close: it needs a decision, a "
              "credential or a hand on a physical device. You may still do the part of it "
              "that is code. Say which part you did and what remains."
              "\nWhen YOU file one (pass by=<your agent name>): owner=dev for a fix you understand "
              "in a repo or on a host you cannot reach (name the file and the change; the dev "
              "agent reaches webscout, mcp-google, logview and every unit); owner=planner, the "
              "default, for anything that needs judgement. Never owner=operator: only the planner "
              "files to him, and the board re-routes anything else to the planner.")


# --- the strike gate ---------------------------------------------------------
# Three bad cycles in a row halt the agent. Until 2026-11-16 that was a latch with two faults:
# nothing but a hand-edit of the ledger ended it, and EVERY timer wake-up repeated "HALTED" at err
# level, so one event became 35 errors a week in the operator's roundup while the agents sat dead
# for five days (2026-11-11..16; the cause, a RAM-backed /tmp filled with scratch, was external to
# every cycle that took a strike). Now: said ONCE, to the planner's queue rather than to him, and a
# single fresh cycle is tried every HALT_RETRY_H. A cause that has gone away ends the halt by
# itself; one that has not costs a cycle per interval and says nothing more.
HALT_RETRY_H = float(os.environ.get("LOOP_HALT_RETRY_H", 6))
ISSUES_WRITE = os.environ.get("LOOP_ISSUES_WRITE", "http://logview.lan:8016/api/issues")


def _iso(t):
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(float(t)))


def halt_gate(led, now):
    """-> "run" | "first" | "quiet" | "probe". Mutates `led` for first/probe; the caller saves."""
    if led.get("strikes", 0) < MAX_STRIKES:
        return "run"
    if not led.get("halted_at"):
        led["halted_at"] = now
        return "first"
    if now - float(led["halted_at"]) < HALT_RETRY_H * 3600:
        return "quiet"
    # The probe must leave a ledger that is STILL halted, because the caller saves it before the
    # agent runs and a probe killed outright (oom-kill, 5 times 2026-10-24..11-11) never reaches
    # the strike path. Demoting strikes to MAX_STRIKES-1 with a stale stamp made every later wake
    # a bare "run": with every probe killed, 13 of 15 wakes over 3 days launched a cycle on
    # loop@burndown's installed 5-wake grid (45 of 51 on the analyst's hourly one; analyst c969).
    # So: strikes stays at the threshold and the stamp moves to now. A killed probe waits a full
    # interval again; a bad one re-stamps (see take_strike); a clean one pops halted_at and
    # zeroes strikes.
    led["strikes"] = MAX_STRIKES
    led["halted_at"] = now
    led["inflight"] = None                        # fresh: never the cycle that got it halted
    return "probe"


def take_strike(led, now=None):
    """A bad cycle. While halted (a failed probe) strikes is already at MAX_STRIKES, where
    halt_gate left it: adding one more made the counter read "strike 4/3" in the firehose and the
    digest. The gate only tests >= MAX_STRIKES, so this changes what is said, not what is done."""
    if led.get("halted_at"):
        led["halted_at"] = time.time() if now is None else now   # failed probe: a full interval again
    else:
        led["strikes"] = led.get("strikes", 0) + 1


def _halt_issue(agent, led, note=""):
    """File (led given) or annotate the halt on the planner's queue. Returns True if it landed."""
    import urllib.request
    unit = f"claude-loop/loop@{agent}.service"
    try:
        if led is None:
            with urllib.request.urlopen(ISSUES_URL, timeout=10) as r:
                hit = [i for i in json.loads(r.read().decode()).get("issues") or []
                       if i.get("incident") == unit and i.get("by") == "loop"]
            if not hit:
                return True
            body = {"id": hit[0]["id"], "note": note, "by": "loop"}
        else:
            body = {"title": f"loop@{agent} halted after {led.get('strikes')} bad cycles in a row: "
                             "find what made them fail",
                    "body": f"Halted at {_iso(led['halted_at'])}, at cycle {led.get('cycle')}. "
                            f"Last unfinished work: {led.get('inflight') or 'none'}.\n"
                            f"It tries one fresh cycle every {HALT_RETRY_H:g}h and ends the halt "
                            "itself if that cycle runs clean, so this is about the CAUSE: read "
                            f"`journalctl -u loop@{agent}` on claude-loop for the three cycles "
                            "before the halt, and check the host (memory, /tmp, credentials).",
                    "owner": "planner", "urgent": True, "incident": unit, "by": "loop"}
        req = urllib.request.Request(ISSUES_WRITE, json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            out = json.loads(r.read().decode())
        if out.get("error"):
            raise RuntimeError(out["error"])
        return True
    except Exception as exc:
        err(f"loop[{agent}]: could not write the halt to the issue board", exc)
        return False


def report_halt(led, agent):
    msg = (f"HALTED after {led['strikes']} consecutive bad cycles. One fresh cycle is tried every "
           f"{HALT_RETRY_H:g}h; this is reported once.")
    say(msg, 3, agent)
    if not _halt_issue(agent, led):
        notify.send(msg, agent)                   # the board is down: the firehose is the fallback


def recent_findings(led, n=30):
    """Measured defects the analyst has published, minus the ones this agent already answered.

    A what's-new feed, not a backlog: the newest `n` unanswered rows of the journal's last 200,
    newest last. Nothing here has an age, a priority or a rotation, so a finding that drops off the
    bottom as newer ones land does not come back (decided 2026-12-06, i-20261206-071101: inflow is
    over three times what this channel answers, so no selection rule brings them all back). The
    backlog is the issue board, and the block says so: a finding that needs action must carry an
    issue. The journal is the index, one line per fact.

    Filtered against this agent's own ledger so a landed fix stops being offered as work. The count
    of what was filtered is printed rather than dropped silently, because "nothing left to do" and
    "everything is hidden" must not look the same.
    """
    jf = MEMORY / "journals" / "analyst.jsonl"
    try:
        every = jf.read_text().splitlines()
    except OSError as exc:
        err(f"recent_findings: cannot read {jf}, so the findings are UNREADABLE this cycle", exc)
        return ""
    lines = every[-200:]
    older = len(every) - len(lines)
    done = set()
    for e in (led.get("accepted") or []) + (led.get("tried") or []):
        s = str(e.get("source") or "")
        if s.startswith("memory:"):
            done.add(s.split(":", 1)[1].strip())
    rows, hidden = [], 0
    skips = Skips("parsing analyst.jsonl")
    for ln in lines:
        try:
            e = json.loads(ln)
        except Exception as exc:
            skips.add(exc); continue
        # `fact` is read as `slug`, as reconcile.canon() does (PROTOCOL.md documents the drift as
        # self-healed), so the two readers of one row agree (i-20261206-090926).
        slug = e.get("slug") or e.get("fact")
        if not slug or not isinstance(slug, str):
            # Off-protocol row (PROTOCOL.md prescribes `slug`). Counted, never dropped bare: one
            # such row made the header's counts sum to 199 of 200 (i-20261206-081130).
            skips.add(ValueError("journal row has no slug")); continue
        if slug in done:
            hidden += 1; continue
        rows.append(f"- {e.get('ts')} {slug}: {_clip(e.get('note'), 150)}")
    skips.report(total=len(lines))
    if not rows:
        return ""
    tail = rows[-n:]
    head = (f"\n\nRECENT FINDINGS (moprox-memory, newest last): the newest {len(tail)} of "
            f"{len(rows)} unanswered in the journal's last {len(lines)} rows; {hidden} answered by "
            f"you and hidden; "
            + (f"{skips.n} unusable (unparseable or no slug) and skipped; " if skips.n else "")
            + (f"{older} older rows not read" if older else "the journal has no older rows")
            + ".\n")
    return (head + "\n".join(tail)
            + "\nThis is a feed, not a queue: a finding drops off the bottom as newer ones land "
              "and does not return. If one needs action that you are not taking this cycle and it "
              "has no issue on the board, file one (owner=dev or owner=planner) or it is lost."
              "\nEach is a full fact at moprox-memory/<slug>.md. READ THE FILE before acting on "
              "the one-line note, which is a label, not the finding. Many are measurements with no "
              "defect to fix, some name a defect the operator must decide about, and some are "
              "already fixed and not yet recorded as such. Establishing which of those a finding "
              "is, and saying so, is a legitimate increment.")


CREDS_CHECK = Path(__file__).resolve().parents[1] / "sessions/creds-check.py"


def creds_expired():
    """True only when the OAuth refresh token is POSITIVELY known to be dead. -> (bool, human).

    FAIL OPEN, borrowed wholesale from creds-check.py along with its function: an unreadable file,
    an unexpected shape or a missing timestamp all mean "unknown", and unknown must never be the
    reason a cycle does not run.

    This exists because of the 2026-09-04 outage. The refresh token hit its four-week ceiling, every
    spawn came back "Failed to authenticate", and the harness counted each one as a BAD CYCLE. Three
    strikes later both agents were HALTED, which is a latch: it blocks before anything runs, so it
    cannot clear itself even once the credentials are healthy again. The box was dead for 38 hours
    and needed a human to edit two ledgers to come back.

    A cycle that cannot START is not a cycle that ran badly. This is the same class as the STOP flag
    and the budget gate: say so, exit 0, take no strike, and resume by itself the moment the
    environment is fixed.
    """
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("creds_check", CREDS_CHECK)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        exp = m.refresh_expiry_ms()
    except Exception as exc:
        warn(f"creds_expired: could not run the credential check ({exc}) — proceeding, since an "
             f"unknown credential state must not stop a cycle")
        return False, ""
    if exp is None:
        return False, ""
    days, when = m.describe(exp)
    if days > 0:
        return False, ""
    return True, f"refresh token expired {when} ({-days:.1f} days ago)"


def creds_skip(led, why, agent):
    """Report a credential failure as a SKIP and return main()'s exit code (always 0).

    Shared by the two detectors — creds_expired() before the spawn, AUTH_DEAD after it — because
    they are the same event seen from two sides, and the operator should hear it once either way.
    """
    msg = (f"{why} — skipping. No strike taken; cycles resume by themselves once the credentials "
           f"are refreshed.")
    say(msg, 4, agent)
    # Once per 12 h, not once per tick. The analyst wakes hourly, so an unrated notify would have
    # posted this 38 times during the outage it was written for, and a channel that repeats itself
    # is a channel nobody reads.
    last = float(led.get("creds_warned_at") or 0)
    if time.time() - last > 12 * 3600:
        led["creds_warned_at"] = time.time()
        save_ledger(led)
        err(f"loop[{agent}]: {msg}", RuntimeError("loop credentials unusable"))
        notify.log(msg, agent, "creds")
    return 0


def preflight():
    """Check declared capabilities against reality. Returns a list of human-readable failures.

    The agent cannot notice a tool it was never given — absence has no symptom from the inside. So
    the intent is declared in capabilities.json and checked from the outside, every cycle. An MCP
    server counts as reachable if it answers AT ALL: a streamable-http endpoint returns 406 to a
    bare GET, and 403 is what a Squid block looks like, so any HTTP status means the path is open
    and only a connection error is a real failure.
    """
    import urllib.request, urllib.error
    try:
        caps = json.loads(CAPS.read_text())
    except Exception as exc:
        err(f"preflight: cannot read {CAPS} — capabilities are unchecked this cycle", exc)
        return []

    bad = []
    try:
        registered = set(json.loads((HOME / ".claude.json").read_text()).get("mcpServers", {}))
    except Exception as exc:
        err("preflight: cannot read ~/.claude.json — MCP registration is unchecked", exc)
        registered = None

    for name, url in (caps.get("mcp") or {}).items():
        if registered is not None and name not in registered:
            bad.append(f"MCP {name}: declared but NOT REGISTERED in ~/.claude.json")
            continue
        try:
            urllib.request.urlopen(url, timeout=6)
        except urllib.error.HTTPError:
            pass                                    # any status means we reached it
        except Exception as exc:
            bad.append(f"MCP {name}: unreachable at {url} ({type(exc).__name__})")

    for raw in (caps.get("paths") or []):
        if not Path(raw.replace("~", str(HOME), 1)).exists():
            bad.append(f"path {raw}: declared as a lane but does not exist")

    for raw in (caps.get("creds") or []):
        f = Path(raw.replace("~", str(HOME), 1))
        if not f.exists() or f.stat().st_size == 0:
            bad.append(f"credential {raw}: missing or empty")

    return bad


def collect_proposals():
    PROPOSALS.mkdir(parents=True, exist_ok=True)
    out = []
    # The pre-split shared directory. An agent running on instructions older than the 2026-09-04
    # state split writes here, and a proposal dropped in a directory nobody reads is a whole cycle
    # of work that vanishes without a symptom. Swept for as long as it keeps catching anything.
    legacy = ROOT / "proposals"
    if legacy.exists() and legacy != PROPOSALS:
        for f in sorted(legacy.glob("*.json")):
            warn(f"proposal at the pre-split path {f} — its instructions are stale. Collected it "
                 f"anyway; the current path is {PROPOSALS}")
            f.replace(PROPOSALS / f.name)
    for f in sorted(PROPOSALS.glob("*.json")):
        try:
            out.append((f, json.loads(f.read_text())))
        except Exception as exc:
            bad = f.with_suffix(".bad")
            f.rename(bad)
            err(f"proposal {f.name} is not valid JSON, kept at {bad.name}", exc)
    return out


REPOS = tuple(f"projects/{name}" for name in REPO_DIRS)   # same three, as HOME-relative paths


def refresh_repos():
    """Bring the agent's repos to origin before the cycle reads its own instructions from them.

    There is no pull timer on this box, so for a while the harness and the agent's CLAUDE.md only
    changed when a human happened to pull by hand — a cycle could run against week-old instructions
    and nothing would say so. Doing it here rather than on a timer ties the refresh to the moment it
    matters and removes the race with a cycle already in flight.

    --rebase, never reset --hard: the agent legitimately commits and pushes to these trees, and
    discarding an unpushed finding to save a pull would be worse than running slightly stale.
    """
    for rel in REPOS:
        d = HOME / rel
        if not (d / ".git").exists():
            continue
        try:
            r = subprocess.run(["git", "pull", "-q", "--rebase"], cwd=str(d),
                               capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired as exc:
            # run() has already killed git, and a rebase it had begun is left for the next pull to
            # report. A hung pull costs this repo's freshness, not the cycle: uncaught, it took the
            # whole 20:30 burndown wake with it on 2026-12-13 (i-20261213-204552).
            err(f"refresh: `git pull --rebase` timed out after {exc.timeout:.0f} s in {rel} — "
                "this cycle runs on a stale tree", exc)
            continue
        if r.returncode != 0:
            err(f"refresh: `git pull --rebase` failed in {rel} — this cycle runs on a stale tree",
                RuntimeError(_clip(r.stderr or r.stdout, 200)))


_CYC_RE = r"(?:cycle[- ]|\bc)(\d{1,4})\b"
_CYC_NC = r"(?:[Cc]ycle[- ]|\b[Cc])\d{1,4}\b"          # same thing, no capture, case-explicit
_CYC_ALL = re.compile(r"(?:[Cc]ycle[- ]|\b[Cc])(\d{1,4})\b")
# A citation may CHAIN several cycles — "the cycle-592 and cycle-593 objections", "LEG2 of
# c592/c593". The negative lookahead below forbids an intervening cycle reference, so before this
# pattern existed only the LAST cycle of a chain was ever read as answered (measured cycle 597:
# "cycle-592 and cycle-593 objections are UPHELD" retired [593] alone).
_CYC_CHAIN = _CYC_NC + r"(?:[\s,;/&+]{0,4}(?:and|or)?[\s,;/&+]{0,4}" + _CYC_NC + r")*"
# An ANSWER names the cycle next to the word "objection" — "the cycle-580 [check] objection is
# UPHELD", "Both cycle-540 objections are UPHELD". A bare cycle number is a CITATION and must not
# close anything: claims cite earlier cycles constantly ("since c538 established wattbike.py writes
# no log"), and on the live ledger 4 of the 14 bare-number pairings were citations of that kind.
_ANSWER_RE = [re.compile(a, re.S | re.I) for a in (
    _CYC_CHAIN + r"(?:(?!" + _CYC_NC + r").){0,40}?objection",
    r"objection(?:(?!" + _CYC_NC + r").){0,40}?" + _CYC_CHAIN,
)]
# A dispute can also be closed by SUPERSESSION rather than rebuttal: showing the whole question
# unidentifiable, so the objection has no subject left. That answer never contains the word
# "objection" and so was invisible to the rule — c595 disposed of c592/c593 with "LEG2 of c592/c593
# is therefore UNIDENTIFIED", both stayed in `disputed`, and the digest went on offering them as
# open work while c595's published fact said "do not re-derive it and do not refine it".
# Two guards keep this from eating prose ABOUT disputes, which is the failure mode _ANSWER_WINDOW
# exists for: the verb must be one of four dispositions, and it must be UPPERCASE — the analyst's
# own idiom for a verdict ("is WITHDRAWN", "is therefore UNIDENTIFIED"). Lower-case discussion of
# the same words does not close anything. Case-sensitive compile, and scanned over the WHOLE claim,
# because a supersession is argued mid-claim, not in the opening clause (c595: char 329).
# The third guard is the gap: it may not cross a sentence end. Without it c363's "...WITHDRAWN. But
# that gap is untestable by c359" reads as c363 answering c359 — the verb belongs to another
# subject entirely. Inert on the live ledger (c359 is not disputed), but it is the same adjacency
# failure that cost _ANSWER_WINDOW its first cut, and a verdict and its subject share a clause.
#
# VOID is the fourth verb because the vocabulary is the analyst's and it drifted. c635 — accepted and
# published — opens "Both cycle-634 objections are CONCEDED" and then rules "the three-cycle cadence
# sub-argument they sit inside (c632/c633/c634) is VOID". The opening clause retired c634 through the
# objection-adjacency path; the supersession of c632 and c633 matched no verb, so both were still on
# display as open work 15 cycles later, against a published fact saying the question they belong to
# does not exist. Adding VOID changes the reading of exactly ONE claim on the whole ledger (c635:
# {634} -> {632,633,634}) — measured over accepted/disputed/resolved/tried at cycle 650 — and a scan
# for other all-caps tokens sitting a clause away from an unanswered disputed cycle turns up only
# "cycle 584 was then DISPUTED" and "STILL matches c584", both prose about disputes, both correctly
# ignored. So the verb list is a closed vocabulary that needs auditing when the idiom moves, not a
# general rule: widen it only against a measured delta.
_SUP_GAP = r"(?:(?!" + _CYC_NC + r")[^.!?\n]){0,40}?"
_SUP_VERB = r"(?:WITHDRAWN|SUPERSEDED|UNIDENTIFIED|VOID)"
_SUPERSEDE_RE = [re.compile(a, re.S) for a in (
    _CYC_CHAIN + _SUP_GAP + _SUP_VERB,
    _SUP_VERB + _SUP_GAP + _CYC_CHAIN,
)]
# ...and adjacency alone is not enough either, because a claim ABOUT this machinery discusses
# objections in prose. Cycle 586's own claim contains "would have closed c584, whose objection
# nothing has answered" — seven characters of separation — so the adjacency rule reads it as an
# answer to c584, the one dispute that sentence exists to say is unanswered. The answering idiom is
# always the claim's opening clause ("The cycle-580 [check] objection is UPHELD and ..."), so only
# the opening is scanned. On the live 587 ledger every window in 120..400 gives the same answer:
# all 10 confirmed answers matched, the c584 citation at char ~2600 dropped.
_ANSWER_WINDOW = 240


def death_defect(cyc, o):
    """The defect a dead lens's ARCHIVED REPLY carries, or "" if it carries none.

    A lens-death objection is synthetic: the harness wrote it because the skeptic produced no
    parseable verdict. But for seven of the deaths on the live archive (2026-12) the reply is on
    disk and does parse now — a delivered refutation lost to a verdict missing its last character
    (five) or carrying bare quotes inside its defect (two, c681-claim and c1007-claim). So "this lens
    died" and "nobody refuted this claim" are NOT the same statement, and every rule that treats a
    death as an un-audited claim has to ask this question first. `ledger_digest.objection` asks it
    to rewrite the notice; `retire_answered` asks it to refuse to close a real refutation. Both read
    `refuted` and the skeptic's own sentence; neither invents either.
    """
    name = o.split("]", 1)[0].lstrip("[") if o.startswith("[") else ""
    if not o.startswith(f"[{name}] LENS DID NOT COMPLETE"):
        return ""
    try:
        v = _verdict((OBJECTIONS / f"c{cyc}-{name}-reply.txt").read_text())
    except (OSError, LensFailed):
        return ""
    defect = str((v or {}).get("defect", "")).strip()
    return defect if v and v.get("refuted") and defect else ""


def unaudited(e):
    """True if NO skeptic ever named a defect in `e` — every objection is an unrecovered death.

    The harness's own advice for such an entry is "re-propose it unchanged", which is why this is a
    distinct category rather than a flavour of refutation: the claim was never tested, so the
    correct next move is the same claim again, and a verbatim re-proposal is exactly what the prose
    rule in `answered_cycles` cannot read (see `_VERIFY_EQ` below). One recovered objection is
    enough to disqualify: c601's [check] reply parses to a refutation even though its [claim] lens
    also died, so c601 IS audited and must not be closed as if it were not.
    """
    objs = e.get("objections") or []
    return (bool(objs) and all("LENS DID NOT COMPLETE" in o for o in objs)
            and not any(death_defect(e.get("cycle"), o) for o in objs))


# A dispute whose every objection is an unrecovered lens death can never be retired by prose,
# because the harness's advice for it defeats the prose rule by construction: a claim re-proposed
# UNCHANGED names no cycle beside the word "objection" and carries no disposition verb — c564's
# claim IS c563's claim, byte for byte. Measured at cycle 666: 7 such entries, c563 and c660 each
# re-proposed and ACCEPTED (c564, c661) and neither retired, 103 and 6 cycles on, over 206
# idempotent re-runs. Adding a verb cannot help (c650's problem, not this one) — the answering claim
# says nothing about the dispute at all.
#
# So key on the VERIFIER instead, which the ledger stores on both sides. Over all 304
# (dead dispute x later accepted) pairs on that ledger exactly 2 share a byte-identical `verify`
# (c563->c564, c660->c661, both accepted and published) and the next-best non-identical similarity
# is 0.1094, so equality is the whole separation and no ratio threshold is needed. Byte equality
# also cannot fire on a re-proposal that CHANGED its check (c549 says in its own text that it
# re-proposed c548 "on a corrected check, NOT unchanged") — that case stays open, by design, because
# a changed check is a changed claim and the skeptics never saw either.
_VERIFY_EQ = "verifier byte-identical to a later accepted claim"


def answered_cycles(text):
    """The cycle numbers `text` answers an objection OF, as opposed to merely cites.

    Two idioms, two scopes: a rebuttal ("the cycle-580 objection is UPHELD") is the claim's opening
    clause and is read only there; a supersession ("LEG2 of c592/c593 is UNIDENTIFIED") is argued
    wherever the argument lands and is read over the whole claim, at the price of demanding an
    uppercase disposition verb. Every cycle number inside a match counts, so a chained citation
    retires all of the cycles it names.
    """
    t, out = text or "", set()
    for rxs, scope in ((_ANSWER_RE, t[:_ANSWER_WINDOW]), (_SUPERSEDE_RE, t)):
        for rx in rxs:
            for m in rx.finditer(scope):
                out |= {int(g) for g in _CYC_ALL.findall(m.group(0))}
    return out


def retire_answered(led, cyc):
    """Close every dispute some LATER accepted claim answered, reopen the ones wrongly closed.

    Returns (closed, reopened) cycle lists. Two rules: the PROSE one below (`answered_cycles`), and
    `_VERIFY_EQ` for the one class of dispute prose cannot reach — an entry no skeptic ever audited,
    re-proposed unchanged and then accepted. See `answers()`.

    `led["disputed"]` had no removal path at all: an entry left only by ageing off the 50-slot ring.
    So an objection that was answered, verified and published came back in the next prompt as open
    work — while the accepted answer sat in the one digest section with no length bound and was the
    first thing the byte slice destroyed. Measured at cycle 585: 13 of the 50 disputed entries were
    already answered by a later accepted claim, 3 of the 6 on display were, and ONE objection
    (c580 [check]) had been answered four times — cycles 581, 582 and 583 each published a separate
    moprox-memory fact for the same two prongs, and 584 was disputed for restating them.

    The first cut of this (8effd77d) scanned only `cyc`'s OWN accepted claims, which closes nothing
    that is already in the backlog: c581/c582/c583 ran before the code existed and no future claim
    will name c513..c580 again, so all 14 would have aged off the ring still being offered as open
    work. It never fired even once — the cycle that landed it was running the pre-fix interpreter,
    and `resolved` was still absent from the ledger at c586. So the scan is retroactive: every
    disputed entry against every accepted claim newer than it. Idempotent, and it backfills itself.

    A disputed claim is published nowhere, so this moves rather than deletes: the entry goes to
    `led["resolved"]` with the answering cycle recorded, and the digest shows it as one line.

    And the move is reversible, because the first two cuts of the rule both mis-filed live entries
    and neither could take them back. At the end of cycle 586 the bare-number version closed c513,
    c538, c579 and c584 off cycle 586's own claim — a claim written to enumerate those four as the
    rule's false positives, which it did by printing the strings `c513<-c515` .. `c584<-c585`. The
    descriptions of the bug were eaten by the bug, and because this function reads only
    `led["disputed"]`, the fix that landed in the same cycle left them closed for ever. So each call
    now re-derives every `resolved` entry too. Only POSITIVE disconfirmation reopens: the recorded
    answerer must still be in `accepted` and must no longer qualify. An answerer that has aged off
    the 200-slot ring is unprovable either way and the entry stays closed.
    """
    named = {a.get("cycle"): answered_cycles(a.get("claim") or a.get("item") or "")
             for a in (led.get("accepted") or []) if isinstance(a.get("cycle"), int)}
    veq = {}
    for a in led.get("accepted") or []:
        v = a.get("verify")
        if isinstance(a.get("cycle"), int) and isinstance(v, str) and v.strip():
            veq.setdefault(v, set()).add(a["cycle"])

    def answers(a, e):
        """HOW accepted cycle `a` answers disputed entry `e` — "prose", `_VERIFY_EQ`, or "" for not.

        One predicate for both directions, because the reopen pass re-derives every closure and a
        rule it cannot see is a rule that unfiles its own work on the next call. It returns the
        mechanism rather than a bool because a verifier-equality closure is the one kind whose
        answering claim never mentions the dispute, so the digest has to say so.
        """
        c = e.get("cycle")
        if c in named.get(a, ()):
            return "prose"
        v = e.get("verify")
        if isinstance(v, str) and v.strip() and a in veq.get(v, ()) and unaudited(e):
            return _VERIFY_EQ
        return ""

    still, reopened = [], []
    for e in led.get("resolved") or []:
        by, c = e.get("answered_by"), e.get("cycle")
        how = answers(by, e) if by in named else None
        if by in named and not how and not any(a > c and answers(a, e) for a in named):
            reopened.append({k: v for k, v in e.items() if k not in ("answered_by", "how")})
        elif how == _VERIFY_EQ:
            still.append(dict(e, how=how))
        else:
            still.append({k: v for k, v in e.items() if k != "how"} if how else e)
    if reopened:
        led["resolved"] = still
        led["disputed"] = sorted((led.get("disputed") or []) + reopened,
                                 key=lambda e: e.get("cycle") or 0)
    keep, moved = [], []
    for e in led.get("disputed") or []:
        c = e.get("cycle")
        by = sorted(a for a in named if a > c and answers(a, e)) if isinstance(c, int) else []
        if by:
            moved.append(dict(e, answered_by=by[0], **({"how": _VERIFY_EQ}
                                                       if answers(by[0], e) == _VERIFY_EQ else {})))
        else:
            keep.append(e)
    if moved:
        led["disputed"] = keep
        led["resolved"] = (led.get("resolved") or []) + moved
    return [e.get("cycle") for e in moved], [e.get("cycle") for e in reopened]


def _answer_chain(a, res, acc, answerers, limit=12):
    """Shortest forward path from disputed cycle `a` to a dispute some later claim CLOSED.

    Returns (path, answered_by) where `path` ends at the closed cycle, or (None, None). Breadth
    first, so the annotation names the nearest terminus; a terminus whose answerer is ACCEPTED
    wins over a nearer one that is not, because that is the only kind the reader can go and read.
    """
    first, seen, frontier = (None, None), {a}, [(a, ())]
    for _ in range(limit):
        nxt = []
        for node, path in frontier:
            for b in answerers.get(node, ()):
                if b in seen:
                    continue
                seen.add(b)
                if b in res:
                    if res[b] in acc:
                        return path + (b,), res[b]
                    first = first[0] and first or (path + (b,), res[b])
                else:
                    nxt.append((b, path + (b,)))
        if not nxt:
            break
        frontier = nxt
    return first


def answered_elsewhere(led):
    """{dispute cycle: ["c612 (itself disputed, …)"]} — answers the retirement rule cannot act on.

    `retire_answered` is ONE HOP: it closes a dispute only when a claim in `accepted` names it. An
    answer that was itself disputed is invisible to it — and stays invisible after that answer's own
    objection has been answered and accepted. c610's objection was answered at c612; c612 was
    disputed on the provenance of its evidence, not on its figure; c615 answered c612 and WAS
    accepted; and c610 was still handed to cycle 616 as open work, which is precisely the harm
    8effd77d/5b299a9c were built to stop, recurring in a shape they do not cover.

    Measured on the analyst ledger at cycle 616: 30 of the 48 disputed entries had been answered by
    a later claim and the rule had closed NONE of them (no accepted claim names any of the 30); 9
    sat in a complete two-link chain ending in an accepted claim — c513←c514←c515, c535←c536←c537,
    c539←c540←c541, c544←c545←c546, c556←c557←c558, c569←c571←c572, c579←c580←c581, c603←c604←c605,
    c610←c612←c615 — and 2 of the 6 disputes on display (c603, c610) were in it.

    This ANNOTATES rather than retires, deliberately. Closing a two-link chain automatically would
    be unsound: the objection against the intermediate may have destroyed the very leg that answered
    the earlier dispute, and only reading that objection tells you which. The defect being repaired
    is a dispute that reads as untouched when a cycle has already spent itself on it, not a dispute
    that is open.

    The annotation itself was one hop too (cycle 650 named this as a separate, unfixed defect): a
    direct answerer that was still disputed read "itself still disputed", a dead end, even when the
    chain BEYOND it ended in an accepted claim. So the walk is transitive — annotation only, nothing
    is retired by it. Measured on the live ledger at cycle 655: 22 of 46 disputed entries read as
    dead ends under the one-hop annotation and 13 of those 22 reach an accepted terminus, including
    3 of the 6 the digest actually displays: c630←c631←c632←c635, c646←c647←c648←c649, and c645 at
    four hops. The reading of the other 33 annotated entries is unchanged and none loses a terminus.
    """
    acc = {a.get("cycle") for a in (led.get("accepted") or [])}
    res = {e.get("cycle"): e.get("answered_by") for e in (led.get("resolved") or [])}
    later = sorted((e.get("cycle"), answered_cycles(e.get("claim") or e.get("item") or ""))
                   for src in ("disputed", "resolved") for e in (led.get(src) or [])
                   if isinstance(e.get("cycle"), int))
    answerers = {}
    for a, named in later:
        for c in named:
            if a > c:
                answerers.setdefault(c, []).append(a)
    out = {}
    for e in led.get("disputed") or []:
        c = e.get("cycle")
        for a, named in later:
            if isinstance(c, int) and a > c and c in named:
                by, hops = res.get(a), ""
                if not by:
                    path, by = _answer_chain(a, res, acc, answerers)
                    hops = "".join(f" → c{x}" for x in (path or ()))
                where = ("itself still disputed" if not by else
                         f"itself disputed{hops}, then answered by c{by}"
                         f"{' — ACCEPTED, read its fact' if by in acc else ', also unaccepted'}")
                out.setdefault(c, []).append(f"c{a} ({where})")
    return out


def retire_and_say(led, cyc, agent):
    """`retire_answered` plus its two log lines, because it is now called twice a cycle."""
    closed, reopened = retire_answered(led, cyc)
    if closed:
        say(f"  → closed {len(closed)} answered dispute(s): "
            + ", ".join(f"c{c}" for c in closed), 6, agent)
    if reopened:
        say(f"  → reopened {len(reopened)} wrongly-closed dispute(s): "
            + ", ".join(f"c{c}" for c in reopened), 4, agent)
    return closed, reopened


def ledger_digest(led, budget=26000):
    """The prompt's view of the ledger — clipped per section, not by one slice off the top.

    This used to be `json.dumps({...five keys...}, indent=1)[:7000]`. By cycle 49 the ledger was
    188 kB and `disputed` began at char 100602, so the agent was told "your objections come back in
    your ledger" while receiving none of them, and saw only the first 6 of 32 accepted claims.
    Cycles 47 and 48 both answered the same cycle-46 objection as a result.

    Accepted claims are deliberately the shortest: they are published, so their full text is in
    moprox-memory. Disputed claims are not published anywhere, so this is the agent's only copy.
    """
    def objection(cyc, o, olen):
        """Prefer the verbatim archive on disk over the ledger's bounded copy.

        Objections raised before the archive existed are in the ledger cut at 300 chars; the full
        text was recovered from the refuters' own transcripts and written to OBJECTIONS, so this
        lookup is what makes that repair visible. Only substitutes when the archived text really is
        the same objection, extended.

        A lens-death objection gets one further step. Its text says the claim "was not audited on
        this lens ... re-propose it unchanged", and for every death whose reply survives on disk that
        is the opposite of the truth: all seven archived replies (2026-12) are delivered refutations,
        `{"refuted": true}` with a named defect. Five (c440-check, c550-claim, c571-claim,
        c601-check, c602-claim) were lost to a verdict missing its last character or two, and two
        (c681-claim, c1007-claim) to bare quotes inside the defect. _closures/d423a221 and
        _requoted made those shapes
        parse, but only for deaths captured AFTER they landed — the ones already in the archive keep
        their synthetic text and keep instructing the agent to re-propose a claim a skeptic had in
        fact refuted. So re-run _verdict over the reply here: the recovery is retroactive, it costs
        one read per death, and it needs no rewrite of the ledger. Nothing is invented — the defect
        shown is the skeptic's own sentence and `refuted` is read, never assumed. A reply that still
        does not parse, or that carries `refuted: false`, leaves the death notice exactly as it was.
        """
        name = o.split("]", 1)[0].lstrip("[") if o.startswith("[") else ""
        defect = death_defect(cyc, o)   # shared with retire_answered, which must refuse to close
        if defect:                      # a dispute a skeptic really did refute
            return _clip(f"[{name}] RECOVERED from the dead lens's archived reply — its verdict "
                         f"was unparseable when captured, but parses now, and it is a "
                         f"refutation, not a missing audit: {defect}", olen)
        try:
            full = (OBJECTIONS / f"c{cyc}-{name}.txt").read_text().strip()
        except OSError:
            return _clip(o, olen)
        stem = _clip(o, len(o)).rstrip("…")
        return _clip(full if full.startswith(stem) else o, olen)

    pend = answered_elsewhere(led)

    def entry(e, claim, objs=0, olen=1600, pending=False):
        d = {"cycle": e.get("cycle")}
        # `item` is the change agent's equivalent of a claim, one line saying what was done.
        # Without this fallback a landed fix appears in the digest as a bare cycle number.
        if e.get("claim") or e.get("item"):
            d["claim"] = _clip(e.get("claim") or e.get("item"), claim)
        for k in ("repo", "sha", "source"):
            if e.get(k):
                d[k] = _clip(e[k], 120)
        for k in ("why", "note", "operator_note"):
            if e.get(k):
                d[k] = _clip(e[k], 300)
        # The only reader of a silently rescued lens's transcript pointer: that lens raised no
        # objection, so nothing else names the path, whether the row is accepted, disputed or tried.
        if e.get("killed_lens_tails"):
            d["killed_lens_tails"] = [_clip(p, 200) for p in e["killed_lens_tails"]]
        if objs:
            d["objections"] = [objection(e.get("cycle"), o, olen)
                               for o in (e.get("objections") or [])[:objs]]
        # A dispute some later cycle already answered must not read as untouched work.
        if pending and pend.get(e.get("cycle")):
            d["already_answered_by"] = pend[e["cycle"]]
        return d

    dis = list(led.get("disputed") or [])

    def build(olen, n_old, clip_old, clip_acc, clip_dis, omitted, n_acc=None):
        # `disputed` sits ahead of the recoverable sections deliberately. It is the one thing in
        # here that exists nowhere else, and the last-resort slice below eats the tail — so the
        # tail must never be it. Until cycle 86 `disputed` was last, and cycle 86's own prompt was
        # cut 1649 chars short: it lost the whole newest dispute (c82) and never knew.
        old = dis[:-6]
        acc = led.get("accepted") or []
        return {
            "_reading": "accepted claims are clipped to a line — the full fact is published as "
                        "moprox-memory/<slug>.md. disputed claims are published NOWHERE, so what "
                        "is here is all there is; disputed_older is the same list, one line each. "
                        "`resolved` is a dispute a later accepted claim already answered: it is "
                        "CLOSED work — read the named cycle's fact in moprox-memory before "
                        "touching it. `already_answered_by` on a disputed entry means a later "
                        "cycle DID answer that objection but was not itself accepted, so the "
                        "retirement rule could not close it: read that cycle (and, if it is "
                        "named, the accepted claim that answered IT) before spending this one. An "
                        "arrow chain (`→ c647 → c648`) is the same thing several hops out: every "
                        "cycle on the path argued it; start at the ACCEPTED one.",
            "_omitted": omitted or "nothing — this digest is complete",
            "open": led.get("open") or [],
            "inflight": led.get("inflight"),
            "resolved": ["c%s answered by c%s%s" % (e.get("cycle"), e.get("answered_by"),
                                                    " (%s — so that claim does not mention this "
                                                    "dispute; it IS this claim, re-proposed after "
                                                    "an un-audited lens death)" % e["how"]
                                                    if e.get("how") else "")
                         for e in (led.get("resolved") or [])[-12:]],
            "disputed": [entry(e, clip_dis, objs=2, olen=olen, pending=True) for e in dis[-6:]],
            "tried": [entry(e, 300) for e in (led.get("tried") or [])[-20:]],
            "accepted": [entry(e, clip_acc) for e in (acc if n_acc is None else acc[-n_acc:])],
            "disputed_older": [entry(e, clip_old, pending=True) for e in old[-n_old:] if n_old],
        }

    # Fit by discarding named material in a fixed order, cheapest loss first, and SAYING what went.
    # A digest that silently ends mid-sentence reads as a complete ledger; one that reports
    # "24 disputed_older entries dropped" is a cycle that knows what it is missing.
    # The rungs used to be a flat list in which `n_old` was swept 44->30->20->10->0 ONLY at
    # clip_acc=160, and every rung after that hard-wired n_old=0. So once the fit search was forced
    # to clip accepted claims it could never put a disputed entry back — the exact inversion of the
    # priority stated above, since accepted claims are recoverable from moprox-memory and these are
    # not. Measured at cycle 160 (50 disputed / 90 accepted): the digest landed at 22905 chars, 3095
    # UNDER the 26000 budget, while announcing "44 of 44 oldest entries dropped to fit the digest
    # budget". Sixteen of them fit at the very rung it settled on. A first-fit walk down a ladder
    # that cannot restore n_old discards material it has room for and blames the budget for it.
    #
    # So: degrade in named stages, and within each stage keep the MOST disputed_older that fits,
    # one at a time rather than in jumps of ten. First fit still wins across stages — the stages are
    # ordered by cost as before — but inside a stage the search is exact. ~n_old json.dumps of a
    # 26 kB structure per stage, once per cycle: microseconds, and the thing being bought is the
    # only copy of a rejected claim.
    #
    # `accepted` was the one section with NO bound, and it is the one that grows every cycle. So
    # once every rung above had been spent the fit fell through to the raw byte slice at the bottom,
    # which eats the TAIL — and `accepted` is emitted in cycle order, so the bytes it destroyed were
    # always the NEWEST findings: exactly the ones that retire the disputes printed above them.
    # Measured at cycle 585 (200 accepted, newest c583): the digest rendered at 29858 chars, the
    # slice cut `accepted` at c473, and all 36 entries from c474 on were absent — including c581,
    # c582 and c583, the three published answers to the c580 objection the same digest was offering
    # as open work. The same ledger at budget=200000 renders complete in 60245 chars.
    # So `accepted` gets the same treatment disputed_older already had: keep the MOST that fits,
    # newest first, exactly rather than in jumps, and name the loss in `_omitted`.
    n_old = len(dis[:-6])
    n_acc_all = len(led.get("accepted") or [])
    stages = [(1600, 140, 160, 450), (1600, 140, 120, 450), (1200, 140, 120, 450),
              (900, 140, 90, 450), (600, 140, 60, 300), (400, 100, 60, 200)]
    ladder = [(olen, n, clip_old, clip_acc, clip_dis, None)
              for olen, clip_old, clip_acc, clip_dis in stages
              for n in range(n_old, -1, -1)]
    # Last resort before the byte slice: hardest clipping, no disputed_older, and shed accepted
    # claims from the OLD end one at a time. These are the only entries in the digest whose full
    # text is published elsewhere, which is why they go last.
    ladder += [(400, 0, 100, 60, 200, k) for k in range(n_acc_all - 1, -1, -1)]

    def render(olen, n, clip_old, clip_acc, clip_dis, n_acc):
        omitted = []
        if n < n_old:
            omitted.append(f"disputed_older: {n_old - n} of {n_old} oldest entries dropped to fit "
                           f"the digest budget ({budget} chars); the newest {n} are kept")
        if clip_acc < 160:
            omitted.append(f"accepted: claims clipped to {clip_acc} chars, not 160 — "
                           f"full text is moprox-memory/<slug>.md")
        if n_acc is not None and n_acc < n_acc_all:
            omitted.append(f"accepted: {n_acc_all - n_acc} of {n_acc_all} OLDEST entries dropped "
                           f"to fit the digest budget ({budget} chars); the newest {n_acc} are "
                           f"kept and every dropped one is published as moprox-memory/<slug>.md")
        if olen < 1600 or clip_dis < 450:
            omitted.append(f"disputed: claims clipped to {clip_dis} and objections to {olen} "
                           f"chars — objections are verbatim in "
                           f"{OBJECTIONS}/c<cycle>-<lens>.txt, the claims NOWHERE else")
        return json.dumps(build(olen, n, clip_old, clip_acc, clip_dis, omitted, n_acc), indent=1)

    # NOT fixed here, and measured rather than assumed: the accepted sweep runs only after n_old
    # has already been swept to 0, so the ladder still sheds every only-copy disputed_older line
    # BEFORE it sheds a single published accepted claim — the inversion of the priority stated
    # above. At the live cycle-585 ledger the settled rung keeps 160 accepted and 0 of 44
    # disputed_older, with 39 chars of slack; buying the 44 back costs ~78 accepted entries. That is
    # a separate judgement about what a cycle should see, not this bug.
    for olen, n, clip_old, clip_acc, clip_dis, n_acc in ladder:
        s = render(olen, n, clip_old, clip_acc, clip_dis, n_acc)
        if len(s) <= budget:
            return s
    return s[:budget] + (f"\n… LEDGER DIGEST TRUNCATED at {budget} of {len(s)} chars even after "
                         f"every reduction — say so. What was cut is the TAIL: disputed_older "
                         f"first, then accepted; `disputed` is emitted early and is intact.")


def main():
    agent = sys.argv[1] if len(sys.argv) > 1 else "analyst"

    if STOP.exists():
        say("STOP flag present — not running", 4, agent); return 0

    # Before the ledger, before the repos: two agents in one tree pushing to one origin is the
    # thing this lock is for, and the migration below must not race a cycle already in flight.
    # `lock` looks unused and is not: the flock lives as long as the file object, so dropping the
    # binding would close it and release the mutex while the cycle is still running.
    lock = hold_lock(agent)
    if lock is None:
        say(f"another loop agent holds {LOCK}, so skipping this cycle", 5, agent)
        return 0
    bind_state(agent)
    STATE.mkdir(parents=True, exist_ok=True)
    conf = agent_conf(agent)
    refresh_repos()

    led = load_ledger()

    # Before the strike gate, deliberately: a dead credential is a precondition, not a verdict on
    # the work, and it must not be able to put the agent into a state a human has to clear.
    dead, why = creds_expired()
    if dead:
        return creds_skip(led, f"credentials are dead ({why})", agent)

    since = led.get("halted_at")                  # halt_gate re-stamps it on a probe
    gate = halt_gate(led, time.time())
    if gate == "first":
        report_halt(led, agent)
        save_ledger(led)
        return 0
    if gate == "quiet":
        say(f"still halted since {_iso(led['halted_at'])}; one fresh cycle is tried every "
            f"{HALT_RETRY_H:g}h (reported once, on the issue board)", 6, agent)
        return 0
    if gate == "probe":
        say(f"halted since {_iso(since)}: trying one fresh cycle", 5, agent)

    cap = float(conf.get("budget_cap_usd") or BUDGET_CAP)
    spent = spent_recently(BUDGET_H, agent)
    if spent >= cap:
        say(f"budget: ${spent:.2f} of ${cap:.2f} in the last {BUDGET_H:g}h, skipping", 5, agent)
        return 0
    if TOTAL_CAP:
        tot = spent_recently(BUDGET_H)
        if tot >= TOTAL_CAP:
            say(f"budget: the loop as a whole has spent ${tot:.2f} of ${TOTAL_CAP:.2f} in the last "
                f"{BUDGET_H:g}h, skipping (this agent's own share is ${spent:.2f})", 5, agent)
            return 0

    # After the budget gate, so a cycle the budget refused does not use up a cadence slot. Applies
    # only to an agent named in cadence.json; `why` is logged and never reaches the prompt.
    may, why = cadence.gate(agent, led.get("cadence_runs") or [])
    if not may:
        say(why, 6, agent)
        return 0
    if why:
        say(why, 6, agent)
    led["cadence_runs"] = (led.get("cadence_runs") or [])[-49:] + [time.time()]

    led["cycle"] = led.get("cycle", 0) + 1
    cyc = led["cycle"]
    inflight = led.get("inflight")
    # Retire BEFORE the digest, not only after the agent. The single end-of-cycle call meant a
    # retirement could never reach the prompt of the cycle that earned it, and a change to the
    # RULE took two cycles: the cycle that lands it is already running the pre-fix interpreter.
    # That cost a real cycle — 599 was handed c592/c593/c596 as open disputed work, c596 carrying
    # the lens-timeout objection "re-propose it unchanged", one cycle after c598's published fact
    # said "c596 is superseded; do not re-propose it". retire_answered is idempotent and
    # retroactive (it re-derives `resolved` every call), so running it twice a cycle costs nothing
    # and the end-of-cycle call still closes whatever THIS cycle's own accepted claims answered.
    retire_and_say(led, cyc, agent)
    save_ledger(led)

    say(f"▸ cycle {cyc} · budget ${spent:.2f}/${cap:.2f}"
        + (f" · resuming {inflight}" if inflight else ""), 6, agent)
    heads = " ".join(f"{name}@{_git(['rev-parse', '--short', 'HEAD'], d).stdout.strip()}" for name, d in REPO_DIRS.items())
    iid = intent("open", "--ttl", "60", "repo:*", f"loop@{agent} cycle {cyc} may land in any repo; based on {heads}")

    # The ledger IS the seed: open items, what has already been tried, what was accepted.
    prompt = (
        f"Loop cycle {cyc}. Your standing instructions are in CLAUDE.md — follow them.\n\n"
        f"LEDGER (your durable state; do not re-derive what is already here):\n"
        f"{ledger_digest(led)}\n\n"
        f"Anything under 'disputed' passed its own verifier and was then refuted by an "
        f"independent audit; it is NOT published. Answering an objection — by fixing the check, "
        f"narrowing the claim, or showing the objection wrong — is a legitimate increment. "
        f"When a claim answers an objection, its FIRST sentence must say so and name the cycle, "
        f"e.g. 'The cycle-123 [check] objection is CONCEDED.' The harness reads that only in the "
        f"first {_ANSWER_WINDOW} characters of the claim; said later, the dispute stays open and "
        f"comes back as work.\n\n"
        f"Do ONE increment this cycle. Write any proposal as a JSON file in {PROPOSALS} "
        f"(schema in CLAUDE.md). Finish by stating in one line what you did."
    )

    # Pull surfaces, pushed. Which ones is declared per agent (agents/<name>/loop.json) and
    # defaults to incidents alone, which is exactly what the analyst had before there was a second
    # agent, and adding one must not silently change the other's prompt.
    for surface in (conf.get("inject") or ["incidents"]):
        if surface == "incidents":
            prompt += open_incidents()
        elif surface == "issues":
            prompt += open_issues()
        elif surface == "findings":
            prompt += recent_findings(led)
        elif surface == "exercise":
            prompt += exercise_block(led, agent)
        else:
            err(f"agent_conf: {agent} declares inject={surface!r}, which this harness does not "
                f"implement, so that surface is NOT in the prompt",
                RuntimeError("unknown inject surface"))

    gaps = preflight()
    if gaps:
        for g in gaps:
            err(f"preflight: {g}", RuntimeError("declared capability unavailable"))
        say(f"preflight: {len(gaps)} declared capabilities unavailable", 4, agent)
        notify.log("PREFLIGHT — %d declared capabilities unavailable:\n%s"
                    % (len(gaps), "\n".join("- " + g for g in gaps[:20])), agent, "preflight")
        prompt += ("\n\nDEGRADED — these were declared available to you and are NOT:\n"
                   + "\n".join("- " + g for g in gaps)
                   + "\nDo not work around them silently; if one blocks the increment you chose, "
                     "say so as your result and pick something else.")

    for f, _ in collect_proposals():      # stale proposals from a killed cycle
        f.unlink(missing_ok=True)

    res, outcome, auth_dead = run_cycle_agent(agent, prompt)
    # run_cycle_agent only reports what the HARNESS did to the process (hardcap/stuck). A run the
    # CLI itself flags as failed comes back outcome="ok" with is_error set — 2026-08-08T08:32:18 was
    # one: 27.8 min, 1 turn, 0 tokens, $0. That cost nothing, so the budget guard stays quiet too,
    # and it took no strike, so an unbroken run of them would never reach MAX_STRIKES. Count it.
    if outcome == "ok" and (res or {}).get("is_error"):
        outcome = "error"
    # ... unless it never authenticated, which is a precondition and not a bad cycle: see
    # AUTH_DEAD. Gated on zero cost as well as on the phrase, because a cycle that INVESTIGATES a
    # credential outage quotes these same strings — and an agent must not be able to talk its own
    # strike away. Nothing that reached the model costs $0.
    if outcome == "error" and auth_dead and not ((res or {}).get("total_cost_usd") or 0):
        log_usage(agent, res, "nocreds")
        return creds_skip(led, f"the CLI could not authenticate ({auth_dead}) and the cycle did "
                               f"not start", agent)
    log_usage(agent, res, outcome)

    if outcome != "ok":
        take_strike(led)
        # Resume a bad cycle ONCE. `inflight or ...` kept the same label for ever, so one cycle
        # that could not finish was resumed until it had burned all three strikes by itself:
        # analyst 946 -> 947, 948 and burndown 237 -> 238, 239 on 2026-11-11, both halted for 5 days.
        led["inflight"] = None if inflight else f"cycle {cyc} ({outcome})"
        save_ledger(led)
        say(f"✗ cycle {cyc} {outcome} — strike {led['strikes']}/{MAX_STRIKES}", 4, agent)
        notify.log(f"cycle {cyc} {outcome} — strike {led['strikes']}/{MAX_STRIKES}", agent, "strike")
        return 1

    accepted = rejected = disputed = 0
    for f, prop in collect_proposals():
        # A change proposal carries a patch and is gated differently: the same check is run on a
        # clean worktree and on the patched one, and only a check that comes out DIFFERENTLY on the
        # two proves the change did anything. Kept as its own branch rather than folded into the
        # claim path below, which is in production for the analyst and is left untouched.
        if prop.get("patch"):
            item = _clip(prop.get("item") or prop.get("subject") or "?", 90)
            status, detail, extra = change_gate(prop, cyc, agent)
            row = {"cycle": cyc, "kind": "change", "item": prop.get("item"),
                   "source": prop.get("source"), "repo": prop.get("repo"),
                   "files": extra.get("files"), "why": prop.get("why"),
                   "check": _src(prop.get("check") or "", SRC_MAX)}
            # Whatever the outcome: a disputed or unlanded change ran the same audit, and a lens
            # rescued in silence there has no other row to name its dead run's transcript.
            if extra.get("killed_lens_tails"):
                row["killed_lens_tails"] = extra["killed_lens_tails"]
            if status == "accepted":
                accepted += 1
                row["sha"] = extra.get("sha")
                led.setdefault("accepted", []).append(row)
                say(f"✓ LANDED {extra.get('sha')}  {item}  [{detail}]", 6, agent)
                notify.send("LANDED %s %s\n%s\n\nwhy: %s\nfiles: %s\nevidence: %s"
                            % (prop.get("repo"), extra.get("sha"), prop.get("item", "?"),
                               _clip(prop.get("why", ""), 400),
                               ", ".join(extra.get("files") or []), _clip(detail, 300)), agent, "landed")
            elif status == "disputed":
                disputed += 1
                row["objections"] = extra.get("objections")
                row["evidence"] = detail
                led.setdefault("disputed", []).append(row)
                say(f"⚑ DISPUTED (not landed)  {item}", 4, agent)
                notify.log("DISPUTED: the change passed its differential and the audit objected, "
                            "so it was NOT landed\n%s\n\n%s"
                            % (prop.get("item", "?"), "\n".join(extra.get("objections") or [])),
                            agent, "disputed")
            else:
                rejected += 1
                row["why"] = detail
                led.setdefault("tried", []).append(row)
                say(f"✗ NOT LANDED  {item}  [{detail}]", 4, agent)
                # A change that verified and then failed to reach origin is not the same event as
                # one that failed its own check, and only one of them needs a human.
                if extra.get("unlanded"):
                    err(f"loop[{agent}]: cycle {cyc} change passed every gate and the push "
                        f"failed: {item}", RuntimeError("verified change not landed"))
                    notify.log("UNLANDED: the change passed every gate and the push failed. The "
                                "work is in the cycle's patch archive, not on origin.\n%s\n\n%s"
                                % (prop.get("item", "?"), detail), agent, "unlanded")
            f.unlink(missing_ok=True)
            continue

        ok, detail = verify(prop, cyc, agent)
        claim = _clip(prop.get("claim", "?"), 90)
        if ok:
            say(f"✓ verify PASS  {claim}  [{detail}]", 6, agent)
            objections = adversarial(prop, detail, agent, cyc)
            if objections:
                # DISPUTED, not rejected. A rejected claim goes to `tried`, which the agent is told
                # is finished work — so filing an unresolved objection there would bury a possibly
                # true finding behind a door marked "already answered". Disputed claims come back
                # in the prompt as an objection to ANSWER, which is the useful thing to do with one.
                disputed += 1
                led.setdefault("disputed", []).append(
                    {"cycle": cyc, "claim": prop.get("claim"), "evidence": detail,
                     "verify": _src(prop.get("verify") or "", SRC_MAX),
                     "objections": objections,
                     # As on the accepted row below: a lens rescued in silence beside the one
                     # that objected leaves its dead run's transcript named nowhere else.
                     **({"killed_lens_tails": list(ORPHANED_TAILS)} if ORPHANED_TAILS else {})})
                say(f"⚑ DISPUTED  {claim}", 4, agent)
                notify.log("DISPUTED — the verifier passed but the audit objected\n%s\n\n%s"
                            % (prop.get("claim", "?"), "\n".join(objections)), agent, "disputed")
                f.unlink(missing_ok=True)
                continue
            accepted += 1
            led.setdefault("accepted", []).append(
                {"cycle": cyc, "claim": prop.get("claim"), "evidence": detail,
                 # Kept so a later audit can see what was actually run. Without it a retro-audit
                 # has to reconstruct the check from the claim, which is exactly the guesswork the
                 # verifier exists to remove.
                 "verify": _src(prop.get("verify") or "", SRC_MAX),
                 # A lens that was killed once and then passed the claim on its retry: the dead
                 # run's transcript is the only record of what that skeptic was reading.
                 **({"killed_lens_tails": list(ORPHANED_TAILS)} if ORPHANED_TAILS else {})})
            if promote(prop, detail, agent):
                say(f"  → memory: {prop.get('novelty_key')}.md committed + pushed", 6, agent)
            notify.send("FINDING (verified)\n%s\n\nwhy: %s\nevidence: %s"
                        % (prop.get("claim", "?"), _clip(prop.get("why", ""), 400),
                           _clip(detail, 300)), agent, "finding")
        else:
            rejected += 1
            led.setdefault("tried", []).append({"cycle": cyc, "claim": prop.get("claim"),
                                                "why": detail})
            say(f"✗ verify FAIL  {claim}  [{detail}]", 4, agent)
        f.unlink(missing_ok=True)

    record_exercise(led, cyc, agent)

    # A cycle that produced nothing is not a failure, but a run of them means back off.
    led["strikes"] = 0 if (accepted or rejected or disputed) else led.get("strikes", 0)
    led["inflight"] = None
    if led.pop("halted_at", None):
        led["strikes"] = 0                        # the probe cycle ran clean: the halt is over
        say("the halt is over: a fresh cycle finished normally", 5, agent)
        _halt_issue(agent, None, note="A fresh cycle finished normally; the agent runs again. "
                                      "Close this unless the cause still needs a fix.")
    retire_and_say(led, cyc, agent)
    led["tried"] = led.get("tried", [])[-200:]
    led["accepted"] = led.get("accepted", [])[-200:]
    led["disputed"] = led.get("disputed", [])[-50:]
    led["resolved"] = led.get("resolved", [])[-30:]
    save_ledger(led)

    cost = (res or {}).get("total_cost_usd") or 0
    turns = (res or {}).get("num_turns") or 0
    secs = int(((res or {}).get("duration_ms") or 0) / 1000)
    say(f"▸ cycle {cyc} done · {accepted} accepted, {disputed} disputed, {rejected} rejected · "
        f"${cost:.2f} · {turns} turns · {secs//60}m{secs%60:02d}s", 6, agent)
    if iid:
        intent("close", iid, f"{accepted} accepted, {disputed} disputed, {rejected} rejected")

    # Record the cycle's own last line. A cycle that found nothing still reports: silence is what
    # made thirteen toolless cycles invisible. Since 2026-11-17 it reports into the daily digest
    # (digest.py), not a post per cycle: the operator found one post an hour excessive.
    closing = _clip((res or {}).get("result") or "(no closing line)", 600)
    notify.log("cycle %d · %d accepted, %d disputed, %d rejected · $%.2f · %dm%02ds\n\n%s"
                % (cyc, accepted, disputed, rejected, cost, secs // 60, secs % 60, closing), agent, "cycle")
    return 0


if __name__ == "__main__":
    sys.exit(main())
