# Orange Pi RV2 PostgreSQL 16 & pgvector Server Guide

This document details the configuration, architecture, storage placement, client authentication, and administration of the PostgreSQL 16 database and Adminer Web UI deployment on the Orange Pi RV2 (`riscv64`, 4 GB RAM).

For network topology, dual-Ethernet bridge (`br0`), NAT masquerading, firewall rules, and AdGuard Home, refer to [Network](16-network.md).

---

## 1. System & Database Architecture Overview

| Component | Detail | Notes |
| :--- | :--- | :--- |
| **Board / SoC** | Orange Pi RV2 (SpacemiT K1 / Ky X1, 8 cores @ 1.6 GHz) | Native `riscv64` architecture |
| **Operating System** | Ubuntu 24.04.5 LTS (Noble Numbat) | Kernel `6.6.63-ky` |
| **PostgreSQL Version** | **PostgreSQL 16.15** | Official Ubuntu Noble native `riscv64` build |
| **Vector Extension** | **`pgvector` 0.6.0** | HNSW & IVFFlat index support, up to 16,000 dimensions |
| **Storage Location** | **`/srv/postgresql/16/main`** | Located on 476 GB NVMe drive (`nvme0n1p1`, >450 GB free) |
| **Database Port** | **`5432`** | Standard PostgreSQL TCP port |
| **Web Admin Interface** | **Adminer 4.8.1** (Port `8080`) | Powered by PHP 8.3 CLI with Dracula dark theme |
| **Primary User / DB** | **`orangepi` / `orangepi`** | Superuser, for the lake's catalog and administration. Apps get [accounts of their own](#4-a-database-and-account-for-an-app) |

---

## 2. Storage & NVMe Placement

To prevent root partition exhaustion and maximize I/O throughput for WAL (Write-Ahead Logging), vacuum operations, and vector indexing, the database cluster was moved from `/var/lib/postgresql` to the NVMe storage partition:

* **Mount Point:** `/srv` (476 GB NVMe partition)
* **Data Directory:** `/srv/postgresql/16/main`
* **Permissions:** Owner `postgres:postgres`, mode `700`

Configured in `/etc/postgresql/16/main/postgresql.conf`:
```ini
data_directory = '/srv/postgresql/16/main'
```

---

## 3. PostgreSQL Client Authentication (`pg_hba.conf`) & Schema Isolation

PostgreSQL supports three modes via `setup_postgres_server.sh` (`--trusted-network`, `--mtls`, `--local-only`):
* **`trusted_network` (default before SSL certs):** Allows `local` `peer`, loopback `127.0.0.1/32` `scram-sha-256`, and trusted cluster subnet `10.0.2.0/24` `scram-sha-256`, while `iptables` drops port `5432` on WAN (`wlan0`).
* **`mtls` (when Local CA certs are provisioned):** Enables `ssl = on` and requires `hostssl ... cert` (`sslmode=verify-full` / `verify-ca`).
* **Pooling note:** If PgBouncer is placed in front of PostgreSQL, it **must** run in `pool_mode = session` (never `transaction` mode) for DuckLake catalog locking safety.

All application tables are isolated from DuckLake's native schemas:
* `ducklake_silver` / `ducklake_gold`: Managed exclusively by DuckDB's `ducklake` extension (`ducklake_metadata`, `ducklake_snapshot`, `ducklake_schema`, `ducklake_table`, `ducklake_column`, `ducklake_data_file`, `ducklake_delete_file`, `ducklake_inlined_data_*`).
* `warehouse`: Bronze raw inventory, storage mounts, projects, and query telemetry.
* `ai`: no longer used. It held the AI model registry and chat logs before AI moved to the HomeLabAIsrv hub; an existing one is kept until you drop it.
* `ca`: Certificate distribution tokens, and Local Internal CA records.

Client authentication in `/etc/postgresql/16/main/pg_hba.conf`:

```
# TYPE  DATABASE        USER            ADDRESS                 METHOD
local   all             postgres                                peer
local   all             orangepi                                peer
host    all             orangepi        127.0.0.1/32            scram-sha-256
host    all             orangepi        ::1/128                 scram-sha-256
host    all             orangepi        10.0.2.0/24             scram-sha-256   # not with --local-only
# Accounts of projects, each only to the database of the same name
host    sameuser        +project_apps   127.0.0.1/32            scram-sha-256
host    sameuser        +project_apps   10.0.2.0/24             scram-sha-256   # not with --local-only
```

