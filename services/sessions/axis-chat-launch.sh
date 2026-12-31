#!/bin/bash
# moprox-axis-chat-launch <id>: run one reopened MX Axis Mundi chat as its own Remote Control session.
#
# Started by moprox-axis-chat@<id>.service, which axis-reopen.py enables after an outage too long for
# the Axis server to keep its chats (see that script's header). <id> is the dead chat's transcript.
# First start: fork it, so the history is carried into a NEW session with a new bridge registration,
# which is the entry the app shows as "<title> (reopened)". Later starts: plain --resume of the fork,
# which reattaches to that same registration (measured for the standing sessions, dev-launch.sh), so
# the app entry survives restarts and reboots of this unit.
set -u
id="$1"
D="${AXIS_STATE:-$HOME/.local/state/moprox-dev}/axis-chat"
PROJ="${AXIS_PROJ:-$HOME/.claude/projects/-home-mikael-projects-private-data-agents-axis}"
CLAUDE="${CLAUDE:-$HOME/.local/bin/claude}"
name=$(cat "$D/$id.name") || { echo "<3>axis-chat-launch: no $D/$id.name; reopen with axis-reopen.py open" >&2; exit 1; }
cd "${AXIS_DIR:-$HOME/projects/private-data/agents/axis}" || exit 1
new=$(cat "$D/$id.session" 2>/dev/null || true)
if [ -n "$new" ] && [ -s "$PROJ/$new.jsonl" ]; then
  exec "$CLAUDE" --remote-control "$name" --permission-mode bypassPermissions --resume "$new"
fi
# No fork yet, or the fork never wrote a transcript (a failed first start): fork again.
[ -s "$PROJ/$id.jsonl" ] || { echo "<3>axis-chat-launch: transcript $PROJ/$id.jsonl is missing" >&2; exit 1; }
# From the kernel, not uuidgen: that is a separate package, and where it is missing an empty id was saved.
new=$(cat /proc/sys/kernel/random/uuid) && [ -n "$new" ] || { echo "<3>axis-chat-launch: no uuid for the fork of $id" >&2; exit 1; }
printf '%s\n' "$new" > "$D/$id.session"
exec "$CLAUDE" --remote-control "$name" --permission-mode bypassPermissions --resume "$id" --fork-session --session-id "$new"
