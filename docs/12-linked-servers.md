# Linked servers (nodes)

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

## Helper Nodes
Tick **Helps with queries** beside a node to have it run heavy searches of this server's tables. Use it for a node that is faster than this server. The node reads the Parquet files it needs over the network, and keeps no data of its own from them after a restart.

- A query is sent if it is a single `SELECT` of lake tables that take at least `ducklake.helper_min_mb` together (20 MB). Queries of Warehouse files, views and everything that writes run here.
- After each change to a lake, this server first copies its catalog for the helper, in the background. Until that is done it runs queries itself, so answers are never out of date.
- If the helper is off, busy or fails, this server runs the query. `ran_on` in the answer names the helper that was used.
- `"run_on": "local"` in `POST /ducklake/query` keeps a query here, and `"helper"` also sends a small one.
- A read-only key is enough. The helper gets a separate key that only opens this lake's files, works only from its address, and changes when this server restarts. It can read every project's tables, so only use nodes you trust.
- The files travel over plain `http://`, so a helper must have a private address. It needs DuckDB's `httpfs` extension, which is downloaded on first use.
