# Projects

Projects provide partitioned data isolation for external applications archiving data into the server.

## Project Directory Architecture
Each project `<project_id>` automatically gets dedicated directories:
- Parquet lakes: `/srv/DuckLakeSilver/<project_id>/` and `/srv/DuckLakeGold/<project_id>/`
- Raw Warehouse: `/srv/Warehouse/<project_id>/`

## Project REST Endpoints

### List Projects (`GET /projects`)
Returns all registered projects with table counts, raw file counts, total row counts, and combined disk usage:
```bash
curl http://192.168.18.15:5000/projects
```

### Create Project (`POST /projects`)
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

### Set Up a Project for an App (`POST /projects/setup`)
Creates the project and, if you ask for them, a PostgreSQL database and an API key. The answer has the lines for the app's `.env` file. In the console, use **Projects → New Project**.

This is for administrators, so [sign in](04-sign-in-and-api-keys.md#admin-sign-in) first (`-b jar` sends the session). API keys can't use it.
```bash
curl -b jar -X POST http://10.0.2.1:5000/projects/setup \
  -H "Content-Type: application/json" \
  -d '{"project_id": "recipes", "display_name": "Recipes",
       "ducklake": true, "warehouse": true, "postgres": {"pgvector": true}, "api_key": true}'
```

| Option | If left out | What it makes |
| :--- | :--- | :--- |
| `ducklake` | `true`, if the server has a lake | The project's Silver and Gold schemas |
| `warehouse` | `true` | Its Warehouse folder |
| `postgres` | `false` | A database and an account, both named after the project. `true` includes `pgvector`; `{"pgvector": false}` leaves it out |
| `api_key` | `false` | A key named after the project, and limited to it. Without `ducklake` it is a **Warehouse files only** key |

`env` in the answer uses the same names for every project:
```bash
# Tuesday, December 22, 2026 at 05:10 PM EST: project recipes on DuckLakeHouse
DUCKLAKE_BASE_URL="https://ducklake.lab.<your-domain>"
DUCKLAKE_PROJECT="recipes"
DUCKLAKE_API_KEY="dlh_..."
PG_HOST="10.0.2.1"
PG_PORT="5432"
PG_DB="recipes"
PG_USER="recipes"
PG_PASSWORD="..."
```

* **The password and key are shown once.** The server keeps only hashes of them.
* **`notes`** says what is still missing, such as the line in `pg_hba.conf` that lets project accounts in. See [PostgreSQL](15-postgresql.md#4-a-database-and-account-for-an-app).
* **The API key only works for this project.** An administrator can [add others](04-sign-in-and-api-keys.md#keys-for-some-projects) later.
* **Nothing existing is taken over.** If the database, account or key is there already, the answer is `409` and nothing changes. If a step fails, a new database, account and key are removed again.
* **Turning `ducklake` or `warehouse` off** only means it isn't made now. An upload to the project makes it later.
* `DUCKLAKE_BASE_URL` is `server.console_url` from `server.yaml`, or else the address you used. `PG_HOST` is `postgres.apps_host`, or else the server's address in `postgres.allowed_cidrs`.

### Inspect Project Details & Assets (`GET /projects/<project_id>`)
Returns metadata, table catalog, raw file list, and copyable integration snippets for that project:
```bash
curl http://192.168.18.15:5000/projects/iot_sensors
```

### Delete Project (`DELETE /projects/<project_id>`)
Unassigns project tables/files to default, or purges them from disk if `?purge=true`:
```bash
curl -X DELETE "http://192.168.18.15:5000/projects/iot_sensors?purge=false"
```
The project's PostgreSQL database and API key stay, even with `purge=true`. Revoke the key in **Settings**, and remove the database [on the server](15-postgresql.md#4-a-database-and-account-for-an-app).

## Archiving Data to a Project (For External Applications)

External apps can archive data directly into a project partition using either the **DuckLake Python Client SDK (`ducklake_client.py`)**, RESTful HTTP methods, or direct DuckDB attachment:

### Python SDK Client (`ducklake_client.py`)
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

### RESTful cURL Examples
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

### Direct DuckDB Attachment (`ATTACH`, without specifying `DATA_PATH`)
Because `DATA_PATH` is persisted in PostgreSQL (`ducklake_silver.ducklake_metadata` and `ducklake_gold.ducklake_metadata`), subsequent `ATTACH` statements omit `DATA_PATH`:
```sql
LOAD ducklake;
LOAD postgres;

-- Trusted network mode (or add sslmode=verify-full sslrootcert=... when mTLS is enabled):
ATTACH 'ducklake:postgres:dbname=<your_database> host=10.0.2.1' AS silver (META_SCHEMA 'ducklake_silver');
ATTACH 'ducklake:postgres:dbname=<your_database> host=10.0.2.1' AS gold   (META_SCHEMA 'ducklake_gold');

SELECT * FROM silver.iot_sensors.readings WHERE temp > 23.0 LIMIT 10;
```
