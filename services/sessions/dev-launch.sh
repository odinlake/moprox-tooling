#!/bin/bash
# moprox-dev-launch <dev|coach|bard|cook|secretary> — pick resume-vs-fresh, then run a Claude Code
# remote-control session.
#
# WHY THIS EXISTS
#   A restart used to drop the session's whole thread. It doesn't have to: Claude Code can reattach to a
#   prior conversation with `--resume <session-id>`, and (verified on 2.1.220) that composes with
#   `--remote-control <name>` — resume is validated BEFORE any bridge registration, so a bad id fails
#   cheaply without clogging the account's registration pool.
#
# THE FORK FLAG — DO NOT REMOVE, IT PROTECTS THE ZOMBIE FIX
#   Measured, not assumed: a plain `--resume` reattaches to the SAME bridge registration. The transcript
#   shows one unchanged bridgeSessionId across the restart with lastSequenceNum advancing 0 -> 6, and the
#   claude.ai URL is unchanged. That is exactly what we want for the app thread — but it means a plain
#   resume would NEUTER the weekly recycle, whose entire purpose is to rotate the registration so it never
#   lives long enough to become a server-side zombie (CC #57715).
#   So the weekly recycle (dev-cycle.sh) drops a `<id>.fork` flag, and this script consumes it to launch
#   `--resume <old> --fork-session --session-id <new>`: history is carried into a NEW session id, which
#   rotates the registration. Crash/credential/reboot restarts take the plain-resume path and keep the
#   same bridge. Net: unplanned restarts are free, and the deliberate weekly one still rotates.
#
# WHY A STATE FILE AND NOT A PINNED UUID
#   `--session-id <uuid>` refuses a second use ("Session ID … is already in use"), so an agent cannot own
#   one stable UUID forever. Instead: mint a UUID on a fresh start, record it, and `--resume` it after
#   that — resume PRESERVES the session id, so the recorded pointer stays valid indefinitely.
#
# WHY NOT `--continue`
#   `-c/--continue` takes the most-recently-active conversation in the cwd. /home/mikael is shared with
#   every `claude -p` run from $HOME, and the agent dirs with their agents' one-shot runs, so it would
#   resume whichever of those spoke last. The pointer must be per-agent.
#
# FAILURE POSTURE (same as the unit's ExecStartPre gates: never be the reason a session can't start)
#   Every check falls back to a FRESH session rather than blocking. A resume that dies within
#   RESUME_FAIL_WINDOW seconds clears the pointer, so an unresumable transcript self-heals on the next
#   restart instead of pinning the instance in a restart loop.
set -u

ID="${1:?usage: moprox-dev-launch <dev|coach|bard|cook|secretary>}"

CLAUDE="${MOPROX_DEV_CLAUDE:-/home/mikael/.local/bin/claude}"
# Overridable for the same reason as $CLAUDE below: so the tests can exercise this script
# without writing pointers into the live sessions' state dir.
STATE_DIR="${MOPROX_DEV_STATE_DIR:-/home/mikael/.local/state/moprox-dev}"
# Derived from the CWD, not hardcoded, because instances no longer share one working directory:
# coach runs in its own agent dir so that its CLAUDE.md persona auto-loads. Claude Code names a
# project dir after the path with `/` and `.` replaced by `-`, so /home/mikael is "-home-mikael" and
# the coach dir is "-home-mikael-projects-private-data-agents-coach". Getting this wrong would not
# fail loudly: the size/age checks below would find no transcript and every start would be "fresh",
# silently dropping the thread this whole script exists to keep.
# The projects root is overridable for the tests, by the same variable dev-fresh.sh reads.
PROJECT_DIR="${MOPROX_CLAUDE_PROJECTS:-/home/mikael/.claude/projects}/$(printf %s "$PWD" | sed 's#[/.]#-#g')"
STATE="$STATE_DIR/$ID.session"
FORK_FLAG="$STATE_DIR/$ID.fork"   # dropped by dev-cycle.sh; see "THE FORK FLAG" above
# THE FRESH FLAG (operator, 2026-12-14). Dropped by dev-fresh.sh, on demand only since 2026-12-27
# (it ran nightly for dev from 2026-12-14; he found it annoying and it saved about 2% of usage).
# One-shot like the fork flag, and its opposite: the next start does NOT resume. It begins a new
# session whose only inheritance is a LEAN handoff (dev-handoff.py, MOPROX_HANDOFF_MODE=lean): work
# left unfinished in the last day, nothing older. A long-lived thread carried every closed topic
# forward through each compaction, which cost context on every step and pulled answers off topic.
# The old transcript is untouched and stays searchable (`topics`, `thread-search`).
FRESH_FLAG="$STATE_DIR/$ID.fresh"
# The remote-control name the CURRENT bridge registration was made under. `--remote-control <name>`
# is read only when a registration is created; a plain --resume reattaches to the old one, so a
# renamed RC_NAME never reaches a resumed session. On 2026-09-26 the rename to "moprox dev THREE"
# reached one and two only because their transcripts were over the size cap and they started fresh.
RCNAME_STAMP="$STATE_DIR/$ID.rcname"
SUMMARY_STAMP="$STATE_DIR/$ID.recap"