### Authentication Policy Matrix

| Client Source | Connection Type | Authentication Method | Usage & Purpose |
| :--- | :--- | :--- | :--- |
| **DuckLake Server (`ducklakehouse`)** | `/var/run/postgresql` (Unix Socket) | **`peer`** | Zero-password local socket access for `orangepi` / `postgres` only |
| **Local TCP Loopback** | `127.0.0.1:5432` | **`scram-sha-256`** | Password-authenticated loopback access for local Adminer UI |
| **Wired network** | `br0` (`10.0.2.0/24`) | **`scram-sha-256`** | Apps with an account of their own, each for one database. Disabled with `--local-only` |
| **Wi-Fi and routed networks** | `wlan0` | **DISABLED** | `iptables` drops port 5432, and `pg_hba.conf` has no line for other addresses |

> [!NOTE]
> Only devices connected directly to the wired network reach port 5432. With `--local-only`, nothing outside the server does (`listen_addresses = 'localhost'`, and `iptables` drops the port on every other interface). Apps use the lake through the REST API or Python client on port `5000`, and never need the catalog database. See [Network](16-network.md) for firewall details.

---

## 4. A Database and Account for an App

An app that needs PostgreSQL itself, for example to search embeddings with `pgvector`, gets its own database and its own account. Don't give apps the `orangepi` account, and don't use `trust` for it: it is a superuser, so whoever connects with it can read and delete every database, including the lake's catalog, and run commands on the server.

