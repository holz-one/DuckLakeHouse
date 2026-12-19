# DuckLakeHouse

![DuckLakeHouse](static/ducklake_hero.jpg)

A modular, high-performance **DuckLake Analytical Server**, **Raw Data Warehouse**, and **Local LLM Inference Engine** that runs on small Linux servers. It is developed and tested on an Orange Pi RV2 (8-core `riscv64`, 4 GB RAM).

The codebase is structured into three clean, decoupled modules:
- **`app.py`:** The main WSGI web application server (`app:app`), Flask REST API endpoints, web console UI, and security policy gating.
- **`DuckLake.py`:** Standalone lakehouse module implementing DuckDB compute, PostgreSQL metadata cataloging, Parquet storage, Data Inlining buffers, compaction, and file conversions.
- **`aisrv.py`:** Standalone local AI engine module providing ONNX Runtime GenAI model loading, ChatML streaming inference, and dynamic RAM offloading.

Combines an embedded **DuckDB** analytical query engine with **PostgreSQL 16** metadata cataloging, high-speed **Parquet lake storage** on NVMe, raw dataset warehousing with **Project Partitions**, and **ONNX Runtime GenAI** local inference with network-level authorization.

---

## 1. System Architecture

```
                                  +---------------------------------------+
                                  |            DuckLakeHouse              |
                                  |                                       |
    Internet / External WiFi <----+--- wlan0 (192.168.18.15)              |
                                  |    * Projects & Archiving: OPEN       |
                                  |    * DuckLake Analytics: OPEN         |
                                  |    * Ingestion & Warehouse: OPEN      |
                                  |    * AI Features: BLOCKED (403)       |
                                  |                                       |
    Wired Cluster Clients    <----+--- br0 Bridge (10.0.2.1/24)           |
    (end0 + end1 Gigabit)         |    * Projects & Archiving: OPEN       |
                                  |    * DuckLake Analytics: OPEN         |
                                  |    * Ingestion & Warehouse: OPEN      |
                                  |    * AI Inference: PERMITTED          |
                                  +---------------------------------------+
                                                     |
                                   +-----------------+-----------------+
                                   |                                   |
                             DuckDB (>=2.0)                   PostgreSQL 16
                         (ducklake + postgres)            (Isolated Schemas)
                                   |                                   |
             +---------------------+---------------------+             ├── ducklake_silver (Native DuckLake)
             |                     |                     |             ├── ducklake_gold   (Native DuckLake)
      /srv/DuckLakeSilver   /srv/DuckLakeGold    /srv/Warehouse        ├── warehouse (sources, raw_files, projects)
       (Silver Parquet)      (Gold Parquet)       (Bronze Raw)         ├── ai        (models, chat_logs)
       ├── main/             ├── main/           ├── <project>/        └── ca        (local_ca_*, cert_*)
       └── <project>/        └── <project>/      └── usb3/<project>/
```

### Core Capabilities (Medallion Architecture):
1. **Native DuckLake Engine (`DuckDB >= 2.0.0`):** Analytical query processor using official `ducklake` + `postgres` extensions with immutable Parquet, deletion vectors, and native data inlining.
2. **Metadata Store (`PostgreSQL 16`):** Isolated schemas for Silver (`ducklake_silver`), Gold (`ducklake_gold`), Bronze inventory (`warehouse`), AI registry (`ai`), and Certificate Manager (`ca`).
3. **Silver & Gold Lakes (`/srv/DuckLakeSilver`, `/srv/DuckLakeGold`):** Managed exclusively via DuckDB SQL (`DATA_PATH` persisted in `ducklake_metadata` so re-`ATTACH` requires only `META_SCHEMA`).
4. **Multi-Drive Bronze Warehouse (`/srv/Warehouse`):** Raw ingestion zone with a folder per project (`/srv/Warehouse/<project>`), on one or more drives. A drive linked or mounted in it has project folders of its own (`/srv/Warehouse/usb3/<project>`).
5. **Dedicated Project Schemas (`/projects`):** Projects map to DuckLake schemas (`silver.<project>`, `gold.<project>`) and Bronze folders (`/srv/Warehouse/<project>`).
6. **Local AI Engine (`onnxruntime-genai`):** OpenAI-compatible chat completions (`/v1/chat/completions`) and model registry for quantized local models (Qwen2, Llama, MiniCPM). Gated to `10.0.2.0/24`.
7. **Web Management Console:** Unified web interface for managing projects, executing SQL queries, inspecting tables/files, testing AI models, toggling AI/Adminer memory, and configuring server parameters.
8. **Self-Discovery Manifest (`/manifest`):** Real-time service manifest and OpenAI-compatible tool schemas for local LLMs and agent frameworks.