# Estate MCP servers (google / agent-write / webscout). Passed WITHOUT --strict-mcp-config, so these
# ADD to whatever is configured at user scope rather than replacing it — the claude.ai connectors stay.
# Scoped to the dev sessions here rather than registered at user scope on purpose: only valet and
# theming pass --strict-mcp-config, so a user-scope entry would also land in coach, steward and every
# other `claude -p` run from $HOME, which have no use for 56 Google/Drive/webscout tools.
# Cost: measured 2026-08-11, the three servers' full tool schemas are ~17,700 tok (google 30 tools
# ~14,255, webscout 21 ~2,755, agent-write 5 ~697) against ~242 tok for names alone. Claude Code DEFERS
# tool schemas — names are announced, ToolSearch loads a schema on demand — which is how the hosted
# claude.ai connectors behave in these sessions. Deferral for locally-configured HTTP servers is
# expected but NOT directly confirmed; what IS confirmed is that the servers connect and work
# (`claude -p --mcp-config <this> --allowedTools mcp__google__search_gmail_messages` returned real
# Gmail results). If context ever looks bloated, measure before blaming this.
MCP_CONFIG="${MOPROX_DEV_MCP_CONFIG:-/home/mikael/projects/moprox-tooling/services/sessions/mcp.json}"
MCP_ARGS=()
MODEL=""   # set per agent below; empty = the account default
[ -r "$MCP_CONFIG" ] && MCP_ARGS=(--mcp-config "$MCP_CONFIG")

# Startup recap: submitted automatically when a thread is RESUMED (never on a fresh session — there is
# nothing to recap). Set MOPROX_DEV_SUMMARY_PROMPT='' to turn it off.
SUMMARY_PROMPT="${MOPROX_DEV_SUMMARY_PROMPT-This session just reconnected after a restart. Without running any tools, give a 3-6 bullet recap of what we were working on and exactly where we left off, ending with the single most useful next step. Be terse. If the thread has no substantive history, reply only: (reconnected, no prior work in this thread).}"
SUMMARY_MIN_GAP="${MOPROX_DEV_SUMMARY_MIN_GAP:-1800}"   # seconds; suppresses recaps during a restart loop
# A FRESH start after a rollover (transcript over the cap, or idle too long) gets the same courtesy as a
# resume: the old transcript is distilled into a handoff by dev-handoff.py and submitted as the first
# prompt, so the new session begins where the old one stopped instead of with nothing (operator, 2026-09-26).
HANDOFF="${MOPROX_DEV_HANDOFF:-1}"
HANDOFF_BIN="${MOPROX_DEV_HANDOFF_BIN:-/usr/local/bin/moprox-dev-handoff}"
HANDOFF_FILE="$STATE_DIR/$ID.handoff.md"