**New projects:** tick **PostgreSQL database** under **Projects → New Project**, or use [`POST /projects/setup`](05-projects.md#set-up-a-project-for-an-app-post-projectssetup). It makes the database and account and returns the app's `.env` lines.

One line in `pg_hba.conf` lets in the accounts of all projects, each only to the database of the same name (`sameuser`). `setup_postgres_server.sh` and `install.sh` write it. On a server set up before this, add it once:

```bash
sudo cp -p /etc/postgresql/16/main/pg_hba.conf{,.$(date +%Y%m%d-%H%M%S).bak}
echo 'host    sameuser        +project_apps   10.0.2.0/24             scram-sha-256' | sudo tee -a /etc/postgresql/16/main/pg_hba.conf
sudo -u postgres psql -c 'SELECT line_number, error FROM pg_hba_file_rules WHERE error IS NOT NULL'   # must be empty
sudo systemctl reload postgresql
```

`project_apps` is a group without a login of its own. With `--mtls`, project accounts need their password and a client certificate from the Local CA.

**By hand,** or for a database that exists already, such as `basedknowledge` of [BasedKnowledge](https://github.com/holz-one/BasedKnowledge):

```bash
# 1. The database, closed to other accounts, with pgvector (only a superuser can add it)
createdb basedknowledge
psql -d basedknowledge -c 'CREATE EXTENSION IF NOT EXISTS vector'
psql -d basedknowledge -c 'REVOKE ALL ON DATABASE basedknowledge FROM PUBLIC'

# 2. The account, without special rights. \password asks for the password, so it isn't kept in the shell's history
createuser --no-superuser --no-createdb --no-createrole basedknowledge
psql -d basedknowledge -c 'GRANT CONNECT, TEMPORARY ON DATABASE basedknowledge TO basedknowledge'
psql -d basedknowledge -c 'GRANT CREATE ON SCHEMA public TO basedknowledge'
psql -c '\password basedknowledge'

# 3. Into the group that pg_hba.conf lets in. The first setup of a project makes the group; if there was none yet:
#    createuser --no-login project_apps
psql -c 'GRANT project_apps TO basedknowledge'
```

If the tables were made with another account, give them to the new one: `ALTER TABLE document_embeddings OWNER TO basedknowledge;`

From another machine on the wired network:

```bash
psql -h 10.0.2.1 -U basedknowledge -d basedknowledge
```

* **Use the address `10.0.2.1`.** A name such as `ducklake.lab.<your-domain>` may lead to the Wi-Fi address, where the port is closed.
* **`setup_postgres_server.sh` and `install.sh` write `pg_hba.conf` anew.** The line for `+project_apps` is included; lines you added yourself are lost.
* **To change a password,** run `psql -c '\password basedknowledge'` and update the app's `.env`.
* **To remove an app's database,** run `dropdb basedknowledge` and `dropuser basedknowledge`. This deletes its data.
* The connection is not encrypted unless `ssl` is on (`--mtls`), but the password itself is never sent.

---

## 5. Adminer Web Interface

Adminer provides a lightweight, responsive web management interface for PostgreSQL, running as a systemd service (`adminer.service`) via the PHP 8.3 CLI built-in web server:

* **URL:** `http://<server-ip>:8080/`
* **Document Root:** `/opt/adminer`
* **Theme:** Dracula dark theme (`/opt/adminer/adminer.css`)

### Automatic Loopback Translation
PHP applications default `localhost` to UNIX sockets, which triggers PostgreSQL `peer` authentication (causing permission errors because Adminer runs as `www-data`). Adminer's configuration automatically translates any empty or `localhost` connection into `127.0.0.1` (TCP loopback with `scram-sha-256` authentication), and pre-populates:
* **System:** `PostgreSQL`
* **Server:** `127.0.0.1`
* **Username:** `orangepi`
* **Database:** `orangepi`

---

## 6. Working with PostgreSQL & `pgvector`

### A. Terminal Access (on the board)
Connect directly without a password using Linux peer authentication:
```bash
psql
```

### B. Setting or Changing the User Password
To change the password for `orangepi` (used for Adminer and TCP logins):
```bash
psql -c '\password orangepi'
```

### C. Local Python Client Example (`psycopg` + `pgvector` on RV2)

From code running locally on the Orange Pi RV2 as `orangepi` (Unix socket):

```python
import psycopg
from pgvector.psycopg import register_vector

# Connect locally via Unix domain socket (peer authentication):
conn = psycopg.connect("dbname=orangepi user=orangepi")
register_vector(conn)

with conn.cursor() as cur:
    cur.execute("SELECT id, title, embedding FROM sample_vectors LIMIT 5;")
    for row in cur.fetchall():
        print(row)
```

### D. Testing Vector Similarity Operations

Connect to `psql` and run:

```sql
-- 1. Create a table with a 3-dimensional vector
CREATE TABLE sample_vectors (
    id bigserial PRIMARY KEY,
    title text,
    embedding vector(3)
);

-- 2. Insert test vectors
INSERT INTO sample_vectors (title, embedding) VALUES
    ('Document A', '[1.0, 2.0, 3.0]'),
    ('Document B', '[1.1, 2.1, 2.9]'),
    ('Document C', '[9.0, 8.0, 7.0]');

-- 3. Query nearest neighbors using Cosine Distance (<=>)
SELECT 
    title, 
    embedding <=> '[1.0, 2.0, 3.0]' AS cosine_distance
FROM sample_vectors
ORDER BY cosine_distance ASC;

-- 4. Create an HNSW index for fast approximate search
CREATE INDEX ON sample_vectors USING hnsw (embedding vector_cosine_ops);
```

### E. Python Client Example (`psycopg` + `pgvector`)

```python
import psycopg
from pgvector.psycopg import register_vector

# From the wired network, with the app's own account (see section 4):
conn = psycopg.connect("host=10.0.2.1 dbname=basedknowledge user=basedknowledge password=...")
register_vector(conn)

with conn.cursor() as cur:
    cur.execute("SELECT id, title, embedding FROM sample_vectors LIMIT 5;")
    for row in cur.fetchall():
        print(row)
```

---

## 7. Automated Setup Script (`setup_postgres_server.sh`)

An automated, idempotent installer script is located at `/cluster/setup_postgres_server.sh`.

### How to Run:
```bash
# Run with default settings:
sudo /cluster/setup_postgres_server.sh

# Or run with a pre-set password:
sudo PG_PASSWORD="my_secure_password" /cluster/setup_postgres_server.sh
```

### Environment Variables:
* `PG_USER`: Database username (default: the account that ran `sudo`)
* `PG_DB`: Database name (default: same as the user)
* `PG_PASSWORD`: Password for the user (optional)

---

## 8. Service Management & Maintenance

### Check Service Status
```bash
# PostgreSQL status
sudo systemctl status postgresql

# Adminer Web UI status
sudo systemctl status adminer
```

### Restart Services
```bash
sudo systemctl restart postgresql
sudo systemctl restart adminer
```

### Check Storage Usage
```bash
df -h /srv
du -sh /srv/postgresql/16/main
```

### Database Maintenance
```bash
# Run VACUUM ANALYZE across all tables:
psql -U orangepi -d orangepi -c "VACUUM (VERBOSE, ANALYZE);"

# Check database size:
psql -U orangepi -d orangepi -c "SELECT pg_size_pretty(pg_database_size('orangepi'));"
```

---

## 9. Universal Dataset Importer (`pg_import.py`)

A high-performance CLI utility is available at `/cluster/pg_import.py` to import tabular datasets directly into PostgreSQL.

### A. Supported Formats & Capabilities

| Format | Extensions | Engine / Libraries | Multi-Table / Multi-Sheet |
| :--- | :--- | :--- | :--- |
| **SQLite** | `.sqlite`, `.db`, `.sqlite3` | `sqlite3` (built-in) | Imports all tables or `--source-table` |
| **DuckDB** | `.duckdb`, `.ddb` | `duckdb` | Imports all tables or `--source-table` |
| **Parquet** | `.parquet`, `.pq` | `duckdb` | High-speed columnar streaming into PostgreSQL |
| **CSV / TSV** | `.csv`, `.tsv`, `.txt`, `.tab` | `pandas` + `csv.Sniffer` | Auto-detects delimiter, chunked stream |
| **Excel** | `.xlsx`, `.xls` | `openpyxl`, `xlrd` | Imports all sheets or `--sheet <name>` |
| **Calc (LibreOffice)** | `.ods` | `odfpy` | Imports all sheets or `--sheet <name>` |

### B. Core Features

* **High-Throughput Streaming:** Uses PostgreSQL `COPY ... FROM STDIN` streaming via `psycopg` (binary/text protocol) rather than slow individual `INSERT` statements.
* **Safe Identifier Sanitization:** Automatically normalizes table and column names to lowercase alphanumeric PostgreSQL standards, cleans reserved words, and deduplicates identical headers.
* **Smart Type Inference & Affinity Handling:** In addition to mapping native datatypes (dates, booleans, floating-point numbers, bigints, text), automatically resolves SQLite affinity quirks (e.g. text stored in numeric-affinity columns).
* **Modes:**
  * `--mode replace` (default): Drops existing table (`DROP TABLE IF EXISTS ... CASCADE`) and recreates it.
  * `--mode append`: Inserts into existing table schema without dropping.
  * `--mode fail`: Aborts if table already exists.
* **Preview Mode (`--preview` / `-n`):** Inspects schema, column types, and prints an aligned ASCII table preview of the first 5 rows without connecting to or modifying PostgreSQL.
* **List Mode (`--list` / `-l`):** Lists all tables or sheets present in the source file along with row counts.

### C. CLI Usage Examples

```bash
# Activate Python environment on the RV2:
source /cluster/.venv/bin/activate

# 1. Preview a Parquet dataset or Excel file without touching the database:
./pg_import.py dataset.parquet --preview
./pg_import.py sales_data.xlsx --preview

# 2. List sheets in a LibreOffice Calc spreadsheet:
./pg_import.py finances.ods --list

# 3. Import a Parquet file directly into PostgreSQL:
./pg_import.py corpus.parquet -d orangepi -t corpus

# 4. Import all tables from an SQLite database into schema 'analytics':
./pg_import.py app.db -d orangepi -s analytics

# 5. Import a CSV file into a specific table:
./pg_import.py customers.csv -d orangepi -t customers

# 6. Import DuckDB database into schema 'warehouse':
./pg_import.py metrics.duckdb -d orangepi -s warehouse

# 7. Import a specific sheet from Excel, appending to an existing table:
./pg_import.py monthly_report.xlsx --sheet "November" -t monthly_sales --mode append
```
