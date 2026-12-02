#!/usr/bin/env bash
# Install the calltx systemd units and logrotate config (run as root).
#
#   sudo bash deploy/install_units.sh CPANEL_USER [APP_DIR] [VENV_DIR] [CPU_QUOTA]
#
#   CPANEL_USER  the cPanel account that owns the project (required)
#   APP_DIR      project folder            (default: /home/CPANEL_USER/calltx)
#   VENV_DIR     Python virtualenv folder   (default: APP_DIR/venv)
#   CPU_QUOTA    worker CPU cap, e.g. 400%  (default: 400% = 4 cores)
#
# Safe to run again (e.g. after `git pull`): it rewrites the units and reloads systemd.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then echo "Run as root (sudo)." >&2; exit 1; fi
CPANEL_USER="${1:-}"
if [[ -z "$CPANEL_USER" ]]; then sed -n '2,12p' "$0"; exit 1; fi
APP_DIR="${2:-/home/$CPANEL_USER/calltx}"
VENV_DIR="${3:-$APP_DIR/venv}"
CPU_QUOTA="${4:-400%}"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

id "$CPANEL_USER" >/dev/null 2>&1 || { echo "No such user: $CPANEL_USER" >&2; exit 1; }
[[ -f "$APP_DIR/scripts/worker.py" ]] || { echo "Not the project folder: $APP_DIR" >&2; exit 1; }
[[ -x "$VENV_DIR/bin/python" ]] || { echo "No Python virtualenv at: $VENV_DIR" >&2; exit 1; }
[[ -f "$APP_DIR/.env" ]] || { echo "Create $APP_DIR/.env first (cp .env.example .env)." >&2; exit 1; }
case "$APP_DIR" in */public_html|*/public_html/*) echo "The project must live OUTSIDE public_html." >&2; exit 1;; esac
[[ "$CPU_QUOTA" =~ ^[0-9]+%$ ]] || { echo "CPU_QUOTA must look like 400%" >&2; exit 1; }

perms=$(stat -c '%a' "$APP_DIR/.env")
if [[ "$perms" != "600" && "$perms" != "400" ]]; then
  echo "Fixing .env permissions ($perms -> 600)"; chmod 600 "$APP_DIR/.env"
fi
chown "$CPANEL_USER:$CPANEL_USER" "$APP_DIR/.env"
install -d -o "$CPANEL_USER" -g "$CPANEL_USER" -m 0700 "$APP_DIR/logs" "$APP_DIR/storage" \
  "$APP_DIR/storage/audio" "$APP_DIR/storage/transcripts"

render() {  # file -> stdout with placeholders replaced
  sed -e "s#CPANEL_USER#${CPANEL_USER}#g" -e "s#VENV_DIR#${VENV_DIR}#g" \
      -e "s#APP_DIR#${APP_DIR}#g" -e "s#CPU_QUOTA#${CPU_QUOTA}#g" "$1"
}
for unit in calltx-worker.service calltx-poll.service calltx-poll.timer calltx-catchup.service calltx-catchup.timer; do
  render "$SRC/$unit" > "/etc/systemd/system/$unit"
  chmod 0644 "/etc/systemd/system/$unit"
done
render "$SRC/calltx.logrotate" > /etc/logrotate.d/calltx
chmod 0644 /etc/logrotate.d/calltx

systemctl daemon-reload
systemctl enable --now calltx-worker.service calltx-poll.timer calltx-catchup.timer
systemctl --no-pager --lines=0 status calltx-worker.service calltx-poll.timer calltx-catchup.timer || true
echo
echo "Installed. Useful commands:"
echo "  systemctl list-timers 'calltx-*'          # next poll / catch-up"
echo "  journalctl -u calltx-worker -f            # live worker output"
echo "  tail -f $APP_DIR/logs/worker.log          # worker log file (also poll.log, catchup.log, dashboard.log)"
echo "  systemctl restart calltx-worker           # after an update"
