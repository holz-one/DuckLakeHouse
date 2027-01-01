# Configuration

## `server.yaml`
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
  ducklake_silver_dir: "/srv/DuckLakeSilver"  # Parquet data lakes
  ducklake_gold_dir: "/srv/DuckLakeGold"
  warehouse_dir: "/srv/Warehouse"     # Raw data warehouse; see 07-warehouse.md for several drives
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
  enabled: true                       # Pass /v1/* and /api/* requests on to the HomeLabAIsrv hub
  hub_url: "http://10.0.2.1:8800"     # The hub; its app key goes in .env as AI_HUB_KEY (see 11-ai-models.md)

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

## Configuration REST API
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