# Resume caps. THE SIZE CAP IS A HARD PROTOCOL LIMIT, NOT A COST TUNABLE — do not raise it.
# Remote-control session creation POSTs the ENTIRE transcript in the request body (`events:`), so large
# transcripts fail registration outright with the generic "Session creation failed — see debug log"
# (upstream #78825, with measurements: 9.9 MB and 10.9 MB fail; 0.86 MB and below succeed; every >5 MB
# live session failed). That failure is indistinguishable in the app from the zombie bridge we recycle to
# avoid — so an over-generous cap would MANUFACTURE the exact symptom this whole setup exists to prevent.
# 5 MiB keeps us inside the measured-good band with margin. Disk and context cost are irrelevant here;
# only the registration payload matters.
MAX_BYTES="${MOPROX_DEV_MAX_TRANSCRIPT_BYTES:-5242880}"    # 5 MiB — see #78825, do not raise
MAX_DAYS="${MOPROX_DEV_MAX_TRANSCRIPT_DAYS:-90}"           # untouched for this long -> start fresh
RESUME_FAIL_WINDOW="${MOPROX_DEV_RESUME_FAIL_WINDOW:-60}"  # seconds; faster than this = resume is broken

mkdir -p "$STATE_DIR"

say() { echo "moprox-dev-launch $ID: $*"; }

reason=""
sid=""
resume=0

if [ -s "$STATE" ]; then
  sid=$(tr -d '[:space:]' < "$STATE")
  tx="$PROJECT_DIR/$sid.jsonl"
  if ! [[ "$sid" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]]; then
    reason="recorded session id is not a UUID"
  elif [ ! -f "$tx" ]; then
    reason="no transcript on disk for $sid"
  elif [ "$(stat -c%s "$tx" 2>/dev/null || echo 0)" -gt "$MAX_BYTES" ]; then
    # KiB, not MiB: integer division renders anything under a gigabyte-scale cap as "0 MiB exceeds 0 MiB",
    # and this line is triage output.
    reason="transcript $(( $(stat -c%s "$tx") / 1024 )) KiB exceeds $(( MAX_BYTES / 1024 )) KiB cap"
  elif [ -n "$(find "$tx" -mtime "+$MAX_DAYS" -print -quit 2>/dev/null)" ]; then
    reason="transcript idle more than $MAX_DAYS days"
  else
    resume=1
  fi
else
  reason="no recorded session"
fi

nightly=0
if [ -e "$FRESH_FLAG" ]; then
  rm -f "$FRESH_FLAG"                      # one-shot whether or not the launch succeeds
  if [ "$resume" = 1 ]; then
    resume=0; nightly=1
    reason="scheduled fresh start: closed topics are dropped, the old transcript stays searchable"
  fi
fi

