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
