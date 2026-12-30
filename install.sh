#!/usr/bin/env bash
# ==============================================================================
# DuckLakeHouse - Automated Installer
# ==============================================================================
# Sets up a complete, production-ready DuckLake Analytical Server and Local AI
# Engine with PostgreSQL metadata store, Parquet lake storage, Gunicorn WSGI,
# and systemd service management.
#
# Supported Architectures: riscv64, aarch64, x86_64
# Supported OS: Ubuntu 24.04+ / Debian 12+
# ==============================================================================

set -euo pipefail

# --- Color definitions ---
C_RESET="\033[0m"
C_BOLD="\033[1m"
C_GREEN="\033[32m"
C_BLUE="\033[34m"
C_YELLOW="\033[33m"
C_RED="\033[31m"
C_CYAN="\033[36m"

log_info()    { echo -e "${C_BLUE}${C_BOLD}[INFO]${C_RESET} $*"; }
log_success() { echo -e "${C_GREEN}${C_BOLD}[SUCCESS]${C_RESET} $*"; }
log_warn()    { echo -e "${C_YELLOW}${C_BOLD}[WARN]${C_RESET} $*"; }
log_error()   { echo -e "${C_RED}${C_BOLD}[ERROR]${C_RESET} $*"; }

# --- Ensure execution directory ---
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# --- Determine Real Invoking User ---
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
    APP_USER="$SUDO_USER"
else
    APP_USER="$(id -un)"
fi
APP_GROUP="$(id -gn "$APP_USER")"
APP_HOME="$(eval echo "~$APP_USER")"

# --- Default Settings ---
INSTALL_SERVICE=true
SERVER_PORT=5000
SERVER_HOST="0.0.0.0"
DUCKLAKE_SILVER_DIR="/srv/DuckLakeSilver"
DUCKLAKE_GOLD_DIR="/srv/DuckLakeGold"
WAREHOUSE_DIR="/srv/Warehouse"
DB_USER="$APP_USER"
DB_NAME="$APP_USER"
PG_NETWORK_MODE="trusted_network"
PG_ALLOWED_CIDR="10.0.2.0/24"
PG_REMOTE_HOST=""
PG_REMOTE_PORT=5432
DB_USER_SET=""
MEMORY_LIMIT="1GB"
THREADS=4
START_AT_BOOT=false
WITH_ADGUARD=false
ADGUARD_DOMAIN=""
WITH_CA=false
CA_DOMAIN=""

# --- Parse Arguments ---
print_help() {
    cat << EOF
DuckLakeHouse Installer

Usage: $0 [OPTIONS]

Options:
  --user <name>               Target Linux & Postgres user (default: $APP_USER)
  --db-name <name>            Postgres metadata database name (default: $DB_NAME)
  --port <port>               HTTP server listening port (default: $SERVER_PORT)
  --ducklake-silver-dir <p>   DuckLake Silver Parquet dir (default: $DUCKLAKE_SILVER_DIR)
  --ducklake-gold-dir <p>     DuckLake Gold Parquet dir (default: $DUCKLAKE_GOLD_DIR)
  --ducklake-dir <p>          Alias for --ducklake-silver-dir
  --warehouse-dir <path>      Bronze raw warehouse directory (default: $WAREHOUSE_DIR)
  --pg-mode <mode>            PostgreSQL access mode: local | trusted_network | mtls (default: $PG_NETWORK_MODE)
  --pg-cidr <cidr>            Trusted cluster CIDR for PostgreSQL (default: $PG_ALLOWED_CIDR)
  --remote-postgres <host>    Use PostgreSQL on another machine; none is installed or changed on this one.
                              Asks for its password, or takes it from the PG_PASSWORD environment variable
  --remote-postgres-port <p>  Its port (default: $PG_REMOTE_PORT)
  --db-user <name>            Postgres user, if it isn't the Linux user
  --memory <size>             Memory limit for queries (default: $MEMORY_LIMIT)
  --threads <n>               Requests the server answers at the same time (default: $THREADS)
  --start-at-boot             Start the server at boot
  --with-adguard              Also install & configure AdGuard Home (optional DNS blocker/cache)
  --adguard-domain <dom>      Optional home lab domain for AdGuard DNS rewrites (implies --with-adguard)
  --with-ca                   Also install & configure CA/TLS reverse proxy (Caddy + acme.sh)
  --ca-domain <dom>           Base lab domain for wildcard certs (implies --with-ca)
  --no-service                Skip creating & starting systemd ducklakehouse.service
  --help                      Display this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --user)
            APP_USER="$2"
            APP_GROUP="$(id -gn "$APP_USER" 2>/dev/null || echo "$APP_USER")"
            shift 2 ;;
        --db-name)
            DB_NAME="$2"
            shift 2 ;;
        --port)
            SERVER_PORT="$2"
            shift 2 ;;
        --ducklake-silver-dir|--ducklake-dir)
            DUCKLAKE_SILVER_DIR="$2"
            shift 2 ;;
        --ducklake-gold-dir)
            DUCKLAKE_GOLD_DIR="$2"
            shift 2 ;;
        --warehouse-dir)
            WAREHOUSE_DIR="$2"
            shift 2 ;;
        --pg-mode)
            PG_NETWORK_MODE="$2"
            shift 2 ;;
        --pg-cidr)
            PG_ALLOWED_CIDR="$2"
            shift 2 ;;
        --remote-postgres)
            PG_REMOTE_HOST="$2"
            shift 2 ;;
        --remote-postgres-port)
            PG_REMOTE_PORT="$2"
            shift 2 ;;
        --db-user)
            DB_USER_SET="$2"
            shift 2 ;;
        --memory)
            MEMORY_LIMIT="$2"
            shift 2 ;;
        --threads)
            THREADS="$2"
            shift 2 ;;
        --start-at-boot)
            START_AT_BOOT=true
            shift ;;
        --with-adguard)
            WITH_ADGUARD=true
            shift ;;
        --adguard-domain)
            WITH_ADGUARD=true
            ADGUARD_DOMAIN="$2"
            shift 2 ;;
        --with-ca)
            WITH_CA=true
            shift ;;
        --ca-domain)
            WITH_CA=true
            CA_DOMAIN="$2"
            shift 2 ;;
        --no-service)
            INSTALL_SERVICE=false
            shift ;;
        -h|--help)
            print_help
            exit 0 ;;
        *)
            log_error "Unknown option: $1"
            print_help
            exit 1 ;;
    esac