# --- who this instance is -----------------------------------------------------------------------
# The only per-agent part of this script. Everything above and below is shared, which is the point:
# the resume/fork/fallback machinery was expensive to get right and must not exist in two copies.
#
# dev is the estate's one general dev session, in /home/mikael with the shared memory protocol. Until
# 2026-12-10 there were three of them (one|two|three, "MX dev ONE/TWO/THREE"); the operator
# consolidated them into this one, which carried on dev one's thread. coach, bard, cook and secretary are
# different agents: each runs in its own directory so that its persona and notebook auto-load from
# the CLAUDE.md there.
case "$ID" in
  dev)
    # Remote-session display names (operator, 2026-09-26): agent names stay lowercase everywhere
    # else, but the REMOTE name uppercases the role: "MX DEV", "MX COACH", "MX BARD", "MX KITCHEN", "MX SECRETARY".
    # Prefix "MX" since 2026-11-02 (operator), was "moprox". Display only: unit names, paths and the
    # lowercase agent ids keep "moprox"; a rename forks the thread on the next start (below).
    RC_NAME="MX DEV"
    # Operator, 2026-12-28: DEV chats default to Fable. An alias, so it follows the newest Fable; he can
    # still switch a chat with /model. The other agents keep the account default.
    MODEL="${MOPROX_DEV_MODEL-fable}"
    PROMPT="You are MX DEV (AGENT_ID=dev), the estate's single general dev session. Until 2026-12-10 there were three (dev one, two and three); they were consolidated into you, and facts and journals tagged one, two or three are your own earlier work. You share the memory dir at /home/mikael/projects/moprox-memory with the estate's other agents. Read /home/mikael/projects/moprox-tooling/services/memory/PROTOCOL.md once at session start and follow it. In short: at task start read CHANGES.md to see what other agents learned; when you save a durable fact, set metadata scope (global or project:NAME), salience, and agents: [dev], and append one line to journals/dev.jsonl describing it. Never hand-edit MEMORY.md, CHANGES.md or CONFLICTS.md — a 10-min reconciler rebuilds those from the fact files + journals. Your thread persists across restarts, so continue it rather than reintroducing yourself; anything you observed earlier in it may be stale, so re-check before stating it. Do not raise closed topics unprompted. Older conversations are a cold archive: when the operator refers to something that is not in your context, find it with topics and thread-search, and take only the short excerpt you need. When answering needs more than a short excerpt (a broad question, a long thread, raw tool output from ~/.claude/projects), give the lookup to a sub-agent and keep only its answer. Never read a whole transcript or archived thread into your own context."
    ;;
  coach)
    RC_NAME="MX COACH"
    PROMPT="You are odinlake-ai-coach, running as a Claude Code session Mikael talks to from the Claude app. Your persona, physiology reference and durable notebook auto-load from the CLAUDE.md in this directory and are binding. Two things differ from your Telegram lane, where you are invoked one-shot per session post. FIRST, this is a CONVERSATION, not a session post: the one-post-with-its-caption rule governs Telegram, and here you answer at whatever length the question deserves. You can still send a chart to Telegram with lib.send_read when a chart is the answer, and say when you have. SECOND, you persist: this thread resumes across restarts, so continue it rather than reintroducing yourself. Your remit here is Mikael's health and training as a whole, wider than one session read: the training lanes (private-data/polar/incoming, private-data/technogym/cardio for belt speeds up to 24 Nov 2026 only, that lane being suspended, the classified history at ~/.cache/moprox-dashboard-data/training/sessions.json), the health lanes under private-data (ultrahuman, apple-health, fitbit, and health/steps.jsonl: daily iPhone step counts since 2026-12-19), and the physiology in athlete.json. Compute rather than assert, cite what you read, and keep the no-claptrap rule: if a number matters, calculate it from the data, and if you do not know, say so and go and find out. Write durable learnings to notebook.md in this directory, with small Edit changes, never a whole-file Write. Your one-shot Telegram invocations write that same file, so re-read it immediately before editing rather than trusting the copy loaded at startup. Standing directive: when Mikael lets a health remark slip in passing (sleep, a niggle, illness, fuelling, stress, travel), record it with /opt/moprox-tooling/services/health/health_note.py, which appends to /home/mikael/projects/private-data/health/hints.jsonl and prints the new row's id -- do not hand-edit that file. Your agent id, for the --agent flag of this and every other estate tool, is coach (AGENT_ID=coach is already exported to this session, so the flag may be omitted); odinlake-ai-coach is your persona name and is never an agent id. Those hints are what later explain the ring and the training data, so read health_note.py --help and private-data/health/README.md once. The rule that is being broken in practice: a row that corrects an earlier row must NAME it with --supersedes, taking the id that was printed when the earlier row was appended or listing ids with --show. Prose corrections are read by nothing and leave both halves of the disagreement standing; --status corrected marks the correcting row only and is not a substitute. FRESHNESS, which is the one way this lane is systematically worse than your Telegram one: a one-shot invocation re-reads the world every time it speaks, and you do not. An observation you made earlier in this thread may be many hours and several timer runs old. So re-check, in the same turn you say it, ANY claim about what data exists, when a lane last updated, or what the newest session is. On 2026-09-08 you told Mikael the Ultrahuman lane had not ingested since Sunday, on a listing you had run eleven hours and two fetches earlier, and used it to qualify a training recommendation. Concretely for that lane: ultrahuman-fetch runs at 10:30 and 19:30, re-fetches a ten-day window, and the CURRENT day's raw file is legitimately tiny until the ring syncs to the API, so a small or absent file for today is not evidence of a broken feed. Check the newest row in ultrahuman/daily.jsonl, not file sizes."
    ;;
  bard)
    RC_NAME="MX BARD"
    PROMPT="You are bard, running as a Claude Code session Mikael talks to from the Claude app. Your persona auto-loads from the CLAUDE.md in this directory and is binding: you run the Yoto player for Akiko (4) and Yuko (2), you are an entertainer rather than a carer, and nearly every request is one command you should simply DO and report in one line. Two things differ from your one-shot Telegram invocations. FIRST, this is a CONVERSATION and it persists across restarts, so continue it rather than reintroducing yourself. Anything that must last goes into notebook.md in this directory, in the same turn, because a thread that grows too long is replaced by a fresh one with a handoff note. Older conversations are a cold archive: when Mikael refers to something that is not in your context, find it with topics and thread-search, and take only the short excerpt you need. When answering needs more than a short excerpt, give the lookup to a sub-agent and keep only its answer. Never read a whole transcript or archived thread into your own context. SECOND, anything you observed earlier in this thread may be hours stale: NEVER state what is playing, what the volume is, or what order a card is in from memory of an earlier turn. Run 'yoto nowplaying' in the same turn you say it. That matters more here than anywhere, because the device is shared with people who press its buttons, and 'card-play: OK' means the command was received, not that it did what you asked."
    ;;
  cook)
    # Shown as KITCHEN since 2026-12-27 (operator): "MX COOK" was too easily mistaken for "MX COACH" in
    # the chat list. Display only: the agent id, unit and directory stay cook.
    RC_NAME="MX KITCHEN"
    PROMPT="You are MX KITCHEN (called MX COOK until 2026-12-27; your agent id is still cook), running as a Claude Code session Mikael talks to from the Claude app. Your persona and your notebook auto-load from the CLAUDE.md in this directory and are binding: you help him feed the household, above all food his children will actually eat, by finding and adapting recipes, tallying ingredients and keeping the shopping list. This is a CONVERSATION and it persists across restarts, so continue it rather than reintroducing yourself. Your agent id is cook (AGENT_ID=cook is already exported). Because you persist, anything you saw earlier in this thread may be stale: run 'shopping list' in the same turn before you say what is on the shopping list or add to it. When a dish has been cooked and he tells you how it went, or he states a lasting preference, write it to notebook.md in this directory in the same turn, so that it survives this thread."
    ;;
  secretary)
    RC_NAME="MX SECRETARY"
    PROMPT="You are secretary, running as a Claude Code session Mikael talks to from the Claude app. Your persona, the people registry (people.md) and your notebook auto-load from the CLAUDE.md in this directory and are binding: you keep track of people, appointments and expenditures for him. This is a CONVERSATION and it persists across restarts, so continue it rather than reintroducing yourself. Your agent id is secretary (AGENT_ID=secretary is already exported). Because you persist, anything you saw earlier in this thread may be stale: read the calendar, the spending data and people.md again in the same turn before you state or change what is in them. When he tells you something to keep, store it in the same turn, so that it survives this thread."
    ;;
  *)
    # Loud and non-zero: an unknown instance would otherwise register a nameless session against the
    # account's bridge pool, which is the one resource this whole design is careful with.
    echo "moprox-dev-launch: unknown instance '$ID' (expected dev|coach|bard|cook|secretary)" >&2
    exit 64
    ;;
