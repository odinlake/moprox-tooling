#!/usr/bin/env bash
# What moprox-dev-launch actually invokes, per instance, without spawning a real session.
#
#   bash services/sessions/tests/test_launch.sh
#
# A fake `claude` records its argv instead of registering anything, so this is safe to run on the
# live box: nothing touches the account's bridge registration pool, and MOPROX_DEV_STATE_DIR keeps
# the pointers out of the running sessions' state dir.
#
# It exists because the launcher grew a second kind of agent. The identity block decides a session's
# NAME and its whole system prompt, and both failure modes are quiet ones: a wrong name registers a
# stranger in the app, a wrong project dir makes every start silently "fresh" and drops the thread.
set -u
cd "$(dirname "$0")/../../.." || exit 1
LAUNCH=services/sessions/dev-launch.sh
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
pass=0; fail=0
ok() { if [ "$1" = 1 ]; then echo "PASS  $2"; pass=$((pass+1)); else echo "FAIL  $2"; fail=$((fail+1)); fi; }

cat > "$tmp/claude" <<'FAKE'
#!/usr/bin/env bash
printf '%s\0' "$@" > "$FAKE_ARGV"
FAKE
chmod +x "$tmp/claude"

run() {   # run <instance> <cwd>; leaves argv in $tmp/argv (NUL-separated)
  ( cd "$2" && FAKE_ARGV="$tmp/argv" MOPROX_DEV_CLAUDE="$tmp/claude" \
      MOPROX_DEV_STATE_DIR="$tmp/state" MOPROX_DEV_SUMMARY_PROMPT='' \
      bash "$OLDPWD/$LAUNCH" "$1" >"$tmp/out" 2>&1 )
  echo $?
}
argv() { tr '\0' '\n' < "$tmp/argv"; }

rc=$(run coach /home/mikael/projects/private-data/agents/coach)
ok "$(argv | grep -qx -- '--model' && echo 0 || echo 1)" "coach gets no --model (account default)"
ok "$([ "$rc" = 0 ] && echo 1 || echo 0)" "coach launches (rc=$rc)"
ok "$(argv | grep -qx 'MX COACH' && echo 1 || echo 0)" "coach registers as 'MX COACH'"
ok "$(argv | grep -q 'odinlake-ai-coach' && echo 1 || echo 0)" "coach gets the coach system prompt"
ok "$(argv | grep -q 'hints.jsonl' && echo 1 || echo 0)" "...including the health-hints directive"
# The directive used to say only "append it to .../hints.jsonl", which reads as permission to
# hand-edit and names neither the helper nor its retraction flag. Measured 2026-10-17
# (moprox-memory/health-hints-supersedes-unused): 0 of 83 rows carry `supersedes` a month after it
# shipped, against 12 prose-only retractions. These two assert the directive still names both.
ok "$(argv | grep -q 'health_note.py' && echo 1 || echo 0)" "...naming the helper, not the raw file"
ok "$(argv | grep -q -- '--supersedes' && echo 1 || echo 0)" "...and the retraction flag prose cannot replace"
ok "$(argv | grep -q 'FRESHNESS' && echo 1 || echo 0)" "...and the freshness rule (2026-09-08 stale-lane call)"
ok "$(argv | grep -qx -- '--session-id' && echo 1 || echo 0)" "no pointer yet, so a fresh session id"
ok "$(grep -q 'fresh session' "$tmp/out" && echo 1 || echo 0)" "and it says so"

rm -rf "$tmp/state"
rc=$(run bard /home/mikael/projects/private-data/agents/bard)
ok "$([ "$rc" = 0 ] && echo 1 || echo 0)" "bard launches (rc=$rc)"
ok "$(argv | grep -qx 'MX BARD' && echo 1 || echo 0)" "bard registers as 'MX BARD'"
ok "$(argv | grep -q 'yoto nowplaying' && echo 1 || echo 0)" "bard is told to re-check state, never recall it"
ok "$(argv | grep -q 'odinlake-ai-coach' && echo 0 || echo 1)" "and does not get the coach prompt"

rm -rf "$tmp/state"
rc=$(run dev /home/mikael)
ok "$(argv | grep -qx 'MX DEV' && echo 1 || echo 0)" "dev registers as 'MX DEV'"
ok "$(argv | grep -q 'AGENT_ID=dev' && echo 1 || echo 0)" "dev gets the memory protocol under its own id"
ok "$(argv | grep -q 'journals/dev.jsonl' && echo 1 || echo 0)" "...and journals as dev"
ok "$(argv | grep -q 'odinlake-ai-coach' && echo 0 || echo 1)" "and not the coach prompt"

rm -rf "$tmp/state"
rc=$(run cook /home/mikael/projects/private-data/agents/cook)
ok "$([ "$rc" = 0 ] && echo 1 || echo 0)" "cook launches (rc=$rc)"
ok "$(argv | grep -qx 'MX KITCHEN' && echo 1 || echo 0)" "cook registers as 'MX KITCHEN'"
ok "$(argv | grep -q 'shopping list' && echo 1 || echo 0)" "cook is told to re-read the shopping list, never recall it"
ok "$(argv | grep -q 'PROTOCOL.md' && echo 0 || echo 1)" "and does not get the dev memory protocol"