done
DB_USER="${DB_USER_SET:-$DB_USER}"
# These end up in settings files and SQL
for value in "$DB_USER" "$DB_NAME" "$PG_REMOTE_HOST" "$PG_REMOTE_PORT" "$MEMORY_LIMIT" "$THREADS"; do
    if [[ ! "$value" =~ ^[A-Za-z0-9._:-]*$ ]]; then
        log_error "Not a valid value: $value"
        exit 1
    fi
done

echo -e "${C_CYAN}${C_BOLD}"
echo "=================================================================="
echo "    🦆 DuckLakeHouse Installer"
echo "=================================================================="
echo -e "${C_RESET}"
log_info "Target User     : ${C_BOLD}${APP_USER}:${APP_GROUP}${C_RESET}"
log_info "Project Root    : ${C_BOLD}${SCRIPT_DIR}${C_RESET}"
log_info "Silver Path     : ${C_BOLD}${DUCKLAKE_SILVER_DIR}${C_RESET}"
log_info "Gold Path       : ${C_BOLD}${DUCKLAKE_GOLD_DIR}${C_RESET}"
log_info "Bronze Path     : ${C_BOLD}${WAREHOUSE_DIR}${C_RESET}"
log_info "Database Target : ${C_BOLD}${DB_USER}@${PG_REMOTE_HOST:-localhost}/${DB_NAME} (mode=${PG_NETWORK_MODE})${C_RESET}"
log_info "Service Port    : ${C_BOLD}${SERVER_PORT}${C_RESET}"
echo ""

# --- Self-elevate for root operations if needed ---
if [ "$(id -u)" -ne 0 ]; then
    log_info "Requesting sudo permissions for system package & storage setup..."
    exec sudo --preserve-env=PG_PASSWORD bash "$0" \
        --user "$APP_USER" \
        --db-name "$DB_NAME" \
        --port "$SERVER_PORT" \
        --ducklake-silver-dir "$DUCKLAKE_SILVER_DIR" \
        --ducklake-gold-dir "$DUCKLAKE_GOLD_DIR" \
        --warehouse-dir "$WAREHOUSE_DIR" \
        --pg-mode "$PG_NETWORK_MODE" \
        --pg-cidr "$PG_ALLOWED_CIDR" \
        --db-user "$DB_USER" \
        --memory "$MEMORY_LIMIT" \
        --threads "$THREADS" \
        --remote-postgres-port "$PG_REMOTE_PORT" \
        $([ -n "$PG_REMOTE_HOST" ] && echo "--remote-postgres" "$PG_REMOTE_HOST") \
        $([ "$START_AT_BOOT" = true ] && echo "--start-at-boot") \
        $([ "$WITH_ADGUARD" = true ] && echo "--with-adguard") \
        $([ -n "$ADGUARD_DOMAIN" ] && echo "--adguard-domain" "$ADGUARD_DOMAIN") \
        $([ "$WITH_CA" = true ] && echo "--with-ca") \
        $([ -n "$CA_DOMAIN" ] && echo "--ca-domain" "$CA_DOMAIN") \
        $([ "$INSTALL_SERVICE" = false ] && echo "--no-service")
fi