---

## 2. Automated Installation & Setup

To deploy DuckLakeHouse on a fresh Ubuntu or Debian machine:

```bash
# 1. Clone the repository
git clone https://github.com/holz-one/DuckLakeHouse.git /cluster
cd /cluster

# 2. Run the automated installer
sudo ./install.sh
```

### What `install.sh` Does Automatically:
1. **System Detection & Packages:** Detects CPU architecture (`riscv64`, `aarch64`, `x86_64`) and installs required packages (`postgresql`, `python3-venv`, `libpq-dev`, `build-essential`, `jq`, `curl`).
2. **Storage Setup:** Initializes `/srv/DuckLake` (Parquet storage) and `/srv/Warehouse` (raw files), sets permissions (`775`), and cleans up any legacy symlinks.
3. **PostgreSQL Setup:** Configures PostgreSQL metadata user & database with passwordless peer socket authentication.
4. **Python Virtualenv:** Creates `.venv`, installs dependencies from `requirements.txt` (`duckdb`, `flask`, `gunicorn`, `pandas`, `psycopg`, `pyyaml`).
5. **Configuration Files:** Generates `server.yaml` and `.env` with a cryptographically secure random `SECRET_KEY`.
6. **Systemd Service:** Installs and starts `/etc/systemd/system/aisrv.service` running memory-optimized Gunicorn (`--workers 1 --threads 4 --worker-class gthread`).
7. **Health Verification:** Performs an automated health check on `http://127.0.0.1:5000/status`.

### Custom Installation Options:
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

---

## 3. Configuration Management

### A. `server.yaml`
All deployment parameters are centralized in `server.yaml` and can be edited directly or updated live via the Web UI / REST API (`PATCH /config`):

```yaml
# server.yaml - Central Configuration
server:
  host: "0.0.0.0"
  port: 5000
  debug: false
  cors_enabled: true
  cors_origins: []                    # Cross-site browser origins; [] = same-origin only

postgres:
  host: ""                  # Local Unix socket only (no network access; used exclusively by DuckLake)
  port: 5432
  dbname: ""                # Empty = same name as the user
  user: ""                  # Empty = the account that runs the server
  password: ""              # Overridden by PG_PASSWORD in .env
  connect_timeout: 10
  min_connections: 1
  max_connections: 5

storage:
  ducklake_dir: "/srv/DuckLake"       # Columnar Parquet data lake
  warehouse_dir: "/srv/Warehouse"     # Raw data warehouse; see "Several drives" for more than one
  models_dir: "models"                # AI models, one folder per backend
  db_cache_dir: "/cluster/database"
  max_upload_size_mb: 250             # Max upload size in Megabytes

ducklake:
  memory_limit: "1GB"                 # Memory budget for analytical queries
  threads: 4                          # Analytical worker threads (SpacemiT K1 CPU)
  max_query_rows: 5000
  auto_scan_on_startup: true
  auto_create_views: true
  sandbox: true                       # Limit SQL file access to lakes, warehouse and staging

ai:
  enabled: true
  default_context_length: 2048
  default_max_tokens: 256
  default_temperature: 0.7
  repetition_penalty: 1.1

security:
  allow_remote_ai: false              # Toggle in Settings tab to allow AI requests from any network
  ai_allowed_cidrs:
    - "10.0.2.0/24"                   # Dual Gigabit Ethernet Bridge (br0)
    - "127.0.0.1/32"                  # Localhost IPv4
    - "::1/128"                       # Localhost IPv6
  trust_forwarded_for: true           # Only honoured for trusted_proxies
  trusted_proxies: ["127.0.0.1/32", "::1/128"]
  admin_cidrs: ["10.0.2.0/24", "127.0.0.1/32", "::1/128"]
```

**Security settings:**
- **`security.trusted_proxies`:** `X-Forwarded-For` / `X-Real-IP` are believed only when the request arrives from one of these addresses (e.g. Caddy on the same host).
- **`security.admin_cidrs`:** Before an admin is enrolled, the only networks allowed to change configuration, certificates, the Local CA and services. Afterwards sign-in decides, and these are the only networks where sign-in works without HTTPS. Reads are unaffected.
- **`server.cors_origins`:** Browser origins allowed to call the API cross-site. `["*"]` allows any.
- **`ducklake.sandbox`:** DuckDB can access only the lakes, the warehouse (including symlinked drives) and a private staging directory. `postgres_query`, `postgres_execute` and dynamic SQL functions such as `query()` are rejected. After adding a symlinked drive, run `POST /ducklake/sync`.
- The PostgreSQL role should not be a superuser: the sandbox does not limit what that role can do inside PostgreSQL.

