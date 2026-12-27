#!/usr/bin/env bash
# When moprox-dev-fresh restarts a session and when it refuses, without restarting anything.
#
#   bash services/sessions/tests/test_fresh.sh
#
# A stub `systemctl` first on PATH records its argv; MOPROX_DEV_STATE_DIR and MOPROX_CLAUDE_PROJECTS
# point at a temp dir, so this never touches a live session. Never test against the live dev session.
set -u
cd "$(dirname "$0")/../../.." || exit 1
FRESH=$PWD/services/sessions/dev-fresh.sh
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
pass=0; fail=0
ok() { if [ "$1" = 1 ]; then echo "PASS  $2"; pass=$((pass+1)); else echo "FAIL  $2"; fail=$((fail+1)); fi; }

mkdir -p "$tmp/bin" "$tmp/state" "$tmp/projects/p"
cat > "$tmp/bin/systemctl" <<'FAKE'
#!/usr/bin/env bash
echo "$*" > "$FAKE_SYSTEMCTL"
FAKE
chmod +x "$tmp/bin/systemctl"
sid=11111111-2222-3333-4444-555555555555
tx="$tmp/projects/p/$sid.jsonl"
echo "$sid" > "$tmp/state/dev.session"

iso() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%S.000Z; }
msg() { printf '{"type":"%s","timestamp":"%s","message":{}}\n' "$1" "$(iso "$2")"; }
reset() { rm -f "$tmp/state/dev.fresh" "$tmp/state/dev.fresh-done" "$tmp/called"; }
run() {   # run [--now]; prints the script's output, leaves $tmp/called if it restarted
  PATH="$tmp/bin:$PATH" FAKE_SYSTEMCTL="$tmp/called" MOPROX_DEV_STATE_DIR="$tmp/state" \
    MOPROX_CLAUDE_PROJECTS="$tmp/projects" bash "$FRESH" dev "$@" 2>&1
}
restarted() { [ -f "$tmp/called" ] && grep -qx 'restart moprox-dev@dev' "$tmp/called" && echo 1 || echo 0; }
refused()   { [ ! -e "$tmp/called" ] && [ ! -e "$tmp/state/dev.fresh" ] && echo 1 || echo 0; }
now=$(date +%s)

# 1. Last message 10 h ago, file just touched (the hourly no-op touch), later bookkeeping rows.
reset
{ msg user $((now-36000)); msg assistant $((now-36000+5))
  printf '{"type":"system","timestamp":"%s"}\n' "$(iso $((now-60)))"
  printf '{"type":"bridge-session","timestamp":"%s"}\n' "$(iso $((now-30)))"
  echo 'not json'; echo '[1,2]'; } > "$tx"
touch "$tx"
out=$(run)
ok "$(restarted)" "old last message, just-touched file -> restarts ($out)"
ok "$([ -e "$tmp/state/dev.fresh" ] && echo 1 || echo 0)" "...and drops the fresh flag"

# 2. A message 5 minutes ago -> refuses.
reset
{ msg user $((now-36000)); msg assistant $((now-300)); } > "$tx"
out=$(run)
ok "$(refused)" "message 5 min ago -> refuses ($out)"
ok "$(echo "$out" | grep -q 'active in the last 20 min' && echo 1 || echo 0)" "...and says why"

# 3. Transcript with no readable message timestamp -> refuses.
reset
{ printf '{"type":"system","timestamp":"%s"}\n' "$(iso $((now-36000)))"
  echo '{"type":"user","timestamp":"garbage"}'; echo '{"type":"assistant"}'; echo 'junk'; } > "$tx"
out=$(run)
ok "$(refused)" "no readable message timestamp -> refuses ($out)"
ok "$(echo "$out" | grep -q 'no message timestamp readable' && echo 1 || echo 0)" "...and says so"

# 4. --now restarts regardless (recent message, recent stamp).
reset
msg user $((now-60)) > "$tx"; touch "$tmp/state/dev.fresh-done"
out=$(run --now)
ok "$(restarted)" "--now -> restarts regardless ($out)"

# 5. Stamp older than 6 h, only the handoff's own opening turn since -> nothing said since.
reset
touch -d "@$((now-8*3600))" "$tmp/state/dev.fresh-done"
{ msg user $((now-30*3600)); msg user $((now-8*3600+60)); msg assistant $((now-8*3600+120)); } > "$tx"
out=$(run)
ok "$(refused)" "only the handoff turn since the stamp -> refuses ($out)"
ok "$(echo "$out" | grep -q 'nothing said since' && echo 1 || echo 0)" "...as nothing said since"

# 6. Same stamp, but a real message an hour after the fresh start -> restarts.
reset
touch -d "@$((now-8*3600))" "$tmp/state/dev.fresh-done"
{ msg user $((now-8*3600+60)); msg user $((now-7*3600)); } > "$tx"
out=$(run)
ok "$(restarted)" "spoken to since the last fresh start -> restarts ($out)"

# 7. Stamp under 6 h old -> already refreshed (unchanged behaviour).
reset
touch -d "@$((now-3600))" "$tmp/state/dev.fresh-done"
msg user $((now-36000)) > "$tx"
out=$(run)
ok "$(refused)" "stamp under 6 h -> refuses ($out)"

# 8. The PTY log: archived when no copy is newer than 6 days, two copies kept; otherwise left alone.
reset
msg user $((now-36000)) > "$tx"
echo pty > "$tmp/state/dev.log"
for d in 8 15 22; do f="$tmp/state/dev.log.$(date -d "-$d days" +%Y%m%d)"; echo x > "$f"; touch -d "-$d days" "$f"; done
out=$(run)
copies() { ls "$tmp/state" | grep -c '^dev\.log\.'; }
ok "$([ "$(cat "$tmp/state/dev.log.$(date +%Y%m%d)" 2>/dev/null)" = pty ] && echo 1 || echo 0)" "last copy 8 days old -> log archived"
ok "$([ "$(copies)" = 2 ] && echo 1 || echo 0)" "...keeping two copies"
ok "$(restarted)" "...and restarts"
reset
rm -f "$tmp/state"/dev.log.*; echo x > "$tmp/state/dev.log.20200101"; touch -d '-2 days' "$tmp/state/dev.log.20200101"
out=$(run)
ok "$([ "$(copies)" = 1 ] && echo 1 || echo 0)" "last copy 2 days old -> no new one"
ok "$(restarted)" "...and restarts"

echo "$pass passed, $fail failed"
[ "$fail" = 0 ]