# ==============================================================================
# Step 1: Detect Architecture & System
# ==============================================================================
ARCH="$(uname -m)"
log_info "Detected system architecture: ${C_BOLD}${ARCH}${C_RESET}"

if [ ! -f /etc/os-release ]; then
    log_error "Unsupported OS. Debian or Ubuntu Linux required."
    exit 1
fi
. /etc/os-release
log_info "Detected OS: ${C_BOLD}${PRETTY_NAME}${C_RESET}"

# ==============================================================================
# Step 2: Install System Packages
# ==============================================================================
log_info "Updating apt package lists..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq

log_info "Installing core system packages and build tools..."
if [ -n "$PG_REMOTE_HOST" ]; then
    PG_PACKAGES=(postgresql-client)
else
    PG_PACKAGES=(postgresql postgresql-contrib)
fi
apt-get install -y -qq \
    python3 \
    python3-venv \
    python3-dev \
    build-essential \
    "${PG_PACKAGES[@]}" \
    libpq-dev \
    curl \
    git \
    jq \
    rsync \
    ca-certificates

log_success "System packages installed successfully."

# A server elsewhere must be reachable before anything here is set up
if [ -n "$PG_REMOTE_HOST" ]; then
    if [ -z "${PG_PASSWORD:-}" ] && [ -f "${SCRIPT_DIR}/.env" ]; then
        PG_PASSWORD="$(sed -n 's/^PG_PASSWORD=//p' "${SCRIPT_DIR}/.env" | tail -n 1)"
    fi
    if [ -z "${PG_PASSWORD:-}" ] && [ -t 0 ]; then
        read -rsp "Password of PostgreSQL user '${DB_USER}' on ${PG_REMOTE_HOST}: " PG_PASSWORD
        echo ""
    fi
    if ! PGPASSWORD="${PG_PASSWORD:-}" PGCONNECT_TIMEOUT=10 psql -w -h "$PG_REMOTE_HOST" -p "$PG_REMOTE_PORT" -U "$DB_USER" -d "$DB_NAME" -c "SELECT 1" >/dev/null; then
        log_error "Could not sign in to database '${DB_NAME}' on ${PG_REMOTE_HOST}:${PG_REMOTE_PORT} as '${DB_USER}'."
        exit 1
    fi
    log_success "PostgreSQL on ${PG_REMOTE_HOST} answers."
fi

# ==============================================================================
# Step 3: Setup Medallion Storage Directories (Bronze / Silver / Gold)
# ==============================================================================
log_info "Configuring Medallion storage directories..."

# Safely rename legacy /srv/DuckLake -> /srv/DuckLakeSilver if Silver does not exist yet
if [ -d "/srv/DuckLake" ] && [ ! -e "$DUCKLAKE_SILVER_DIR" ]; then
    mv /srv/DuckLake "$DUCKLAKE_SILVER_DIR"
    log_success "Renamed legacy /srv/DuckLake -> ${DUCKLAKE_SILVER_DIR}"
fi

mkdir -p "$DUCKLAKE_SILVER_DIR" "$DUCKLAKE_GOLD_DIR" "${WAREHOUSE_DIR}/default" "${SCRIPT_DIR}/database"
chown -R "${APP_USER}:${APP_GROUP}" "$DUCKLAKE_SILVER_DIR" "$DUCKLAKE_GOLD_DIR" "${WAREHOUSE_DIR}/default" "${SCRIPT_DIR}/database"
chown "${APP_USER}:${APP_GROUP}" "$WAREHOUSE_DIR"
chmod 775 "$DUCKLAKE_SILVER_DIR" "$DUCKLAKE_GOLD_DIR" "$WAREHOUSE_DIR" "${WAREHOUSE_DIR}/default" "${SCRIPT_DIR}/database"

# Clean up legacy typo symlink /srv/Wearhouse if present (preserve valid drive mounts/symlinks inside /srv/Warehouse)
if [ -L "/srv/Wearhouse" ]; then
    rm -f /srv/Wearhouse
    log_info "Removed legacy /srv/Wearhouse symlink."
fi

log_success "Medallion storage initialized: Silver=${DUCKLAKE_SILVER_DIR}, Gold=${DUCKLAKE_GOLD_DIR}, Bronze=${WAREHOUSE_DIR}"

# ==============================================================================
# Step 4: Configure PostgreSQL Metadata Store (Local-Only / DuckLake Exclusive)
# ==============================================================================
if [ -z "$PG_REMOTE_HOST" ]; then
log_info "Configuring PostgreSQL service for local-only DuckLake access..."
systemctl start postgresql
systemctl enable postgresql

# Create PostgreSQL database user if missing
if ! sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='${DB_USER}'" | grep -q 1; then
    log_info "Creating PostgreSQL user '${DB_USER}'..."
    sudo -u postgres createuser -s "${DB_USER}"
    log_success "Created PostgreSQL user '${DB_USER}'"