### B. Admin Sign-In
Enroll the first administrator on the server, as the user that runs the service:

```bash
cd /cluster && .venv/bin/python auth.py add you@example.com
```

Scan the QR code with any authenticator app and store the recovery codes. From then on, changes to configuration, certificates, the Local CA, SSH apps, API keys and services need sign-in. Data endpoints (queries, tables, uploads, projects) stay open to the network until you require API keys (see below).

- **Offline / air-gapped:** authenticator and recovery codes need no network. Authenticator codes depend on the clock, so keep the server within about 30 seconds of your phone; recovery codes do not.
- **Emailed codes (optional):** set `SMTP_*` in `.env`, restart, then check with `python auth.py test-email you@example.com`. Use `add --email-only` for admins without an authenticator app.
- **Other commands:** `list`, `reset` (lost phone), `unlock` (after repeated wrong codes), `remove`.
- **Scripts:** sign in once and reuse the cookie:
  ```bash
  curl -c jar -H 'Content-Type: application/json' -d '{"email": "you@example.com", "code": "123456"}' http://10.0.2.1:5000/auth/login
  curl -b jar -X POST -H 'Content-Type: application/json' -d '{"action": "stop"}' http://10.0.2.1:5000/services/ai
  ```

### C. Application API Keys
Give each app its own key instead of relying on the network it connects from:

1. In **Settings → Application API Keys**, type the app's name and click **Generate key**. Copy it then; the server keeps only a hash, so it can't be shown again.
2. Put the key in the app's environment. The Python client reads it automatically:
   ```bash
   DUCKLAKE_API_KEY=dlh_...
   ```
   Other clients send `Authorization: Bearer dlh_...` or `X-API-Key: dlh_...`.
3. When every app has a key (check **Last used**), turn on **Require a key or admin sign-in for all data access** (`auth.require_api_key`). This needs an enrolled admin, so you can't lock yourself out of the console.

- Keys can read and write all data and use AI chat from allowed networks. They can't change settings, certificates or other keys.
- A **Read-only** key can view and download tables and files. It can't change data or run SQL, because some DuckDB functions change data even inside a `SELECT`.
- A key can be limited to one network, such as `10.0.2.0/24`.
- A **Warehouse files only** key can't reach tables or run SQL. Use it for media players and similar apps.
- Outside `security.admin_cidrs` a key is only accepted over `https://`.
- A key made with **Can download the SSL certificate and private key** can fetch them. `certificates.allowed_cidrs` still applies:
  ```bash
  curl -H "Authorization: Bearer $DUCKLAKE_API_KEY" https://ducklake.lab.<your-domain>/certs/pull -o ssl-bundle.tar.gz
  ```

### D. Nodes (Linked Servers)
Each node is a DuckLakeHouse server with its own data. Linking one shows its tables in this console and copies them either way:

1. On the other server, generate an API key for this one. Make it read-only if you only want to copy from it, and limit it to your node network.
2. Here, in **Settings → Nodes**, enter a name, the address (for example `http://10.0.2.2:5000`) and the key.

- Plain `http://` is only accepted for private addresses. The other server also refuses a key over `http://` from outside its `security.admin_cidrs`.
- The keys are kept in `<db_cache_dir>/nodes.sqlite3`, readable only by the server's account. They are never shown again or sent to the browser.
- A copy replaces an existing table only after you confirm it, and its rows are counted afterwards. Parquet has no `HUGEINT`, so such a column (the type of `sum()` over whole numbers) arrives as `DOUBLE`; the console says so.
- A table sent to a node can't be larger than that node's `storage.max_upload_size_mb`.

| Request (admins only) | |
|---|---|
| `GET /nodes`, `POST /nodes` `{"name", "url", "api_key"}` | List or link servers; the list includes the current or last copy |
| `DELETE /nodes/<id>` | Remove a link |
| `GET /nodes/<id>/status`, `GET /nodes/<id>/tables` | State and tables of a server |
| `POST /nodes/<id>/copy` `{"direction": "from_node"\|"to_node", "project", "table", "tier", "replace"}` | Copy a table in the background |

#### Helper Nodes
Tick **Helps with queries** beside a node to have it run heavy searches of this server's tables. Use it for a node that is faster than this server. The node reads the Parquet files it needs over the network, and keeps no data of its own from them after a restart.

