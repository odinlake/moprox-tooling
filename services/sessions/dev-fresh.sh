#!/usr/bin/env bash
# moprox-dev-fresh <id> [--now] -- restart a standing session FRESH, with a lean handoff.
#
# Drops the one-shot <id>.fresh flag that dev-launch.sh consumes and restarts the unit. ON DEMAND
# ONLY since 2026-12-27: the nightly timers (dev from 2026-12-14, bard for one day) are gone, by the
# operator's decision; every session is recycled weekly by dev-cycle.sh instead. Run by hand, or by the session itself when he asks for a fresh start:
#     sudo /usr/local/bin/moprox-dev-fresh dev --now
#
# NEVER MID-CONVERSATION. Without --now it does nothing if the newest user/assistant row in the
# session's transcript is less than IDLE_MIN minutes old: a restart cuts off whatever the session is
# doing, and a night-time job the operator started is worth more than a tidy context. The timer
# fires three times a night, so a busy 03:30 is retried at 04:30 and 05:30; if all three are busy
# the day simply carries over. If a transcript exists but no message timestamp can be read from it,
# it does not restart either.
#
# Not the transcript's mtime: the running claude process re-touches its transcript once an hour
# without writing a byte (measured 2026-12-15, dev at :22 every hour), so an mtime test refused
# every night's 03:30/04:30/05:30 firing. Bookkeeping rows (system, bridge-session, ...) are not
# conversation either, so only `user` and `assistant` rows count.
#
# This also does the weekly recycle's job (rotating the remote-control registration: a fresh start
# is a new session id) and archives the PTY log once a week, so an instance on this timer needs no
# moprox-dev-cycle timer.
set -euo pipefail
i="${1:?usage: moprox-dev-fresh <dev|coach|bard|cook|secretary> [--now]}"
now="${2:-}"
S="${MOPROX_DEV_STATE_DIR:-/home/mikael/.local/state/moprox-dev}"
IDLE_MIN="${MOPROX_DEV_FRESH_IDLE_MIN:-20}"
# A fresh start submits the lean handoff as its first prompt, so its own opening turn lands just
# after STAMP; messages within this many minutes of STAMP do not count as "said since".
GRACE_MIN="${MOPROX_DEV_FRESH_GRACE_MIN:-15}"
PROJECTS="${MOPROX_CLAUDE_PROJECTS:-/home/mikael/.claude/projects}"
STAMP="$S/$i.fresh-done"
say() { echo "moprox-dev-fresh $i: $*"; }

sid=$(tr -d '[:space:]' < "$S/$i.session" 2>/dev/null || true)
[ -n "$sid" ] || { say "no recorded session, nothing to refresh"; exit 0; }
tx=$(find "$PROJECTS" -maxdepth 2 -name "$sid.jsonl" -print -quit 2>/dev/null || true)
if [ "$now" != "--now" ]; then
  # One fresh start a night: the 04:30 and 05:30 firings are retries, not repeats.
  if [ -n "$(find "$STAMP" -mmin -360 -print -quit 2>/dev/null)" ]; then
    say "already refreshed in the last 6 h"; exit 0
  fi
  if [ -n "$tx" ]; then
    # Epoch of the newest user/assistant row; empty if none can be read.
    last=$(python3 - "$tx" <<'PY'
import json, sys
from datetime import datetime
best = None
with open(sys.argv[1], errors="replace") as f:
    for line in f:
        try:
            r = json.loads(line)
        except ValueError:
            continue  # a torn or non-JSON line is not a message; skipping it is the intent
        if not isinstance(r, dict) or r.get("type") not in ("user", "assistant"):
            continue
        try:
            t = datetime.fromisoformat(str(r["timestamp"]).replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):
            continue  # a message row without a usable timestamp; all-missing is caught below
        best = t if best is None or t > best else best
if best is not None:
    print(int(best))
PY
) || last=""
    if [ -z "$last" ]; then
      echo "<4>$(say "no message timestamp readable in $tx, not restarting (never cut off a conversation)")"; exit 0
    fi
    if [ $(( $(date +%s) - last )) -lt $(( IDLE_MIN * 60 )) ]; then
      say "session active in the last $IDLE_MIN min (last message $(date -u -d "@$last" +%FT%TZ)), not restarting it"; exit 0
    fi
    # A session nobody spoke to since its last fresh start has nothing to drop.
    if [ -e "$STAMP" ] && [ "$last" -le $(( $(stat -c %Y "$STAMP") + GRACE_MIN * 60 )) ]; then
      say "nothing said since the last fresh start"; exit 0
    fi
  fi
fi
# `script` truncates the PTY log on every start. Keep a dated copy as dev-cycle.sh does, at most one a
# week, and the two newest. Never a reason not to restart, but a failed copy is reported.
L="$S/$i.log"
if [ -s "$L" ] && [ -z "$(find "$S" -maxdepth 1 -name "$i.log.[0-9]*" -newermt '-6 days' -print -quit)" ]; then
  cp -f "$L" "$L.$(date +%Y%m%d)" || echo "<4>$(say "could not archive $L")"
  { ls -1t "$L".[0-9]* 2>/dev/null || true; } | tail -n +3 | xargs -r rm -f
fi
touch "$S/$i.fresh" "$STAMP"
chown mikael:mikael "$S/$i.fresh" "$STAMP" 2>/dev/null || true
say "restarting fresh (previous thread $sid stays on disk and searchable)"
exec systemctl restart "moprox-dev@$i"