else
    log_info "PostgreSQL user '${DB_USER}' already exists."
fi

# Create PostgreSQL database if missing
if ! sudo -u postgres psql -lqt | cut -d \| -f 1 | grep -qw "${DB_NAME}"; then
    log_info "Creating PostgreSQL database '${DB_NAME}'..."
    sudo -u postgres createdb -O "${DB_USER}" "${DB_NAME}"
    log_success "Created PostgreSQL database '${DB_NAME}'"
else
    log_info "PostgreSQL database '${DB_NAME}' already exists."
fi

# Configure PostgreSQL access mode (local | trusted_network | mtls)
PG_CONF_DIR=$(find /etc/postgresql -maxdepth 2 -type d -name main 2>/dev/null | sort -V | tail -n 1 || true)
if [ -n "$PG_CONF_DIR" ] && [ -f "${PG_CONF_DIR}/postgresql.conf" ] && [ -f "${PG_CONF_DIR}/pg_hba.conf" ]; then
    if [ "$PG_NETWORK_MODE" = "local" ]; then
        PG_LISTEN="localhost"
    else
        PG_LISTEN="*"
    fi

    if grep -qE "^#*listen_addresses\s*=" "${PG_CONF_DIR}/postgresql.conf"; then
        sed -i "s|^#*listen_addresses\s*=.*|listen_addresses = '${PG_LISTEN}'|" "${PG_CONF_DIR}/postgresql.conf"
    else
        echo "listen_addresses = '${PG_LISTEN}'" >> "${PG_CONF_DIR}/postgresql.conf"
    fi

    if [ "$PG_NETWORK_MODE" = "mtls" ] && [ -f "/etc/postgresql/ssl/cert.pem" ] && [ -f "/etc/postgresql/ssl/privkey.pem" ]; then
        sed -i "s|^#*ssl\s*=.*|ssl = on|" "${PG_CONF_DIR}/postgresql.conf"
        grep -qE "^ssl_ca_file" "${PG_CONF_DIR}/postgresql.conf" || echo "ssl_ca_file = '/etc/postgresql/ssl/ca.crt'" >> "${PG_CONF_DIR}/postgresql.conf"
        grep -qE "^ssl_cert_file" "${PG_CONF_DIR}/postgresql.conf" || echo "ssl_cert_file = '/etc/postgresql/ssl/cert.pem'" >> "${PG_CONF_DIR}/postgresql.conf"
        grep -qE "^ssl_key_file" "${PG_CONF_DIR}/postgresql.conf" || echo "ssl_key_file = '/etc/postgresql/ssl/privkey.pem'" >> "${PG_CONF_DIR}/postgresql.conf"
    fi

    if [ ! -f "${PG_CONF_DIR}/pg_hba.conf.orig" ]; then
        cp "${PG_CONF_DIR}/pg_hba.conf" "${PG_CONF_DIR}/pg_hba.conf.orig"
    fi

    if [ "$PG_NETWORK_MODE" = "mtls" ]; then
        cat << EOF > "${PG_CONF_DIR}/pg_hba.conf"
# PostgreSQL Client Authentication (mTLS Mode)
# Note: If PgBouncer is used in front of PostgreSQL, configure pool_mode = session.
# TYPE  DATABASE        USER            ADDRESS                 METHOD
local   all             postgres                                peer
local   all             ${DB_USER}                              peer
hostssl all             ${DB_USER}      127.0.0.1/32            cert
hostssl all             ${DB_USER}      ::1/128                 cert
hostssl all             ${DB_USER}      ${PG_ALLOWED_CIDR}      cert
# Accounts of projects (POST /projects/setup), each only to the database of the same name
hostssl sameuser        +project_apps   ${PG_ALLOWED_CIDR}      scram-sha-256 clientcert=verify-ca
EOF
    elif [ "$PG_NETWORK_MODE" = "trusted_network" ]; then
        cat << EOF > "${PG_CONF_DIR}/pg_hba.conf"
# PostgreSQL Client Authentication (Trusted Network Mode - pre-SSL certs)
# Note: If PgBouncer is used in front of PostgreSQL, configure pool_mode = session.
# TYPE  DATABASE        USER            ADDRESS                 METHOD
local   all             postgres                                peer
local   all             ${DB_USER}                              peer
host    all             ${DB_USER}      127.0.0.1/32            scram-sha-256
host    all             ${DB_USER}      ::1/128                 scram-sha-256
host    all             ${DB_USER}      ${PG_ALLOWED_CIDR}      scram-sha-256
# Accounts of projects (POST /projects/setup), each only to the database of the same name
host    sameuser        +project_apps   127.0.0.1/32            scram-sha-256
host    sameuser        +project_apps   ${PG_ALLOWED_CIDR}      scram-sha-256
EOF
    else
        cat << EOF > "${PG_CONF_DIR}/pg_hba.conf"