- A query is sent if it is a single `SELECT` of lake tables that take at least `ducklake.helper_min_mb` together (20 MB). Queries of Warehouse files, views and everything that writes run here.
- After each change to a lake, this server first copies its catalog for the helper, in the background. Until that is done it runs queries itself, so answers are never out of date.
- If the helper is off, busy or fails, this server runs the query. `ran_on` in the answer names the helper that was used.
- `"run_on": "local"` in `POST /ducklake/query` keeps a query here, and `"helper"` also sends a small one.
- A read-only key is enough. The helper gets a separate key that only opens this lake's files, works only from its address, and changes when this server restarts. It can read every project's tables, so only use nodes you trust.
- The files travel over plain `http://`, so a helper must have a private address. It needs DuckDB's `httpfs` extension, which is downloaded on first use.

### E. Warehouse File Server (Audio, Video and Other Raw Files)
Raw files are sent by a service of their own, `aisrv-warehouse` on port 5001, so long downloads and streams never hold up lake queries. `install.sh` sets it up; on an existing server run:

```bash
sudo bash setup_warehouse_server.sh
```

It starts and stops together with `aisrv`, and only reads. Upload and delete files through the lake server, or copy them to the drive and choose **Scan now**.

```bash
# With a key. Parts of a file (Range) work, so players can seek
curl -H "Authorization: Bearer $DUCKLAKE_API_KEY" -O "http://10.0.2.1:5001/warehouse/files/av/talk.mp4?store=default"

# A link for a player or web page that can't send a key. It works for 12 hours unless you give "hours" (at most 168)
curl -X POST http://10.0.2.1:5000/warehouse/links -H "Authorization: Bearer $DUCKLAKE_API_KEY" \
  -H 'Content-Type: application/json' -d '{"path": "av/talk.mp4", "store": "default", "hours": 24}'
```

- The **Warehouse** tab has **Play** and **Link** buttons for this.
- Anyone who has a link can open that one file until it expires. To end all links at once, delete `<db_cache_dir>/file_links.key`.
- The same access rules apply as on the lake server: API keys, `auth.require_api_key`, and `https://` outside `security.admin_cidrs`.
- The lake server still sends files under 8 MB itself, and redirects requests for larger ones. With `curl`, add `-L` to follow the redirect. If the file server is off, the lake server sends everything.
- For `https://`, add a service to `certificates.services` that leads to port 5001, and set `server.warehouse_url` to its address. Until then, the Play and Link buttons only work over `http://`.
- See [PERFORMANCE.md](PERFORMANCE.md) for HTML5 video, formats, a DNS name for the file server, and measured speeds.
- See [UPLOADS.md](UPLOADS.md) to upload files of any size from Linux and Android, with an [Android app](clients/android/README.md).
- See [VIEWER.md](VIEWER.md) to browse a project's files and read mail, documents, PDFs, pictures, audio and video in the browser (`/viewer`).
- See [TWO_MACHINES.md](TWO_MACHINES.md) to use PostgreSQL on another machine, or to move the lake to one.

### F. Configuration REST API
- **Read Active Configuration (`GET /config`):** Returns sanitized runtime configuration.
- **Update Configuration Live (`PATCH /config`):** Persists updates back to `server.yaml` and reloads runtime engine pragmas immediately (e.g. dynamic memory limits, query threads, and security CIDRs):
  ```bash
  curl -X PATCH http://192.168.18.15:5000/config \
    -H "Content-Type: application/json" \
    -d '{
      "ducklake": {"memory_limit": "1.5GB", "threads": 4},
      "security": {"ai_allowed_cidrs": ["10.0.2.0/24", "192.168.18.0/24", "127.0.0.1/32"]}
    }'
  ```

---

## 4. Project Partitions & App Archiving

Projects provide partitioned data isolation for external applications archiving data into the server.

### A. Project Directory Architecture
Each project `<project_id>` automatically gets dedicated directories:
- Parquet Lake: `/srv/DuckLake/<project_id>/`
- Raw Warehouse: `/srv/Warehouse/<project_id>/`

### B. Project REST Endpoints

#### 1. List Projects (`GET /projects`)
Returns all registered projects with table counts, raw file counts, total row counts, and combined disk usage:
```bash
curl http://192.168.18.15:5000/projects
```

#### 2. Create Project (`POST /projects`)
Registers a new project partition and creates its physical directories on disk:
```bash
curl -X POST http://192.168.18.15:5000/projects \
  -H "Content-Type: application/json" \
  -d '{
    "project_id": "iot_sensors",
    "display_name": "IoT Sensor Telemetry",
    "description": "Temperature and humidity stream from edge sensors"
  }'
```

