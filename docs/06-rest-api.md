# REST API

For the requests of projects, see [Projects](05-projects.md). The server also describes itself at `/openapi.json` and `/manifest`.

## URL Prefix Convention
- **`/v1/` is reserved strictly for OpenAI-compatible AI functions:** `GET /v1/models`, `POST /v1/chat/completions`, `POST /v1/completions` and `POST /v1/embeddings`.
- **`/api/` has the same in Ollama's format:** `/api/chat`, `/api/generate`, `/api/embed`, `/api/embeddings`, `/api/tags`, `/api/ps`, `/api/show` and `/api/version`. Apps written for Ollama can use this server as their Ollama address, if they can send an API key. `num_ctx`, `seed`, `context` and most `keep_alive` values are ignored, and `/api/pull` is refused.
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
- `POST` is reserved strictly for operational commands (`/ducklake/query`, `/ducklake/convert`, `/ducklake/sync`, `/v1/chat/completions`, `/v1/embeddings`, `/api/embed`, `/services/*`).

## DuckLake Table Resources (`/ducklake/tables/<table_name>`)

### Create or Replace Table (`PUT /ducklake/tables/<table_name>`)
```bash
# Upload CSV/Parquet file to replace table:
curl -X PUT http://10.0.2.1:5000/ducklake/tables/inventory \
  -F "file=@inventory.csv"

# Send JSON array to replace table:
curl -X PUT http://10.0.2.1:5000/ducklake/tables/metrics \
  -H "Content-Type: application/json" \
  -d '[{"id": 1, "cpu": 12.5}, {"id": 2, "cpu": 18.2}]'
```

### Append Records to Table (`PATCH /ducklake/tables/<table_name>`)
```bash
curl -X PATCH http://10.0.2.1:5000/ducklake/tables/metrics \
  -H "Content-Type: application/json" \
  -d '[{"id": 3, "cpu": 9.4}]'
```

### Inspect Table Schema & Preview Rows (`GET /ducklake/tables/<table_name>`)
```bash
curl "http://10.0.2.1:5000/ducklake/tables/inventory?limit=25"
```

### Download Parquet Binary (`GET /ducklake/tables/<table_name>/download`)
```bash
curl -O http://10.0.2.1:5000/ducklake/tables/inventory/download
```

### Drop Table (`DELETE /ducklake/tables/<table_name>`)
```bash
curl -X DELETE http://10.0.2.1:5000/ducklake/tables/inventory
```

## Raw Warehouse File Resources (`/warehouse/files/<path:filename>`)

Stored in `/srv/Warehouse` (no symlinks).

### Create or Replace Raw File (`PUT /warehouse/files/<path:filename>`)
```bash
# Stream raw text directly:
curl -X PUT http://10.0.2.1:5000/warehouse/files/configs/cluster.conf \
  --data-binary "role=master\nthreads=8"

# Multipart upload:
curl -X PUT http://10.0.2.1:5000/warehouse/files/backups/dump.sqlite \
  -F "file=@dump.sqlite"
```

### List Warehouse Files (`GET /warehouse/files`)
```bash
curl http://10.0.2.1:5000/warehouse/files
```

### Read or Download Raw File (`GET /warehouse/files/<path:filename>`)
```bash
# Download raw file:
curl -O http://10.0.2.1:5000/warehouse/files/configs/cluster.conf

# Preview text / CSV / JSONL as structured JSON lines:
curl "http://10.0.2.1:5000/warehouse/files/logs/events.jsonl?preview=true&max_lines=50"
```

### Delete Raw File (`DELETE /warehouse/files/<path:filename>`)
```bash
curl -X DELETE http://10.0.2.1:5000/warehouse/files/logs/events.jsonl
```

## Commands & Actions (`POST` Endpoints)

### Execute Analytical SQL (`POST /ducklake/query`)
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

### Convert Raw Dataset to Parquet (`POST /ducklake/convert`)
Transforms a raw Warehouse dataset (CSV, JSON) into a high-speed columnar Parquet table in the lake:
```bash
curl -X POST http://10.0.2.1:5000/ducklake/convert \
  -H "Content-Type: application/json" \
  -d '{"source_file": "telemetry.csv", "table_name": "telemetry"}'
```

### Synchronize Storage Catalog (`POST /ducklake/sync`)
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

### Local AI Chat Completions (`POST /v1/chat/completions`)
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

### Embeddings (`POST /v1/embeddings`, `POST /api/embed`)
Turns texts into vectors for search, with the same access rules as chat. The texts are not logged. `/v1/embeddings` answers like OpenAI and `/api/embed` like Ollama:
```bash
curl -X POST http://10.0.2.1:5000/v1/embeddings \
  -H "Content-Type: application/json" \
  -d '{"model": "embeddinggemma-2", "input": ["task: search result | query: How do I bridge network ports?"]}'
```
`input` is a text or a list of texts, and `dimensions` shortens the vectors. See [AI models](11-ai-models.md#embedding-models) for the models and limits.

### AI Chat Runtime Toggle (`POST /services/ai`)
Toggle the AI inference service on or off. When disabled, all loaded local models are immediately unloaded from RAM (`gc.collect()`), freeing 800 MB to 2.4 GB of RAM on the 4 GB RISC-V SBC for analytical DuckDB workloads:
```bash
# Check status and loaded models:
curl http://192.168.18.15:5000/services/ai

# Stop AI / Unload all models from RAM:
curl -X POST http://192.168.18.15:5000/services/ai -H "Content-Type: application/json" -d '{"action": "stop"}'

# Toggle AI state:
curl -X POST http://192.168.18.15:5000/services/ai -H "Content-Type: application/json" -d '{"action": "toggle"}'
```

### Remote AI Access Toggle (`POST /services/remote-ai`)
Toggle whether AI inference endpoints (`/v1/chat/completions`, `/v1/embeddings`, `/api/embed`, `/v1/models`) allow clients outside `ai_allowed_cidrs` (also accessible as a switch in the Web Console **Settings** tab):
```bash
# Check status:
curl http://192.168.18.15:5000/services/remote-ai

# Toggle remote AI access:
curl -X POST http://192.168.18.15:5000/services/remote-ai -H "Content-Type: application/json" -d '{"action": "toggle"}'
```

### Adminer Memory Toggle (`POST /services/adminer`)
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