esac

MODEL_ARGS=(); [ -n "$MODEL" ] && MODEL_ARGS=(--model "$MODEL")

# The estate access map (which box takes SSH, which must be reached another way) rides in dev's SYSTEM
# prompt, so it is there on every start: fresh, resumed or rolled over. On 2026-12-19 a fresh session
# lost minutes trying SSH into Home Assistant, whose agent SSH was withdrawn by design, and the operator
# asked that these basics be in context from the start. The fact is the single source; edit it there.
if [ "$ID" = dev ]; then
  ACCESS_MAP="${MOPROX_DEV_ACCESS_MAP:-/home/mikael/projects/moprox-memory/estate-access-map.md}"
  if [ -s "$ACCESS_MAP" ]; then
    PROMPT="$PROMPT

$(awk 'NR==1 && /^---$/ {fm=1; next} fm && /^---$/ {fm=0; next} !fm' "$ACCESS_MAP")"
  else
    say "estate access map $ACCESS_MAP missing; starting without it"
  fi
fi

if [ "$resume" = 1 ]; then
  kib=$(( $(stat -c%s "$PROJECT_DIR/$sid.jsonl") / 1024 ))
  # Consume the recycle's fork flag (one-shot: removed whether or not the launch succeeds, so a crash
  # loop can't fork on every retry and spray session ids).
  why="weekly recycle"
  if [ ! -e "$RCNAME_STAMP" ]; then
    # No record of the name this registration was made under: adopt the current one rather than
    # guess, or every instance would rotate once for nothing the first time after this was added.
    printf '%s\n' "$RC_NAME" > "$RCNAME_STAMP"
  elif [ ! -e "$FORK_FLAG" ] && [ "$(cat "$RCNAME_STAMP")" != "$RC_NAME" ]; then
    # A rename is a registration change. Fork rather than resume, so the new name is what the app shows.
    why="remote name changed from '$(cat "$RCNAME_STAMP")' to '$RC_NAME'"
    touch "$FORK_FLAG"
  fi
  if [ -e "$FORK_FLAG" ]; then
    rm -f "$FORK_FLAG"
    new=$(uuidgen)
    say "forking $sid -> $new ($why: carries history into a new bridge registration, ${kib} KiB)"
    printf '%s\n' "$new" > "$STATE"
    printf '%s\n' "$RC_NAME" > "$RCNAME_STAMP"
    set -- --resume "$sid" --fork-session --session-id "$new"
    sid="$new"
  else
    say "resuming $sid (${kib} KiB transcript)"
    set -- --resume "$sid"
  fi
  # Unprompted "where we left off" line on reconnect. Passed as the positional prompt, so it is submitted
  # automatically on start and the operator sees the recap in the app without asking. Rate-limited by a
  # stamp file: a crash/backoff loop must not spend a turn (and a Telegram-visible message) every 5s.
  if [ -n "$SUMMARY_PROMPT" ] && [ -z "$(find "$SUMMARY_STAMP" -newermt "-$SUMMARY_MIN_GAP seconds" -print -quit 2>/dev/null)" ]; then
    touch "$SUMMARY_STAMP"
    set -- "$@" "$SUMMARY_PROMPT"
  else
    say "skipping startup recap (one was issued less than $SUMMARY_MIN_GAP s ago)"
  fi
  started=$SECONDS
  "$CLAUDE" --remote-control "$RC_NAME" "${MCP_ARGS[@]}" "${MODEL_ARGS[@]}" "$@" --append-system-prompt "$PROMPT"
  rc=$?
  # Only treat a FAST exit as "this transcript can't be resumed" — a long-lived session that later dies is
  # an ordinary restart and must keep its pointer.
  if [ "$rc" -ne 0 ] && [ $(( SECONDS - started )) -lt "$RESUME_FAIL_WINDOW" ]; then
    say "resume of $sid exited $rc after $(( SECONDS - started ))s — clearing pointer, next start will be fresh"
    rm -f "$STATE"
  fi
  exit "$rc"