#### 3. Inspect Project Details & Assets (`GET /projects/<project_id>`)
Returns metadata, table catalog, raw file list, and copyable integration snippets for that project:
```bash
curl http://192.168.18.15:5000/projects/iot_sensors
```

#### 4. Delete Project (`DELETE /projects/<project_id>`)
Unassigns project tables/files to default, or purges them from disk if `?purge=true`:
```bash
curl -X DELETE "http://192.168.18.15:5000/projects/iot_sensors?purge=false"
```

### C. Archiving Data to a Project (For External Applications)

External apps can archive data directly into a project partition using either the **DuckLake Python Client SDK (`ducklake_client.py`)**, RESTful HTTP methods, or direct DuckDB attachment:

#### 1. Python SDK Client (`ducklake_client.py`)
Download the standalone client module directly from the server:
```bash
curl -O http://192.168.18.15:5000/ducklake_client.py
```

Then in your external Python application:
```python
from ducklake_client import DuckLakeClient

# 1. Connect to DuckLake partition for this project
lake = DuckLakeClient(base_url="http://192.168.18.15:5000", project="iot_sensors")

# 2. Append records (DuckLake auto-inlines small inserts <= 10 rows into catalog)
lake.write_table("readings", [
    {"device_id": "esp32_01", "temp": 24.3, "humidity": 55.2},
    {"device_id": "esp32_02", "temp": 22.1, "humidity": 60.1}
], mode="append")

# 3. Execute analytical queries on DuckDB
res = lake.query("SELECT * FROM readings WHERE temp > 23.0")
print(res.columns)
for row in res.rows:
    print(row)
# Or convert to Pandas DataFrame:
# df = res.to_df()

# 4. Ingest or Replace table directly from CSV / Parquet file
lake.upload_table_file("inventory", "inventory.csv", mode="replace")

# 5. Archive raw unstructured log / tar / sqlite file to Warehouse
lake.upload_warehouse_file("sensor_dump.tar.gz", "local_dump.tar.gz")

# 6. Flush inlined records buffer into Parquet storage
lake.flush_inlined("readings")
```

#### 2. RESTful cURL Examples
```bash
# Ingest / Replace a Parquet or CSV Table:
curl -X PUT "http://192.168.18.15:5000/projects/iot_sensors/tables/readings" \
  -F "file=@readings.csv"

# Append JSON Records Stream to a Table:
curl -X PATCH "http://192.168.18.15:5000/projects/iot_sensors/tables/readings" \
  -H "Content-Type: application/json" \
  -d '[{"device_id": "esp32_01", "temp": 24.3, "humidity": 55.2}]'

# Upload a Raw Warehouse File (Tar, SQLite, Logs):
curl -X PUT "http://192.168.18.15:5000/projects/iot_sensors/files/sensor_dump.tar.gz" \
  -F "file=@sensor_dump.tar.gz"
```

#### 3. Direct DuckDB Attachment (`ATTACH`, without specifying `DATA_PATH`)
Because `DATA_PATH` is persisted in PostgreSQL (`ducklake_silver.ducklake_metadata` and `ducklake_gold.ducklake_metadata`), subsequent `ATTACH` statements omit `DATA_PATH`:
```sql
LOAD ducklake;
LOAD postgres;

-- Trusted network mode (or add sslmode=verify-full sslrootcert=... when mTLS is enabled):
ATTACH 'ducklake:postgres:dbname=<your_database> host=10.0.2.1' AS silver (META_SCHEMA 'ducklake_silver');
ATTACH 'ducklake:postgres:dbname=<your_database> host=10.0.2.1' AS gold   (META_SCHEMA 'ducklake_gold');

SELECT * FROM silver.iot_sensors.readings WHERE temp > 23.0 LIMIT 10;
```

---

## 5. RESTful API Specifications

### URL Prefix Convention:
- **`/v1/` is reserved strictly for OpenAI-compatible AI functions:** `GET /v1/models` and `POST /v1/chat/completions`.
- **Analytical & storage endpoints reside at clean root paths:**
  - DuckLake: `/ducklake/query`, `/ducklake/catalog`, `/ducklake/tables/*`, `/ducklake/sync`, `/ducklake/scan`, `/ducklake/convert`
  - Warehouse: `/warehouse/files`, `/warehouse/files/*`
  - Projects: `/projects`, `/projects/<id>/*`
  - Management & Discovery: `/config`, `/status`, `/services/*`, `/manifest`, `/openapi.json`
- **Strict Endpoint Separation:** Non-AI endpoints are strictly excluded from `/v1/`. Calls to `/v1/projects` or `/v1/ducklake/*` return `404 Not Found`.

