#!/usr/bin/env bash
# moprox-dev-fresh <id> [--now] -- restart a standing session FRESH, with a lean handoff.
#
# Drops the one-shot <id>.fresh flag that dev-launch.sh consumes and restarts the unit. Run nightly
# for dev by moprox-dev-fresh@dev.timer (operator, 2026-12-14: closed topics must not ride along in
# context), and by hand, or by the session itself when he asks for a fresh start:
#     sudo /usr/local/bin/moprox-dev-fresh dev --now
#
# NEVER MID-CONVERSATION. Without --now it does nothing if the session's transcript was written in
# the last IDLE_MIN minutes: a restart cuts off whatever the session is doing, and a night-time job
# the operator started is worth more than a tidy context. The timer fires three times a night, so
# a busy 03:30 is retried at 04:30 and 05:30; if all three are busy the day simply carries over.
#
# This also does the weekly recycle's job (rotating the remote-control registration: a fresh start
# is a new session id), so an instance on this timer needs no moprox-dev-cycle timer.
set -euo pipefail
i="${1:?usage: moprox-dev-fresh <dev|coach|bard|cook> [--now]}"
now="${2:-}"
S="${MOPROX_DEV_STATE_DIR:-/home/mikael/.local/state/moprox-dev}"
IDLE_MIN="${MOPROX_DEV_FRESH_IDLE_MIN:-20}"
STAMP="$S/$i.fresh-done"
say() { echo "moprox-dev-fresh $i: $*"; }

sid=$(tr -d '[:space:]' < "$S/$i.session" 2>/dev/null || true)
[ -n "$sid" ] || { say "no recorded session, nothing to refresh"; exit 0; }
tx=$(find /home/mikael/.claude/projects -maxdepth 2 -name "$sid.jsonl" -print -quit 2>/dev/null || true)
if [ "$now" != "--now" ]; then
  # One fresh start a night: the 04:30 and 05:30 firings are retries, not repeats.
  if [ -n "$(find "$STAMP" -mmin -360 -print -quit 2>/dev/null)" ]; then
    say "already refreshed in the last 6 h"; exit 0
  fi
  if [ -n "$tx" ] && [ -n "$(find "$tx" -mmin "-$IDLE_MIN" -print -quit 2>/dev/null)" ]; then
    say "session active in the last $IDLE_MIN min, not restarting it"; exit 0
  fi
  # A session nobody spoke to since its last fresh start has nothing to drop.
  if [ -n "$tx" ] && [ -e "$STAMP" ] && [ ! "$tx" -nt "$STAMP" ]; then
    say "nothing said since the last fresh start"; exit 0
  fi
fi
touch "$S/$i.fresh" "$STAMP"
chown mikael:mikael "$S/$i.fresh" "$STAMP" 2>/dev/null || true
say "restarting fresh (previous thread $sid stays on disk and searchable)"
exec systemctl restart "moprox-dev@$i"
