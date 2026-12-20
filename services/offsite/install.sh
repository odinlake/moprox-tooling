#!/usr/bin/env bash
# Install/refresh offsite-check on claude-dev. Idempotent. Install only once the bucket is set up
# (moprox-homelab services/aws/offsite-setup.sh + host/offsite.sh), or it raises an incident a day.
set -Eeuo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PROD="${PROD:-/opt/moprox-tooling}"
[ -f "$PROD/services/offsite/check.py" ] || sudo systemctl start tooling-pull.service
[ -f "$PROD/services/offsite/check.py" ] || { echo "check.py not deployed to $PROD: push first" >&2; exit 1; }
sudo install -o root -g root -m0644 "$HERE/offsite-check.service" /etc/systemd/system/offsite-check.service
sudo install -o root -g root -m0644 "$HERE/offsite-check.timer"   /etc/systemd/system/offsite-check.timer
sudo systemctl daemon-reload
# First install only: take the setup's own CloudTrail changes as reviewed, so day one is not an alarm.
[ -f "$HOME/.local/state/offsite-check.json" ] || python3 "$PROD/services/offsite/check.py" --accept-changes
sudo systemctl start offsite-check.service && echo "first run clean" || echo "first run reported problems: journalctl -u offsite-check -n 30" >&2
sudo systemctl enable --now offsite-check.timer