# PostgreSQL Client Authentication (Local-Only Mode)
# TYPE  DATABASE        USER            ADDRESS                 METHOD
local   all             postgres                                peer
local   all             ${DB_USER}                              peer
host    all             ${DB_USER}      127.0.0.1/32            scram-sha-256
host    all             ${DB_USER}      ::1/128                 scram-sha-256
# Accounts of projects (POST /projects/setup), each only to the database of the same name
host    sameuser        +project_apps   127.0.0.1/32            scram-sha-256
EOF
    fi
    chmod 640 "${PG_CONF_DIR}/pg_hba.conf"
    chown postgres:postgres "${PG_CONF_DIR}/pg_hba.conf"

    systemctl restart postgresql
    log_success "PostgreSQL configured (${PG_CONF_DIR}, mode=${PG_NETWORK_MODE})."
fi

# Harden firewall if iptables is present
if command -v iptables >/dev/null 2>&1; then
    iptables -D INPUT ! -i lo -p tcp --dport 5432 -j DROP 2>/dev/null || true
    iptables -D INPUT -i wlan0 -p tcp --dport 5432 -j DROP 2>/dev/null || true
    if [ "$PG_NETWORK_MODE" = "local" ]; then
        iptables -I INPUT ! -i lo -p tcp --dport 5432 -j DROP 2>/dev/null || true
    else
        # Allow trusted cluster subnet / loopback and drop WAN (wlan0) port 5432
        iptables -I INPUT -i wlan0 -p tcp --dport 5432 -j DROP 2>/dev/null || true
    fi
    if command -v netfilter-persistent >/dev/null 2>&1; then
        netfilter-persistent save >/dev/null 2>&1 || true
    fi
fi

# Verify local peer socket authentication
if sudo -u "${APP_USER}" psql -d "${DB_NAME}" -c "SELECT 1" >/dev/null 2>&1; then
    log_success "PostgreSQL peer authentication verified for user '${APP_USER}'."
else
    log_warn "Direct peer auth test was non-zero; ensuring local socket access..."
fi
fi  # no --remote-postgres

# ==============================================================================
# Step 5: Setup Python Virtual Environment & Dependencies
# ==============================================================================
VENV_DIR="${SCRIPT_DIR}/.venv"
log_info "Setting up Python virtual environment in ${C_BOLD}${VENV_DIR}${C_RESET}..."

# Check if uv is available for blazing fast package installation on RISC-V
# With its full path, because sudo doesn't look in the user's own folders
UV="$(command -v uv || true)"
if [ -z "$UV" ] && [ -x "${APP_HOME}/.local/bin/uv" ]; then
    UV="${APP_HOME}/.local/bin/uv"
fi

# Create venv if missing
if [ ! -d "$VENV_DIR" ]; then
    if [ -n "$UV" ]; then
        log_info "Creating virtual environment using uv..."
        sudo -u "${APP_USER}" "$UV" venv "$VENV_DIR" --python python3
    else
        log_info "Creating virtual environment using python3-venv..."
        sudo -u "${APP_USER}" python3 -m venv "$VENV_DIR"
    fi
fi

# Install dependencies (DuckDB >= 2.0.0; on riscv64 ensure swap is active if building from source)
log_info "Installing Python dependencies (DuckDB>=2.0.0, Flask, Gunicorn, psycopg, pandas)..."
if [ -n "$UV" ]; then
    sudo -u "${APP_USER}" "$UV" pip install --python "${VENV_DIR}/bin/python" -r "${SCRIPT_DIR}/requirements.txt"
else
    sudo -u "${APP_USER}" "${VENV_DIR}/bin/pip" install --upgrade pip -q
    sudo -u "${APP_USER}" "${VENV_DIR}/bin/pip" install -r "${SCRIPT_DIR}/requirements.txt" -q
fi
log_success "Python dependencies installed successfully."

# Ensure DuckDB ducklake & postgres extensions are installed for APP_USER
log_info "Verifying DuckDB extensions (ducklake, postgres, httpfs)..."
sudo -u "${APP_USER}" "${VENV_DIR}/bin/python" -c "
import duckdb
c = duckdb.connect(':memory:')
for ext in ('ducklake', 'postgres', 'httpfs'):  # httpfs: only for helping other servers
    try:
        c.execute(f'INSTALL {ext}; LOAD {ext};')
        print(f'[OK] DuckDB extension {ext} ready (duckdb {duckdb.__version__})')
    except Exception as e:
        print(f'[WARN] Could not auto-install DuckDB extension {ext}: {e}')
" || true

# Check the AI runtime
if [ "$ARCH" = "aarch64" ]; then
    if [ -f /usr/lib/librkllmrt.so ]; then
        log_success "The RKLLM library is present. Put .rkllm models in models/rkllm."
    else
        log_warn "/usr/lib/librkllmrt.so not found. AI on a Rockchip NPU needs it; see docs/11-ai-models.md."
    fi