The server strictly follows RESTful principles:
- `PUT` creates or replaces a resource idempotently.
- `PATCH` appends or partially updates an existing resource.
- `GET` reads resources, schemas, or downloads files.
- `DELETE` drops resources.
- `POST` is reserved strictly for operational commands (`/ducklake/query`, `/ducklake/convert`, `/ducklake/sync`, `/v1/chat/completions`, `/services/*`).

### A. DuckLake Table Resources (`/ducklake/tables/<table_name>`)

#### 1. Create or Replace Table (`PUT /ducklake/tables/<table_name>`)
```bash
# Upload CSV/Parquet file to replace table:
curl -X PUT http://10.0.2.1:5000/ducklake/tables/inventory \
  -F "file=@inventory.csv"

# Send JSON array to replace table:
curl -X PUT http://10.0.2.1:5000/ducklake/tables/metrics \
  -H "Content-Type: application/json" \
  -d '[{"id": 1, "cpu": 12.5}, {"id": 2, "cpu": 18.2}]'
```

#### 2. Append Records to Table (`PATCH /ducklake/tables/<table_name>`)
```bash
curl -X PATCH http://10.0.2.1:5000/ducklake/tables/metrics \
  -H "Content-Type: application/json" \
  -d '[{"id": 3, "cpu": 9.4}]'
```

#### 3. Inspect Table Schema & Preview Rows (`GET /ducklake/tables/<table_name>`)
```bash
curl "http://10.0.2.1:5000/ducklake/tables/inventory?limit=25"
```

#### 4. Download Parquet Binary (`GET /ducklake/tables/<table_name>/download`)
```bash
curl -O http://10.0.2.1:5000/ducklake/tables/inventory/download
```

#### 5. Drop Table (`DELETE /ducklake/tables/<table_name>`)
```bash
curl -X DELETE http://10.0.2.1:5000/ducklake/tables/inventory
```

---

### B. Raw Warehouse File Resources (`/warehouse/files/<path:filename>`)

Stored in `/srv/Warehouse` (no symlinks).

#### 1. Create or Replace Raw File (`PUT /warehouse/files/<path:filename>`)
```bash
# Stream raw text directly:
curl -X PUT http://10.0.2.1:5000/warehouse/files/configs/cluster.conf \
  --data-binary "role=master\nthreads=8"

# Multipart upload:
curl -X PUT http://10.0.2.1:5000/warehouse/files/backups/dump.sqlite \
  -F "file=@dump.sqlite"
```

#### 2. List Warehouse Files (`GET /warehouse/files`)
```bash
curl http://10.0.2.1:5000/warehouse/files
```

#### 3. Read or Download Raw File (`GET /warehouse/files/<path:filename>`)
```bash
# Download raw file:
curl -O http://10.0.2.1:5000/warehouse/files/configs/cluster.conf

# Preview text / CSV / JSONL as structured JSON lines:
curl "http://10.0.2.1:5000/warehouse/files/logs/events.jsonl?preview=true&max_lines=50"
```

#### 4. Delete Raw File (`DELETE /warehouse/files/<path:filename>`)
```bash
curl -X DELETE http://10.0.2.1:5000/warehouse/files/logs/events.jsonl
```

---

### C. Commands & Actions (`POST` Endpoints)

#### 1. Execute Analytical SQL (`POST /ducklake/query`)
Executes vector-accelerated SQL queries on DuckDB across Parquet lake tables and Warehouse datasets.
```bash
curl -X POST http://10.0.2.1:5000/ducklake/query \
  -H "Content-Type: application/json" \
  -d '{"query": "SELECT * FROM cluster_nodes WHERE role = '\''compute'\'';"}'
```
Apps should send values separately, and can work inside one project's tables:
```json
{"query": "SELECT * FROM emails WHERE sender = ?", "params": ["a@example.com"], "project_id": "maildata_db", "max_rows": 20000}
```
`params` are never written to the query history. Results stop at `max_rows` (by default `ducklake.max_query_rows`, at
most `ducklake.max_query_rows_limit`), and `"truncated": true` in the answer says that rows were left out.

#### Giving a project its own Warehouse folder
A project's files live in `/srv/Warehouse/<project>/`. To give it a folder with another name, or several, list them in `server.yaml`:
```yaml
storage:
  project_folders:
    maildata: [MailBoxData]
```
Everything in `/srv/Warehouse/MailBoxData/` then belongs to `maildata`, and the project's file API reads and writes it as `MailBoxData/...`.
Projects used to be in `/srv/Warehouse/default/<project>/`. Files there are still found, and new files sent to that path go to `<project>/`.

