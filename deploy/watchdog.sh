#!/usr/bin/env bash
# Health watchdog, run from cron every few minutes. Catches what systemd's own
# Restart=always cannot: the gunicorn process is alive (so systemd sees nothing
# wrong) but hung — a DB deadlock, exhausted worker pool, etc. — and never
# actually exits for systemd to restart it. This forces that restart.
set -uo pipefail

code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 -H 'X-Forwarded-Proto: https' http://127.0.0.1:8001/healthz/ 2>/dev/null)

if [ "$code" != "200" ]; then
  logger -t wms-watchdog "healthz returned '${code:-no response}' — restarting wms"
  sudo systemctl restart wms
fi