elif sudo -u "${APP_USER}" "${VENV_DIR}/bin/python" -c "import onnxruntime_genai" 2>/dev/null; then
    log_success "onnxruntime-genai is present. Local AI inference enabled."
else
    log_warn "onnxruntime-genai not detected in virtualenv."
    log_info "DuckLake analytical query features are fully operational."
    if [ "$ARCH" = "riscv64" ]; then
        log_info "To enable AI on RISC-V, install pre-built onnxruntime-genai wheel for SpacemiT K1."
    else
        log_info "To enable AI on $ARCH, run: ${VENV_DIR}/bin/pip install onnxruntime-genai"
    fi
fi

# ==============================================================================
# Step 6: Configure server.yaml and .env
# ==============================================================================
log_info "Configuring server settings and environment variables..."

# 1. server.yaml
if [ ! -f "${SCRIPT_DIR}/server.yaml" ]; then
    if [ -f "${SCRIPT_DIR}/server.yaml.example" ]; then
        cp "${SCRIPT_DIR}/server.yaml.example" "${SCRIPT_DIR}/server.yaml"
    else
        cat << 'EOF' > "${SCRIPT_DIR}/server.yaml"
server:
  host: "0.0.0.0"
  port: 5000
  debug: false
  cors_enabled: true

postgres:
  host: ""
  port: 5432
  dbname: ""
  user: ""
  password: ""
  network_mode: "trusted_network"
  sslmode: "prefer"
  pgbouncer_pool_mode: "session"
  connect_timeout: 10
  min_connections: 1
  max_connections: 5

storage:
  ducklake_silver_dir: "/srv/DuckLakeSilver"
  ducklake_gold_dir: "/srv/DuckLakeGold"
  warehouse_dir: "/srv/Warehouse"
  models_dir: "models"
  db_cache_dir: "/cluster/database"
  max_upload_size_mb: 250

ducklake:
  memory_limit: "1GB"
  threads: 4
  max_query_rows: 5000
  auto_scan_on_startup: true
  auto_create_views: true

ai:
  enabled: true
  default_context_length: 2048
  default_max_tokens: 256
  default_temperature: 0.7
  repetition_penalty: 1.1

security:
  allow_remote_ai: false
  ai_allowed_cidrs:
    - "10.0.2.0/24"
    - "127.0.0.1/32"
    - "::1/128"
  trust_forwarded_for: true
EOF
    fi
    # Substitute customized user, database & Medallion paths
    sed -i "s/^  user: \"\"/  user: \"${DB_USER}\"/" "${SCRIPT_DIR}/server.yaml"
    sed -i "s/^  dbname: \"\"/  dbname: \"${DB_NAME}\"/" "${SCRIPT_DIR}/server.yaml"
    sed -i "s|network_mode: \"trusted_network\"|network_mode: \"${PG_NETWORK_MODE}\"|g" "${SCRIPT_DIR}/server.yaml"
    sed -i "s|ducklake_silver_dir: \"/srv/DuckLakeSilver\"|ducklake_silver_dir: \"${DUCKLAKE_SILVER_DIR}\"|g" "${SCRIPT_DIR}/server.yaml"
    sed -i "s|ducklake_gold_dir: \"/srv/DuckLakeGold\"|ducklake_gold_dir: \"${DUCKLAKE_GOLD_DIR}\"|g" "${SCRIPT_DIR}/server.yaml"
    sed -i "s|data_path: \"/srv/DuckLakeSilver\"|data_path: \"${DUCKLAKE_SILVER_DIR}\"|g" "${SCRIPT_DIR}/server.yaml"
    sed -i "s|data_path: \"/srv/DuckLakeGold\"|data_path: \"${DUCKLAKE_GOLD_DIR}\"|g" "${SCRIPT_DIR}/server.yaml"
    sed -i "s|warehouse_dir: \"/srv/Warehouse\"|warehouse_dir: \"${WAREHOUSE_DIR}\"|g" "${SCRIPT_DIR}/server.yaml"
    sed -i "s|path: \"/srv/Warehouse\"|path: \"${WAREHOUSE_DIR}\"|g" "${SCRIPT_DIR}/server.yaml"
    sed -i "s|db_cache_dir: \"/cluster/database\"|db_cache_dir: \"${SCRIPT_DIR}/database\"|g" "${SCRIPT_DIR}/server.yaml"
    sed -i "s|port: 5000|port: ${SERVER_PORT}|g" "${SCRIPT_DIR}/server.yaml"
    chown "${APP_USER}:${APP_GROUP}" "${SCRIPT_DIR}/server.yaml"
    log_success "Generated customized server.yaml"
fi

