#!/usr/bin/env bash
# Install/refresh the topics lookup on claude-dev. Idempotent; uses sudo for the units.
# Same order as binremind/install.sh: prove the payload is deployed BEFORE enabling the timer.
set -Eeuo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PROD="${PROD:-/opt/moprox-tooling}"
PAYLOAD="$PROD/services/threads/topics.py"

if [ ! -f "$PAYLOAD" ]; then
  echo "payload absent from $PROD: deploying first"
  sudo systemctl start tooling-pull.service || true
fi
if [ ! -f "$PAYLOAD" ]; then
  echo "REFUSING to enable topics-build.timer: $PAYLOAD still missing after a deploy." >&2
  exit 1
fi

sudo install -o root -g root -m0644 "$HERE/systemd/topics-build.service" /etc/systemd/system/topics-build.service
sudo install -o root -g root -m0644 "$HERE/systemd/topics-build.timer"   /etc/systemd/system/topics-build.timer
sudo systemctl daemon-reload
sudo systemctl enable --now topics-build.timer
ln -sf "$PROD/services/threads/topics" /home/mikael/.local/bin/topics

echo "--- verify ---"
/usr/bin/python3 "$PAYLOAD" --build --dry-run | tail -1
/home/mikael/.local/bin/topics --days 1 | head -1
systemctl list-timers topics-build.timer --no-pager | head -2