CSV, JSON and Parquet files in a folder listed in `project_folders` get no automatic `raw_*` views, because it may hold files from outside, such as mail attachments.

#### Several drives (Warehouse stores)
The Warehouse can be spread over several drives. List each as a store in `server.yaml`; the first one is the default:
```yaml
storage:
  warehouse_sources:
    - {id: default, path: /srv/Warehouse, require_mount: true}
    - {id: usb, path: /mnt/usb/Warehouse, require_mount: true}
    - {id: archive, path: /mnt/old/Warehouse, read_only: true}
  project_stores:
    tvshows: usb            # new files of this project go to the usb store
```
- Files are found in every store. Add `?store=usb` to a `/warehouse/files/...`, `/projects/<id>/files/...` or `/warehouse/upload` request to use one store, or pass `store="usb"` to the Python client.
- Without `store`, an existing file is replaced where it is. A new file goes to the project's store, or the default one.
- `require_mount: true` takes a store offline while its drive isn't mounted. Its catalog entries are kept, and nothing is written to the empty mount folder. Without it, an unmounted drive looks like deleted files.
- `read_only: true` refuses uploads and deletions.
- `GET /warehouse/sources` shows each store's state, files and free space, as does the Warehouse tab.
- In SQL, files outside the default store get views named `raw_<store>_<mount>_<file>`, besides the short `raw_<file>` if that name is free.

Restart the server after adding a store. Files are not moved between stores automatically.

#### 2. Convert Raw Dataset to Parquet (`POST /ducklake/convert`)
Transforms a raw Warehouse dataset (CSV, JSON) into a high-speed columnar Parquet table in `/srv/DuckLake`:
```bash
curl -X POST http://10.0.2.1:5000/ducklake/convert \
  -H "Content-Type: application/json" \
  -d '{"source_file": "telemetry.csv", "table_name": "telemetry"}'
```

#### 3. Synchronize Storage Catalog (`POST /ducklake/sync`)
PostgreSQL holds what is known about every Warehouse file, so a scan only has to find what changed on disk outside DuckLakeHouse. One runs in the background when the server starts. `/ducklake/sync` runs one and waits for it:
```bash
curl -X POST http://10.0.2.1:5000/ducklake/sync
```
`/ducklake/scan` starts one in the background instead, and tells how it went. A scan compares where files are and their size; `{"full": true}` compares every detail of every file, which is slower:
```bash
curl -X POST http://10.0.2.1:5000/ducklake/scan -H "Content-Type: application/json" -d '{"full": true}'
curl http://10.0.2.1:5000/ducklake/scan
```
These are also under **Settings > Maintenance**, with the tasks that join small files and delete old versions.

#### 4. Local AI Chat Completions (`POST /v1/chat/completions`)
OpenAI-compatible chat, limited to `security.ai_allowed_cidrs` unless remote AI is allowed:
```bash
curl -X POST http://10.0.2.1:5000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "OrangePI/qwen2-int4-0.5b",
    "messages": [{"role": "user", "content": "Explain DuckLake architecture."}],
    "temperature": 0.7
  }'
```

#### 5. AI Chat Runtime Toggle (`POST /services/ai`)
Toggle the AI inference service on or off. When disabled, all loaded local models are immediately unloaded from RAM (`gc.collect()`), freeing 800 MB to 2.4 GB of RAM on the 4 GB RISC-V SBC for analytical DuckDB workloads:
```bash
# Check status and loaded models:
curl http://192.168.18.15:5000/services/ai

# Stop AI / Unload all models from RAM:
curl -X POST http://192.168.18.15:5000/services/ai -H "Content-Type: application/json" -d '{"action": "stop"}'

# Toggle AI state:
curl -X POST http://192.168.18.15:5000/services/ai -H "Content-Type: application/json" -d '{"action": "toggle"}'
```

#### 6. Remote AI Access Toggle (`POST /services/remote-ai`)
Toggle whether AI inference endpoints (`/v1/chat/completions`, `/v1/models`) allow clients outside `ai_allowed_cidrs` (also accessible as a switch in the Web Console **Settings** tab):
```bash
# Check status:
curl http://192.168.18.15:5000/services/remote-ai

# Toggle remote AI access:
curl -X POST http://192.168.18.15:5000/services/remote-ai -H "Content-Type: application/json" -d '{"action": "toggle"}'
```

