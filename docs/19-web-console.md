# Web console

Open `http://<server-ip>:5000/` (or `https://ducklake.lab.<your-domain>` when HTTPS is configured via [HTTPS certificates](17-https-certificates.md)) in any web browser to access the unified dashboard:
- **📁 Projects Tab:** View all project partitions, create new projects (with a PostgreSQL database, API key and `.env` lines if you like), inspect project assets, and copy Python SDK / REST snippets.
- **🦆 Analytics Tab:** Filter DuckLake Parquet tables by project/search, download Parquet files, manage snapshots/compaction/inlined flush, and open the interactive DuckDB SQL Console modal.
- **📦 Warehouse Tab:** Browse recursive `/srv/Warehouse` categories and raw files, filter by category/project/format, preview text/log files, convert to Parquet, download, or delete.
- **📥 Import Tab:** Global data ingestion into DuckLake Parquet tables, JSON record streams, and raw `/srv/Warehouse` files.
- **🤖 AI Tab:** Inspect AI backends and their models, view network authorization status, and chat interactively with streaming output.
- **⚙️ Settings Tab:** Toggle **AI Chat Runtime**, **Allow Remote AI Access**, and **Adminer Web UI**, create application API keys, manage linked servers and [machines](21-machines.md), and configure DuckDB memory/threads, allowed CIDRs, AI defaults, and upload limits.
- **📜 Manifest Tab:** Service manifest (`/manifest`) and OpenAPI 3.0 specification (`/openapi.json`) for agent self-discovery.
- **📊 Status Tab:** Live health status (`/status`), PostgreSQL metadata connection state, client IP authorization, and service status cards.