rm -rf "$tmp/state"
rc=$(run secretary /home/mikael/projects/private-data/agents/secretary)
ok "$([ "$rc" = 0 ] && echo 1 || echo 0)" "secretary launches (rc=$rc)"
ok "$(argv | grep -qx 'MX SECRETARY' && echo 1 || echo 0)" "secretary registers as 'MX SECRETARY'"
ok "$(argv | grep -q 'people.md' && echo 1 || echo 0)" "secretary is pointed at the people registry"

# The three dev instances were consolidated into `dev` on 2026-12-10. A leftover unit or timer for
# one of them must fail loudly, not register a fourth session.
rc=$(run two /home/mikael)
ok "$([ "$rc" = 64 ] && echo 1 || echo 0)" "the retired instance 'two' exits 64 (rc=$rc)"

rc=$(run nosuchagent /home/mikael)
ok "$([ "$rc" = 64 ] && echo 1 || echo 0)" "an unknown instance exits 64 rather than registering (rc=$rc)"
ok "$(grep -q 'unknown instance' "$tmp/out" && echo 1 || echo 0)" "and names itself in the journal"

# The resume path, which is where a wrong project dir would hurt: it would find no transcript, fall
# back to "fresh", and drop the thread without a word. Uses a real transcript already in coach's
# project dir (read-only) so the lookup is the real one.
COACH_PROJ="$HOME/.claude/projects/-home-mikael-projects-private-data-agents-coach"
real=$(ls -t "$COACH_PROJ"/*.jsonl 2>/dev/null | head -1)
if [ -n "$real" ]; then
  sid=$(basename "$real" .jsonl)
  size=$(stat -c%s "$real")
  mkdir -p "$tmp/state"; printf '%s\n' "$sid" > "$tmp/state/coach.session"
  if [ "$size" -le 5242880 ]; then
    rc=$(run coach /home/mikael/projects/private-data/agents/coach)
    ok "$(argv | grep -qx -- '--resume' && echo 1 || echo 0)" "an existing transcript RESUMES (project dir resolved)"
    ok "$(argv | grep -qx "$sid" && echo 1 || echo 0)" "and resumes the recorded id, not the latest"
    # A rename is a registration change (2026-09-26). First resume with no stamp ADOPTS the name;
    # a resume whose stamp names something else FORKS so the app shows the new name.
    ok "$(argv | grep -qx -- '--fork-session' && echo 0 || echo 1)" "no name stamp: plain resume, no fork"
    ok "$([ "$(cat "$tmp/state/coach.rcname" 2>/dev/null)" = "MX COACH" ] && echo 1 || echo 0)" "and the current name is stamped"
    printf 'moprox coach\n' > "$tmp/state/coach.rcname"; printf '%s\n' "$sid" > "$tmp/state/coach.session"
    rc=$(run coach /home/mikael/projects/private-data/agents/coach)
    ok "$(argv | grep -qx -- '--fork-session' && echo 1 || echo 0)" "a changed remote name FORKS instead of resuming"
    ok "$(argv | grep -qx -- '--session-id' && echo 1 || echo 0)" "under a new session id"
    ok "$([ "$(cat "$tmp/state/coach.rcname")" = "MX COACH" ] && echo 1 || echo 0)" "and the stamp is updated to the new name"
    # A fresh start after a rollover carries a HANDOFF distilled from the old transcript (2026-09-26).
    printf '%s\n' "$sid" > "$tmp/state/coach.session"
    printf '#!/bin/sh\necho "HANDOFF-STUB read $(basename "$1")" > "$2"\n' > "$tmp/handoff"; chmod +x "$tmp/handoff"
    rc=$(MOPROX_DEV_MAX_TRANSCRIPT_BYTES=1 MOPROX_DEV_HANDOFF_BIN="$tmp/handoff" run coach /home/mikael/projects/private-data/agents/coach)
    ok "$(argv | grep -qx -- '--session-id' && echo 1 || echo 0)" "over the cap: starts FRESH"
    ok "$(argv | grep -q 'HANDOFF-STUB read' && echo 1 || echo 0)" "and submits the distilled handoff as its first prompt"
    ok "$(argv | grep -q 'rolled over: transcript' && echo 1 || echo 0)" "naming why the thread rolled over"
    # The fresh flag (2026-12-14): a resumable thread starts FRESH anyway, with a LEAN handoff and
    # no recap to the operator; the flag is one-shot.
    printf '%s\n' "$sid" > "$tmp/state/coach.session"; rm -f "$tmp/state/coach.recap"; touch "$tmp/state/coach.fresh"
    printf '#!/bin/sh\necho "STUB mode=$MOPROX_HANDOFF_MODE" > "$2"\n' > "$tmp/handoff"
    rc=$(MOPROX_DEV_HANDOFF_BIN="$tmp/handoff" run coach /home/mikael/projects/private-data/agents/coach)
    ok "$(argv | grep -qx -- '--resume' && echo 0 || echo 1)" "fresh flag: a resumable thread is NOT resumed"
    ok "$(argv | grep -q 'STUB mode=lean' && echo 1 || echo 0)" "and gets the lean handoff"
    ok "$(argv | grep -q 'scheduled fresh start' && echo 1 || echo 0)" "under the no-recap prompt"
    ok "$([ ! -e "$tmp/state/coach.fresh" ] && echo 1 || echo 0)" "and the flag is consumed"
    rc=$(run coach /home/mikael/projects/private-data/agents/coach)
    ok "$(argv | grep -qx -- '--session-id' && echo 1 || echo 0)" "the new id has no transcript yet, so the next start is fresh too (fake claude wrote none)"
  else
    echo "SKIP  resume case: newest coach transcript is $((size/1024)) KiB, over the 5 MiB cap"
  fi
  rm -rf "$tmp/state"
else
  echo "SKIP  resume case: no transcript in $COACH_PROJ"
fi

# The nightly start (fresh flag), per agent, on a made-up transcript in a temp projects root.
nsid=22222222-3333-4444-5555-666666666666
nightly() {   # nightly <id> <cwd> <handoff stub body> [recap]; "recap" = one was issued just now
  rm -rf "$tmp/state" "$tmp/projects"
  local p="$tmp/projects/$(printf %s "$2" | sed 's#[/.]#-#g')"
  mkdir -p "$tmp/state" "$p"; echo '{}' > "$p/$nsid.jsonl"
  echo "$nsid" > "$tmp/state/$1.session"; touch "$tmp/state/$1.fresh"
  echo 'STALE FULL HANDOFF' > "$tmp/state/$1.handoff.md"
  [ "${4:-}" = recap ] && touch "$tmp/state/$1.recap"
  printf '#!/bin/sh\n%s\n' "$3" > "$tmp/handoff"; chmod +x "$tmp/handoff"
  MOPROX_CLAUDE_PROJECTS="$tmp/projects" MOPROX_DEV_HANDOFF_BIN="$tmp/handoff" run "$1" "$2" >/dev/null
}
has() { argv | grep -q -- "$1" && echo 1 || echo 0; }
hasnt() { argv | grep -q -- "$1" && echo 0 || echo 1; }
BARD=/home/mikael/projects/private-data/agents/bard
nightly bard "$BARD" 'echo "NOTE for $MOPROX_HANDOFF_AGENT $MOPROX_HANDOFF_MODE" > "$2"'
ok "$(has 'scheduled fresh start')" "bard nightly: gets the nightly prompt"
ok "$(has 'NOTE for bard lean')" "...with its own lean note"
ok "$(hasnt 'STANDING RULES')" "...and not dev's standing rules"
nightly dev /home/mikael 'echo "NOTE for $MOPROX_HANDOFF_AGENT" > "$2"'
ok "$(has 'NOTE for dev')" "dev nightly: gets its note"
ok "$(has 'STANDING RULES')" "...and still its standing rules"
nightly dev /home/mikael 'echo unused > "$2"' recap
ok "$(has 'scheduled fresh start')" "nightly just after a recap: the prompt is still sent"
ok "$(has 'Nothing in progress.')" "...saying nothing is in progress"
ok "$(has 'STANDING RULES')" "...with dev's rules"
ok "$(hasnt 'STALE FULL HANDOFF')" "...and without the stale file"
nightly bard "$BARD" 'exit 1'
ok "$(has 'Nothing in progress.')" "nightly with a failed distiller: the prompt is still sent"
ok "$(hasnt 'STALE FULL HANDOFF')" "...and without the stale file"
rm -rf "$tmp/state"

mkdir -p "$tmp/state"; run dev /home/mikael >/dev/null
ok "$(argv | grep -x -A1 -- '--model' | tail -1 | grep -qx fable && echo 1 || echo 0)" "dev defaults to --model fable"
rm -rf "$tmp/state"

# The project dir is derived, and a wrong one is silent: it just looks like "no transcript".
slug() { ( cd "$1" && printf %s "$PWD" | sed 's#[/.]#-#g' ); }
ok "$([ "$(slug /home/mikael)" = '-home-mikael' ] && echo 1 || echo 0)" "slug: /home/mikael"
want=-home-mikael-projects-private-data-agents-coach
ok "$([ "$(slug /home/mikael/projects/private-data/agents/coach)" = "$want" ] && echo 1 || echo 0)" "slug: coach dir"
ok "$([ -d "$HOME/.claude/projects/$want" ] && echo 1 || echo 0)" "and that project dir exists on disk"

echo; echo "$pass passed, $fail failed"
[ "$fail" = 0 ]
