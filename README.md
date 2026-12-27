# DuckLakeHouse

![DuckLakeHouse](static/ducklake_hero.jpg)

A data server for small Linux machines: an analytical lakehouse, a store for raw files, and a local AI chat service. It
is developed and tested on an Orange Pi RV2 (8-core `riscv64`, 4 GB RAM).

- **Lakehouse:** SQL with DuckDB over Parquet tables (DuckLake), with the catalog in PostgreSQL 16.
- **Warehouse:** raw files of any size on one or more drives, with uploads that resume, a viewer and an Android app.
- **Projects:** each app gets its own tables and folder.
- **Local AI:** OpenAI-compatible chat with ONNX models or Ollama.
- **Access:** a web console, a REST API and a Python client, with API keys and admin sign-in.

## Quick start

On Ubuntu or Debian:

```bash
git clone https://github.com/holz-one/DuckLakeHouse.git /cluster
cd /cluster
sudo ./install.sh
```

Open `http://<server-ip>:5000/`. Then add yourself as administrator, on the server:

```bash
.venv/bin/python auth.py add you@example.com
```

Use it from Python, with an API key from **Settings → Application API Keys** in `DUCKLAKE_API_KEY`:

```bash
curl -O http://<server-ip>:5000/ducklake_client.py
```

```python
from ducklake_client import DuckLakeClient

lake = DuckLakeClient(base_url="http://<server-ip>:5000", project="iot_sensors")
lake.write_table("readings", [{"device_id": "esp32_01", "temp": 24.3}], mode="append")
print(lake.query("SELECT * FROM readings").rows)
```

## Documentation

| | |
|---|---|
| **Start here** | |
| [01 Installation](docs/01-installation.md) | What `install.sh` does, and its options |
| [02 Architecture](docs/02-architecture.md) | Modules, networks and storage |
| [03 Configuration](docs/03-configuration.md) | `server.yaml`, security settings, `/config` |
| [04 Sign-in and API keys](docs/04-sign-in-and-api-keys.md) | Administrators, and keys for apps |
| **Using it** | |
| [05 Projects](docs/05-projects.md) | Separate data per app; Python, cURL and DuckDB examples |
| [06 REST API](docs/06-rest-api.md) | Tables, files, SQL and services |
| [07 Warehouse](docs/07-warehouse.md) | Project folders, several drives, the file server |
| [08 Uploads](docs/08-uploads.md) | Large files from Linux and Android |
| [09 Viewer](docs/09-viewer.md) | Mail, documents, pictures and video in the browser |
| [10 Android app](docs/10-android-app.md) | Building and offering the upload app |
| [11 AI models](docs/11-ai-models.md) | Backends, downloads and the model list |
| **Several machines** | |
| [12 Linked servers](docs/12-linked-servers.md) | Copying tables between servers, and helper nodes |
| [13 Two machines](docs/13-two-machines.md) | PostgreSQL elsewhere, or moving the lake |
| [21 Machines](docs/21-machines.md) | A list of all servers and workers, shared settings files, and commands over SSH |
| [14 Performance](docs/14-performance.md) | What limits speed, and HTML5 video |
| **Running the server** | |
| [15 PostgreSQL](docs/15-postgresql.md) | Setup, `pgvector`, Adminer, `pg_import.py` |
| [16 Network](docs/16-network.md) | Bridge, firewall and AdGuard Home |
| [17 HTTPS certificates](docs/17-https-certificates.md) | Caddy, Let's Encrypt and the local CA |
| [18 Orange Pi RV2](docs/18-orange-pi-rv2.md) | Ubuntu, RISC-V packages and testing models |
| **Reference** | |
| [19 Web console](docs/19-web-console.md) | What each tab does |
| [20 Testing](docs/20-testing.md) | Running the linter and tests |