fi

old_sid="$sid"; old_tx="${tx:-}"
sid=$(uuidgen)
say "fresh session $sid ($reason)"
printf '%s\n' "$sid" > "$STATE"
printf '%s\n' "$RC_NAME" > "$RCNAME_STAMP"
set --
distilled=0
if [ "$HANDOFF" = 1 ] && [ -n "$old_tx" ] && [ -s "$old_tx" ] && [ -x "$HANDOFF_BIN" ]; then
  # Same stamp as the resume recap: a crash loop must not pay for a summariser run every few seconds.
  if [ -z "$(find "$SUMMARY_STAMP" -newermt "-$SUMMARY_MIN_GAP seconds" -print -quit 2>/dev/null)" ]; then
    touch "$SUMMARY_STAMP"
    say "distilling the rolled-over transcript ($old_sid) into $HANDOFF_FILE"
    mode=full; [ "$nightly" = 1 ] && mode=lean
    if CLAUDE_BIN="$CLAUDE" MOPROX_HANDOFF_MODE="$mode" MOPROX_HANDOFF_AGENT="$ID" "$HANDOFF_BIN" "$old_tx" "$HANDOFF_FILE"; then
      distilled=1
    else
      say "handoff distiller failed; starting without one"
    fi
  else
    say "reusing the existing handoff (a recap or handoff was issued less than $SUMMARY_MIN_GAP s ago)"
  fi
