#!/usr/bin/env bash
# Installs the Warehouse file server as a service that starts and stops together with aisrv.
# Usage: sudo bash setup_warehouse_server.sh [--user NAME] [--no-start]
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_USER="${SUDO_USER:-$(id -un)}"
START=true
while [ $# -gt 0 ]; do
    case "$1" in
        --user) APP_USER="$2"; shift 2 ;;
        --no-start) START=false; shift ;;
        *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
done
[ "$(id -u)" -eq 0 ] || { echo "Run this with sudo." >&2; exit 1; }

BIND="$(cd "$APP_DIR" && sudo -u "$APP_USER" "${APP_DIR}/.venv/bin/python" -c '
import server_config as s
s.load_dotenv_file()
c = s.load_server_config()["server"]
print("{}:{}".format(c["host"], c["warehouse_port"]))' 2>/dev/null | tail -n 1)"
[ -n "$BIND" ] || { echo "Could not read the server settings." >&2; exit 1; }

cat << EOF > /etc/systemd/system/aisrv-warehouse.service
[Unit]
Description=DuckLakeHouse Warehouse file server
After=network.target aisrv.service
PartOf=aisrv.service

[Service]
Type=simple
User=${APP_USER}
Group=$(id -gn "$APP_USER")
WorkingDirectory=${APP_DIR}
Environment=PYTHONUNBUFFERED=1
# One thread per transfer. The log leaves out queries, because they hold the signatures of links.
ExecStart=${APP_DIR}/.venv/bin/gunicorn --workers 1 --threads 32 --worker-class gthread --bind ${BIND} --timeout 120 --keep-alive 5 --access-logfile - --access-logformat "%%(h)s %%(m)s %%(U)s %%(s)s %%(B)s" --error-logfile - warehouse_server:app
Restart=always
RestartSec=3s
NoNewPrivileges=true
LimitNOFILE=65536

[Install]
WantedBy=aisrv.service
EOF
systemctl daemon-reload
systemctl enable aisrv-warehouse.service >/dev/null 2>&1
if [ "$START" = true ]; then systemctl restart aisrv-warehouse.service; fi
echo "aisrv-warehouse.service installed on ${BIND}. It starts and stops with aisrv."
