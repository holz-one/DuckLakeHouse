# Architecture

Combines an embedded **DuckDB** analytical query engine with **PostgreSQL 16** metadata cataloging, high-speed **Parquet lake storage** on NVMe, and raw dataset warehousing with **Project Partitions**. AI requests are passed on to the [HomeLabAIsrv](https://github.com/holz-one/HomeLabAIsrv) hub, with network-level authorization.

## Modules

- **`app.py`:** The main WSGI web application server (`app:app`), Flask REST API endpoints, web console UI, and security policy gating.
- **`DuckLake.py`:** Standalone lakehouse module implementing DuckDB compute, PostgreSQL metadata cataloging, Parquet storage, Data Inlining buffers, compaction, and file conversions.
- **`ai_proxy.py`:** Passes the OpenAI (`/v1/*`) and Ollama (`/api/*`) requests on to the HomeLabAIsrv hub, which runs the models.

## Overview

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
                                  |    * AI (to the hub): PERMITTED       |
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
       (Silver Parquet)      (Gold Parquet)       (Bronze Raw)         └── ca        (local_ca_*, cert_*)
       ├── main/             ├── main/           ├── <project>/
       └── <project>/        └── <project>/      └── usb3/<project>/
```

## Core Capabilities (Medallion Architecture)
1. **Native DuckLake Engine (`DuckDB >= 2.0.0`):** Analytical query processor using official `ducklake` + `postgres` extensions with immutable Parquet, deletion vectors, and native data inlining.
2. **Metadata Store (`PostgreSQL 16`):** Isolated schemas for Silver (`ducklake_silver`), Gold (`ducklake_gold`), Bronze inventory (`warehouse`), and Certificate Manager (`ca`).
3. **Silver & Gold Lakes (`/srv/DuckLakeSilver`, `/srv/DuckLakeGold`):** Managed exclusively via DuckDB SQL (`DATA_PATH` persisted in `ducklake_metadata` so re-`ATTACH` requires only `META_SCHEMA`).
4. **Multi-Drive Bronze Warehouse (`/srv/Warehouse`):** Raw ingestion zone with a folder per project (`/srv/Warehouse/<project>`), on one or more drives. A drive linked or mounted in it has project folders of its own (`/srv/Warehouse/usb3/<project>`).
5. **Dedicated Project Schemas (`/projects`):** Projects map to DuckLake schemas (`silver.<project>`, `gold.<project>`) and Bronze folders (`/srv/Warehouse/<project>`).
6. **AI through the hub:** OpenAI- and Ollama-compatible addresses (`/v1/*`, `/api/*`) that pass requests on to the HomeLabAIsrv hub, for apps that still point here. Gated to `10.0.2.0/24`. See [AI models](11-ai-models.md).
7. **Web Management Console:** Unified web interface for managing projects, executing SQL queries, inspecting tables/files, chatting with the hub's models, toggling AI and Adminer, and configuring server parameters.
8. **Self-Discovery Manifest (`/manifest`):** Real-time service manifest and OpenAI-compatible tool schemas for local LLMs and agent frameworks.