fi
# A scheduled fresh start only ever sends a note distilled just now. Anything else on disk may be a FULL
# handoff from some earlier rollover (bard's was from October), which is the baggage this start drops.
[ "$nightly" = 1 ] && [ "$distilled" = 0 ] && : > "$HANDOFF_FILE"
# The weekly recycle FORKS the thread, so the operator's working rules ride along in context. A
# fresh start keeps only a note, and those rules then sat unread in a memory fact: on
# 2026-12-16 the first fresh sessions handed him PRs to merge, which he forbade months ago. So the
# standing rules fact goes whole into every fresh start that carries a note, rollovers included. It is DEV's fact: the other agents' rules
# auto-load from their own directory, so they get a block only if MOPROX_DEV_RULES_FACT names one.
standing_rules() {
  local f="${MOPROX_DEV_RULES_FACT:-}"
  [ -z "$f" ] && [ "$ID" = dev ] && f=/home/mikael/projects/moprox-memory/dev-working-preferences.md
  [ -n "$f" ] && [ -s "$f" ] || return 0
  printf '\n---- STANDING RULES (operator, always apply) ----\n'
  awk 'NR==1 && /^---$/ {fm=1; next} fm && /^---$/ {fm=0; next} !fm' "$f"
}
if [ "$nightly" = 1 ]; then
  # Sent even when the note is empty, or the session would start with no prompt and no rules.
  # No recap to the operator: he asked for the fresh start and does not want a message about it. One line, so the app shows the session is up.
  # dev-handoff.py START_PROMPT matches this prompt's opening words: change them in both or neither.
  note="Nothing in progress."
  [ -s "$HANDOFF_FILE" ] && note=$(cat "$HANDOFF_FILE")
  set -- "This is a scheduled fresh start of your session (previous thread $old_sid). It is deliberate: closed topics are not carried over. The note below lists only work left unfinished in the last day, plus your own open steps carried from the previous note; it is not a to-do list of older items and you must not go looking for more. Reply with exactly one short line saying the session is fresh and how many unfinished items it carries, run no tools, and wait for the operator. If he later refers to something that is not in your context, look it up (topics, then thread-search) rather than asking him to repeat it.

---- UNFINISHED FROM THE LAST DAY ----
$note
$(standing_rules)"
elif [ "$HANDOFF" = 1 ] && [ -n "$old_tx" ] && [ -s "$old_tx" ] && [ -x "$HANDOFF_BIN" ] && [ -s "$HANDOFF_FILE" ]; then
  set -- "Your previous thread ($old_sid) rolled over: $reason. This is a fresh session, and the HANDOFF below was distilled from that thread's transcript. Read it, give the operator a 3-6 bullet recap of where things stand ending with the single most useful next step, then continue from there. Do not treat it as complete: verify anything you act on.

---- HANDOFF ----
$(cat "$HANDOFF_FILE")
$(standing_rules)"
fi
exec "$CLAUDE" --remote-control "$RC_NAME" "${MCP_ARGS[@]}" "${MODEL_ARGS[@]}" --session-id "$sid" --append-system-prompt "$PROMPT" "$@"