# 2. .env
if [ ! -f "${SCRIPT_DIR}/.env" ]; then
    RANDOM_KEY=$(head -c 32 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9' | head -c 32)
    cat << EOF > "${SCRIPT_DIR}/.env"
# Auto-generated environment secrets
PG_HOST=${PG_REMOTE_HOST}
PG_PORT=${PG_REMOTE_PORT}
PG_DBNAME=${DB_NAME}
PG_USER=${DB_USER}
PG_PASSWORD=${PG_REMOTE_HOST:+${PG_PASSWORD:-}}
PG_NETWORK_MODE=${PG_NETWORK_MODE}
PG_SSLMODE=prefer
PG_SSLROOTCERT=
PG_SSLCERT=
PG_SSLKEY=
SERVER_HOST=${SERVER_HOST}
SERVER_PORT=${SERVER_PORT}
SECRET_KEY=${RANDOM_KEY}
CERT_DISTRIBUTION_TOKEN=
DUCKLAKE_MEMORY_LIMIT=${MEMORY_LIMIT}
DUCKLAKE_THREADS=4
HF_TOKEN=
# Optional: email sign-in codes for admins (leave SMTP_HOST empty on offline systems)
SMTP_HOST=
SMTP_PORT=587
SMTP_SECURITY=starttls
SMTP_USER=
SMTP_PASSWORD=
SMTP_FROM=
EOF
    chown "${APP_USER}:${APP_GROUP}" "${SCRIPT_DIR}/.env"
    chmod 600 "${SCRIPT_DIR}/.env"
    log_success "Generated secure .env file"
elif [ -n "$PG_REMOTE_HOST" ] && ! grep -qx "PG_HOST=${PG_REMOTE_HOST}" "${SCRIPT_DIR}/.env"; then
    log_error "${SCRIPT_DIR}/.env already exists with another PG_HOST. Set PG_HOST=${PG_REMOTE_HOST} and PG_PASSWORD there, and run this again."
    exit 1
fi

# ==============================================================================
# Step 7: Setup Systemd Service (Gunicorn with gthread)
# ==============================================================================
if [ "$INSTALL_SERVICE" = true ]; then
    SERVICE_FILE="/etc/systemd/system/ducklakehouse.service"

    # Before 2026-12-30 this service was called aisrv; stop it first so the two don't fight over the port
    if [ -f /etc/systemd/system/aisrv.service ]; then
        log_info "Replacing the old aisrv.service with ducklakehouse.service..."
        systemctl disable --now aisrv.service >/dev/null 2>&1 || true
        rm -f /etc/systemd/system/aisrv.service
        rmdir /etc/systemd/system/aisrv.service.wants 2>/dev/null || true
    fi
    # Keep local overrides, such as waiting for the NVMe to be mounted
    if [ -d /etc/systemd/system/aisrv.service.d ] && [ ! -e /etc/systemd/system/ducklakehouse.service.d ]; then
        mv /etc/systemd/system/aisrv.service.d /etc/systemd/system/ducklakehouse.service.d
    fi

    log_info "Installing systemd service unit: ${C_BOLD}${SERVICE_FILE}${C_RESET}..."

    if [ -n "$PG_REMOTE_HOST" ]; then
        UNIT_AFTER="After=network-online.target
Wants=network-online.target"
    else
        UNIT_AFTER="After=network.target postgresql.service
Wants=postgresql.service"
    fi
    cat << EOF > "$SERVICE_FILE"
[Unit]
Description=DuckLakeHouse (Gunicorn WSGI)
${UNIT_AFTER}

[Service]
Type=simple
User=${APP_USER}
Group=${APP_GROUP}
WorkingDirectory=${SCRIPT_DIR}
Environment=PYTHONUNBUFFERED=1
ExecStart=${VENV_DIR}/bin/gunicorn --workers 1 --threads ${THREADS} --worker-class gthread --bind ${SERVER_HOST}:${SERVER_PORT} --timeout 120 --keep-alive 5 --access-logfile - --error-logfile - app:app
Restart=always
RestartSec=3s
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF

    bash "${SCRIPT_DIR}/setup_warehouse_server.sh" --user "$APP_USER" --no-start

    systemctl daemon-reload
    if [ "$START_AT_BOOT" = true ]; then
        systemctl enable ducklakehouse.service >/dev/null 2>&1
    else
        systemctl disable ducklakehouse.service >/dev/null 2>&1 || true
    fi
    systemctl restart ducklakehouse.service
    log_success "ducklakehouse.service installed and started ($([ "$START_AT_BOOT" = true ] && echo "starts" || echo "does not start") at boot)."

    # ==============================================================================
    # Step 8: Service Health Check Verification
    # ==============================================================================
    log_info "Verifying service health on http://127.0.0.1:${SERVER_PORT}/status..."
    HEALTHY=false
    for i in {1..12}; do
        sleep 1
        if curl -s "http://127.0.0.1:${SERVER_PORT}/status" | grep -qE "online|api_key_required"; then
            HEALTHY=true
            break
        fi
    done

    if [ "$HEALTHY" = true ]; then
        STATUS_JSON=$(curl -s "http://127.0.0.1:${SERVER_PORT}/status")
        DUCKDB_VER=$(echo "$STATUS_JSON" | jq -r '.duckdb_version // "unknown"')
        PG_CONN=$(echo "$STATUS_JSON" | jq -r '.postgres_connected // false')
        TABLE_CNT=$(echo "$STATUS_JSON" | jq -r '.storage.parquet_tables_count // 0')
        if echo "$STATUS_JSON" | grep -q "api_key_required"; then
            log_success "Server is ONLINE! It only tells more with an API key (auth.require_api_key)."
        else
            log_success "Server is ONLINE! (DuckDB: v${DUCKDB_VER}, Postgres: ${PG_CONN}, Tables: ${TABLE_CNT})"
        fi
    else
        log_warn "Health check timed out. Checking recent journal logs:"
        journalctl -u ducklakehouse.service -n 15 --no-pager || true
    fi
fi

# ==============================================================================
# Step 9: Optional AdGuard Home DNS Setup (--with-adguard)
# ==============================================================================
if [ "$WITH_ADGUARD" = true ]; then
    if [ -x "${SCRIPT_DIR}/setup_adguard.sh" ] || [ -f "${SCRIPT_DIR}/setup_adguard.sh" ]; then
        log_info "Running optional AdGuard Home installer (setup_adguard.sh)..."
        ADGUARD_ARGS=(--user "$APP_USER")
        if [ -n "$ADGUARD_DOMAIN" ]; then
            ADGUARD_ARGS+=(--domain "$ADGUARD_DOMAIN")
        fi
        bash "${SCRIPT_DIR}/setup_adguard.sh" "${ADGUARD_ARGS[@]}"
    else
        log_warn "--with-adguard requested, but setup_adguard.sh was not found in ${SCRIPT_DIR}."
    fi
fi

# ==============================================================================
# Step 10: Optional CA / Wildcard HTTPS Reverse Proxy Setup (--with-ca)
# ==============================================================================
if [ "$WITH_CA" = true ]; then
    if [ -f "${SCRIPT_DIR}/setup_ca.sh" ]; then
        log_info "Running optional CA & Caddy installer (setup_ca.sh)..."
        CA_ARGS=(--user "$APP_USER")
        if [ -n "$CA_DOMAIN" ]; then
            CA_ARGS+=(--domain "$CA_DOMAIN")
        fi
        bash "${SCRIPT_DIR}/setup_ca.sh" "${CA_ARGS[@]}"
    else
        log_warn "--with-ca requested, but setup_ca.sh was not found in ${SCRIPT_DIR}."
    fi
fi

# Detect primary IPv4 address
PRIMARY_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{print $7}' || hostname -I | awk '{print $1}')
PRIMARY_IP="${PRIMARY_IP:-127.0.0.1}"

echo ""
echo -e "${C_GREEN}${C_BOLD}"
echo "=================================================================="
echo "    ✓ DuckLakeHouse Installation Complete!"
echo "=================================================================="
echo -e "${C_RESET}"
echo -e "Web Analytics Console   : ${C_BOLD}http://${PRIMARY_IP}:${SERVER_PORT}/${C_RESET}"
echo -e "REST API Manifest       : ${C_BOLD}http://${PRIMARY_IP}:${SERVER_PORT}/manifest${C_RESET}"
echo -e "OpenAPI 3.0 JSON Spec   : ${C_BOLD}http://${PRIMARY_IP}:${SERVER_PORT}/openapi.json${C_RESET}"
echo -e "Silver Lake Directory   : ${C_BOLD}${DUCKLAKE_SILVER_DIR}${C_RESET}"
echo -e "Gold Lake Directory     : ${C_BOLD}${DUCKLAKE_GOLD_DIR}${C_RESET}"
echo -e "Bronze Raw Warehouse    : ${C_BOLD}${WAREHOUSE_DIR}${C_RESET}"
echo ""
echo -e "Service Management Commands:"
echo -e "  sudo systemctl status ducklakehouse"
echo -e "  sudo systemctl start ducklakehouse"
echo -e "  sudo systemctl restart ducklakehouse"
echo -e "  sudo systemctl enable ducklakehouse     # optional: enable auto-start on boot"
echo -e "  journalctl -u ducklakehouse -f"
echo ""
echo -e "Example analytical query:"
echo -e "  curl -X POST http://${PRIMARY_IP}:${SERVER_PORT}/ducklake/query \\"
echo -e "    -H 'Content-Type: application/json' -d '{\"query\": \"SHOW TABLES;\"}'"
echo "=================================================================="