#### 7. Adminer Memory Toggle (`POST /services/adminer`)
Toggle or check the Adminer PHP web server to free or allocate system memory on demand:
```bash
# Check status and memory usage:
curl http://192.168.18.15:5000/services/adminer

# Stop Adminer (free ~25-30 MB RAM):
curl -X POST http://192.168.18.15:5000/services/adminer -H "Content-Type: application/json" -d '{"action": "stop"}'

# Or use the CLI shortcut directly on the server:
adminer stop     # or 'adminer off'
adminer start    # or 'adminer on'
adminer toggle
adminer status
```

---

## 6. AI Models Registry & Inventory

Each AI runtime is a separate module in `ai_backends/` with its own model folder:

| Backend | Runs on | Models | Status |
|---|---|---|---|
| `rv2` | Orange Pi RV2 (`riscv64`) | `models/rv2` (ONNX) | Works |
| `rkllm` | Orange Pi 5 Plus (`aarch64`) | `models/rkllm` | Placeholder |
| `huggingface` | `x86_64` | `models/huggingface` | Placeholder |
| `ollama` | `x86_64`, or anywhere through `ai.ollama_url` | Ollama web service | Works |

`ai.backends: auto` picks by machine type. Set a list, such as `[rv2, ollama]`, to choose yourself. Ollama models are listed as `ollama/<name>`.

Download models with `bin/hf-dl.sh <org/model> [rv2|rkllm|huggingface]`. Scripts for trying ONNX models directly are in `scripts/rv2/`.

### A. List Models Catalog (`GET /ai/models`)
Returns every model the active backends can see (ID, backend, location, context limit and size). Accessible from any client network:
```bash
curl http://192.168.18.15:5000/ai/models
```

### B. Rescan Models on Disk (`POST /ai/models/sync`)
Rescans the model folders and records the models in PostgreSQL:
```bash
curl -X POST http://192.168.18.15:5000/ai/models/sync
```

---

## 7. Web Management Console

Open `http://<server-ip>:5000/` (or `https://ducklake.lab.<your-domain>` when HTTPS is configured via [CA.md](CA.md)) in any web browser to access the unified dashboard:
- **📁 Projects Tab:** View all project partitions, create new projects, inspect project assets, and copy Python SDK / REST snippets.
- **🦆 Analytics Tab:** Filter DuckLake Parquet tables by project/search, download Parquet files, manage snapshots/compaction/inlined flush, and open the interactive DuckDB SQL Console modal.
- **📦 Warehouse Tab:** Browse recursive `/srv/Warehouse` categories and raw files, filter by category/project/format, preview text/log files, convert to Parquet, download, or delete.
- **📥 Import Tab:** Global data ingestion into DuckLake Parquet tables, JSON record streams, and raw `/srv/Warehouse` files.
- **🤖 AI Tab:** Inspect AI backends and their models, view network authorization status, and chat interactively with streaming output.
- **⚙️ Settings Tab:** Toggle **AI Chat Runtime**, **Allow Remote AI Access**, and **Adminer Web UI**, create application API keys, and configure DuckDB memory/threads, allowed CIDRs, AI defaults, and upload limits.
- **📜 Manifest Tab:** Service manifest (`/manifest`) and OpenAPI 3.0 specification (`/openapi.json`) for agent self-discovery.
- **📊 Status Tab:** Live health status (`/status`), PostgreSQL metadata connection state, client IP authorization, and service status cards.

---

## 8. Running the Tests

GitHub runs the linter and tests on every pull request and on every push to `main`. The tests use temporary folders, so they need no PostgreSQL server or AI model. To run them yourself on a development machine (Python 3.11 or newer):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/ruff check .
.venv/bin/pytest -q
```

---

## 9. Documentation & Architecture Guides

* **[POSTGRES.md](POSTGRES.md):** Complete guide to PostgreSQL 16, `pgvector` similarity search, NVMe storage layout, local-only `pg_hba.conf` authentication, Adminer Web UI, and the `pg_import.py` universal dataset importer.
* **[NETWORK.md](NETWORK.md):** Comprehensive reference for dual-Ethernet hardware bridging (`br0` on `10.0.2.1/24`), Linux kernel IP forwarding, `iptables` NAT masquerading, firewall port hardening, and AdGuard Home DNS deployment.
* **[CA.md](CA.md):** Generic, reproducible guide to setting up publicly trusted wildcard Let's Encrypt certificates (`acme.sh` + `acme-dns` CNAME delegation), Caddy HTTPS reverse proxy, local landing page (`lab.<your-domain>`), and automatic renewals.
* **[SETUP.md](SETUP.md):** Step-by-step instructions for RISC-V SBC OS installation, swapfile configuration, `uv` virtual environments, and vendor `onnxruntime` wheel installations.
