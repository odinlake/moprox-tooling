#!/usr/bin/env bash
# Install/refresh books-web on claude-dev. Idempotent; uses sudo. Run after the commit has reached
# /opt/moprox-tooling (sudo systemctl start tooling-pull.service).
set -Eeuo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
sudo install -o root -g root -m0600 "$HERE/nftables-booksweb.conf" /etc/nftables-booksweb.conf
sudo install -o root -g root -m0644 "$HERE/booksweb-gate.service"  /etc/systemd/system/booksweb-gate.service
sudo install -o root -g root -m0644 "$HERE/books-web.service"      /etc/systemd/system/books-web.service
sudo systemctl daemon-reload
sudo systemctl enable --now booksweb-gate.service
sudo systemctl reload booksweb-gate.service
sudo systemctl enable books-web.service >/dev/null
sudo systemctl restart books-web.service
sleep 2
echo "gate:      $(systemctl is-active booksweb-gate.service)"
echo "books-web: $(systemctl is-active books-web.service)"
curl -sf -o /dev/null -w "local:     HTTP %{http_code}\n" http://127.0.0.1:8037/api/list || echo "local:     FAIL"
