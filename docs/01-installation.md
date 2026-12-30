# Installation

To deploy DuckLakeHouse on a fresh Ubuntu or Debian machine:

```bash
# 1. Clone the repository
git clone https://github.com/holz-one/DuckLakeHouse.git /cluster
cd /cluster

# 2. Run the automated installer
sudo ./install.sh
```

## What `install.sh` Does Automatically
1. **System Detection & Packages:** Detects CPU architecture (`riscv64`, `aarch64`, `x86_64`) and installs required packages (`postgresql`, `python3-venv`, `libpq-dev`, `build-essential`, `jq`, `curl`).
2. **Storage Setup:** Initializes `/srv/DuckLakeSilver` and `/srv/DuckLakeGold` (Parquet storage) and `/srv/Warehouse` (raw files), sets permissions (`775`), and cleans up any legacy symlinks.
3. **PostgreSQL Setup:** Configures PostgreSQL metadata user & database with passwordless peer socket authentication.
4. **Python Virtualenv:** Creates `.venv`, installs dependencies from `requirements.txt` (`duckdb`, `flask`, `gunicorn`, `pandas`, `psycopg`, `pyyaml`).
5. **Configuration Files:** Generates `server.yaml` and `.env` with a cryptographically secure random `SECRET_KEY`.
6. **Systemd Service:** Installs and starts `/etc/systemd/system/ducklakehouse.service` running memory-optimized Gunicorn (`--workers 1 --threads 4 --worker-class gthread`), and `ducklakehouse-warehouse.service` for raw files. Until 2026-12-30 these were called `aisrv` and `aisrv-warehouse`; running `install.sh` again (or `sudo bash setup_warehouse_server.sh` for the file server alone) replaces the old services.
7. **Health Verification:** Performs an automated health check on `http://127.0.0.1:5000/status`.

## Custom Installation Options
```bash
./install.sh --help

# Custom user and database:
sudo ./install.sh --user myuser --db-name mydb

# Custom port & Medallion storage paths:
sudo ./install.sh --port 8000 --ducklake-silver-dir /mnt/nvme/DuckLakeSilver --ducklake-gold-dir /mnt/nvme/DuckLakeGold --warehouse-dir /mnt/nvme/Warehouse

# Setup environment without creating systemd service:
sudo ./install.sh --no-service

# Optionally install & configure AdGuard Home (not enabled by default):
sudo ./install.sh --with-adguard --adguard-domain lab.<your-domain>
# Or run standalone anytime:
sudo ./setup_adguard.sh --help

# Optionally install & configure CA / Wildcard HTTPS Reverse Proxy (Caddy + acme.sh):
sudo ./install.sh --with-ca --ca-domain lab.<your-domain>
# Or run standalone anytime:
sudo ./setup_ca.sh --help
```
