#!/usr/bin/env bash
# ==============================================================================
# DuckLake Local CA Client Installer
# ==============================================================================
# Installs the Local Root CA certificate (ca.crt) and optional tokenized
# client/server key bundle into ~/.ssl/<app> or ~/.postgresql/.
#
# Quick one-liner via curl | bash (served directly by DuckLake):
#   curl -fsSL https://ducklake.lab.<your-domain>/local-ca/install.sh | bash
#   curl -fsSL https://ducklake.lab.<your-domain>/local-ca/install.sh | bash -s -- --system --postgres
#   curl -fsSL "https://ducklake.lab.<your-domain>/local-ca/install.sh?token=<TOKEN>" | bash
#
# Standalone script usage:
#   ./install_ca_client.sh --server https://ducklake.lab.<your-domain> [--token <TOKEN>] [--dir ~/.ssl/app] [--postgres] [--system]
# ==============================================================================

set -euo pipefail

SERVER_URL="${CA_SERVER_URL:-http://127.0.0.1:5000}"
TOKEN="${CA_INSTALL_TOKEN:-}"
TARGET_DIR="${CA_INSTALL_DIR:-}"
INSTALL_SYSTEM=0
INSTALL_POSTGRES=0

print_help() {
    cat << EOF
DuckLake Local CA Client Installer

Usage: $0 [OPTIONS]

Options:
  --server <url>    DuckLake server base URL (default: $SERVER_URL)
  --token <token>   Optional one-time/short-lived install token from Local CA tab
  --dir <path>      Target directory (default: ~/.ssl/local-ca or cert's install_dir)
  --postgres        Also populate ~/.postgresql/{root.crt,postgresql.crt,postgresql.key}
  --system          Also install ca.crt into the OS system CA trust store (uses sudo)
  -h, --help        Display this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --server)   SERVER_URL="${2%/}"; shift 2 ;;
        --token)    TOKEN="$2"; shift 2 ;;
        --dir)      TARGET_DIR="$2"; shift 2 ;;
        --postgres) INSTALL_POSTGRES=1; shift ;;
        --system)   INSTALL_SYSTEM=1; shift ;;
        -h|--help)  print_help; exit 0 ;;
        *)          echo "[ERROR] Unknown option: $1" >&2; print_help; exit 1 ;;
    esac
done

INSTALL_URL="${SERVER_URL}/local-ca/install.sh"
if [[ -n "$TOKEN" ]]; then
    INSTALL_URL="${INSTALL_URL}?token=${TOKEN}"
fi

PASS_ARGS=()
[[ -n "$TARGET_DIR" ]] && PASS_ARGS+=(--dir "$TARGET_DIR")
[[ "$INSTALL_POSTGRES" == "1" ]] && PASS_ARGS+=(--postgres)
[[ "$INSTALL_SYSTEM" == "1" ]] && PASS_ARGS+=(--system)

curl -fsSL "$INSTALL_URL" | bash -s -- "${PASS_ARGS[@]}"
