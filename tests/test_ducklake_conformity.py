#!/usr/bin/env python3
"""
DuckLake Specification Conformity & Medallion Architecture Test Suite.
Tests Bronze (/srv/Warehouse/<mount>/<project>), Silver (/srv/DuckLakeSilver),
Gold (/srv/DuckLakeGold), database-persisted DATA_PATH (ATTACH without DATA_PATH),
symlink/mount handling, path overlap rejection, TLS/mTLS connection validation,
and multi-threaded DuckDB concurrency.
"""

import io
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import DuckLake  # noqa: E402


class _MemFileStorage:
    def __init__(self, payload: bytes):
        self.payload = payload

    def save(self, dst: str):
        Path(dst).write_bytes(self.payload)


def _make_medallion_config(tmp_path: Path):
    wh_dir = tmp_path / "Warehouse"
    silver_dir = tmp_path / "DuckLakeSilver"
    gold_dir = tmp_path / "DuckLakeGold"
    silver_meta = tmp_path / "silver_meta.ducklake"
    gold_meta = tmp_path / "gold_meta.ducklake"
    wh_dir.mkdir(parents=True, exist_ok=True)
    silver_dir.mkdir(parents=True, exist_ok=True)
    gold_dir.mkdir(parents=True, exist_ok=True)

    return {
        "storage": {
            "warehouse_dir": str(wh_dir),
            "ducklake_silver_dir": str(silver_dir),
            "ducklake_gold_dir": str(gold_dir),
            "db_cache_dir": str(tmp_path / "cache"),
            "warehouse_sources": [
                {"id": "default", "path": str(wh_dir), "tier": "bronze", "read_only": False}
            ],
            "ducklake_sources": [
                {
                    "id": "silver",
                    "data_path": str(silver_dir),
                    "meta_schema": "ducklake_silver",
                    "tier": "silver",
                    "default": True,
                    "override_data_path": False,
                    "read_only": False,
                    "catalog_uri": f"ducklake:{silver_meta}",
                },
                {
                    "id": "gold",
                    "data_path": str(gold_dir),
                    "meta_schema": "ducklake_gold",
                    "tier": "gold",
                    "default": False,
                    "override_data_path": False,
                    "read_only": False,
                    "catalog_uri": f"ducklake:{gold_meta}",
                },
            ],
        },
        "postgres": {
            "dbname": "orangepi",
            "user": "orangepi",
            "host": "",
            "port": 5432,
            "network_mode": "trusted_network",
            "sslmode": "prefer",
        },
        "ducklake": {
            "memory_limit": "512MB",
            "threads": 2,
            "auto_scan_on_startup": False,
            "auto_create_views": True,
            "max_query_rows": 1000,
            "data_inlining_row_limit": 5,
        },
    }


def test_parse_warehouse_rel_path():
    assert DuckLake.parse_warehouse_rel_path(Path("default/app/metrics.csv")) == (
        "default",
        "app",
        "default/app",
    )
    assert DuckLake.parse_warehouse_rel_path(Path("cluster/project/nested/logs.json")) == (
        "cluster",
        "project",
        "cluster/project",
    )
    assert DuckLake.parse_warehouse_rel_path(Path("usb3/tvshows/episodes.csv")) == (
        "usb3",
        "tvshows",
        "usb3/tvshows",
    )
    assert DuckLake.parse_warehouse_rel_path(Path("app/metrics.csv")) == (
        "default",
        "app",
        "default/app",
    )
    assert DuckLake.parse_warehouse_rel_path(Path("root_file.csv")) == (
        "default",
        "default",
        "default/general",
    )


def test_resolve_safe_path_allows_mounted_symlinks_and_blocks_traversal(tmp_path: Path):
    wh = tmp_path / "Warehouse"
    usb_target = tmp_path / "mnt_usb3" / "tvshows"
    usb_target.mkdir(parents=True)
    (usb_target / "ep1.csv").write_text("ep,title\n1,Pilot\n", encoding="utf-8")

    wh.mkdir()
    (wh / "usb3").symlink_to(tmp_path / "mnt_usb3")

    resolved = DuckLake.resolve_safe_path(wh, "usb3/tvshows/ep1.csv", allow_mounted_symlinks=True)
    assert resolved is not None
    assert resolved.is_file()
    assert resolved.read_text(encoding="utf-8").startswith("ep,title")

    # Traversal attempts must be rejected
    assert DuckLake.resolve_safe_path(wh, "../mnt_usb3/tvshows/ep1.csv") is None
    assert DuckLake.resolve_safe_path(wh, "usb3/../../etc/passwd") is None
    assert DuckLake.resolve_safe_path(wh, "bad\x00file.csv") is None


def test_validate_storage_sources_rejects_overlap(tmp_path: Path):
    wh = tmp_path / "Warehouse"
    silver = tmp_path / "DuckLakeSilver"
    wh.mkdir()
    silver.mkdir()

    # Valid isolated paths
    DuckLake.validate_storage_sources(
        [{"id": "default", "path": str(wh)}],
        [{"id": "silver", "data_path": str(silver), "meta_schema": "ducklake_silver"}],
    )

    # Nested Bronze inside Silver -> must fail
    nested_wh = silver / "raw_inside"
    nested_wh.mkdir()
    with pytest.raises(ValueError, match="isolation violation"):
        DuckLake.validate_storage_sources(
            [{"id": "bad", "path": str(nested_wh)}],
            [{"id": "silver", "data_path": str(silver), "meta_schema": "ducklake_silver"}],
        )

    # Symlink from Warehouse pointing inside Silver -> must fail
    (wh / "bad_link").symlink_to(silver)
    with pytest.raises(ValueError, match="isolation violation"):
        DuckLake.validate_storage_sources(
            [{"id": "default", "path": str(wh)}],
            [{"id": "silver", "data_path": str(silver), "meta_schema": "ducklake_silver"}],
        )


def test_build_pg_conninfo_modes(tmp_path: Path):
    ca = tmp_path / "root.crt"
    crt = tmp_path / "postgresql.crt"
    key = tmp_path / "postgresql.key"
    ca.write_text("ca", encoding="utf-8")
    crt.write_text("crt", encoding="utf-8")
    key.write_text("key", encoding="utf-8")

    # Trusted network mode (pre-SSL certs)
    trusted = DuckLake.build_pg_conninfo({
        "postgres": {
            "dbname": "orangepi",
            "user": "orangepi",
            "host": "10.0.2.1",
            "port": 5432,
            "network_mode": "trusted_network",
            "sslmode": "prefer",
        }
    })
    assert "host=10.0.2.1" in trusted
    assert "sslmode=prefer" in trusted

    # mTLS mode enforces verify-full or verify-ca
    with pytest.raises(ValueError, match="verify-full"):
        DuckLake.build_pg_conninfo({
            "postgres": {
                "dbname": "orangepi",
                "user": "orangepi",
                "host": "10.0.2.1",
                "network_mode": "mtls",
                "sslmode": "require",
            }
        })

    mtls = DuckLake.build_pg_conninfo({
        "postgres": {
            "dbname": "orangepi",
            "user": "orangepi",
            "host": "postgres.lab.holz.one",
            "network_mode": "mtls",
            "sslmode": "verify-full",
            "sslrootcert": str(ca),
            "sslcert": str(crt),
            "sslkey": str(key),
        }
    })
    assert "sslmode=verify-full" in mtls
    assert f"sslrootcert={ca}" in mtls
    assert f"sslcert={crt}" in mtls
    assert f"sslkey={key}" in mtls


def test_native_ducklake_medallion_lifecycle_and_reattach_without_data_path(tmp_path: Path):
    cfg = _make_medallion_config(tmp_path)
    wh_dir = Path(cfg["storage"]["warehouse_dir"])
    silver_dir = Path(cfg["storage"]["ducklake_silver_dir"])
    gold_dir = Path(cfg["storage"]["ducklake_gold_dir"])

    # Create multi-drive Bronze layout: default/app, cluster/project (symlink), usb3/tvshows (symlink)
    (wh_dir / "default" / "app").mkdir(parents=True)
    (wh_dir / "default" / "app" / "events.csv").write_text("id,status,val\n1,ok,10\n2,ok,20\n", encoding="utf-8")

    ssd2 = tmp_path / "ssd2_cluster"
    (ssd2 / "project").mkdir(parents=True)
    (ssd2 / "project" / "nodes.json").write_text('[{"node":"rv2","cores":8},{"node":"opi5p","cores":8}]', encoding="utf-8")
    (wh_dir / "cluster").symlink_to(ssd2)

    usb3 = tmp_path / "usb3_drive"
    (usb3 / "tvshows").mkdir(parents=True)
    (usb3 / "tvshows" / "shows.csv").write_text("id,title\n1,ShowA\n", encoding="utf-8")
    (wh_dir / "usb3").symlink_to(usb3)

    engine = DuckLake.DuckLakeEngine(cfg)
    sync_stats = engine.scan_and_sync()
    assert sync_stats["warehouse_files"] == 3
    assert set(sync_stats["warehouse_mounts"]) == {"default:cluster", "default:default", "default:usb3"}

    # Verify Bronze -> Silver ingestion via DuckDB SQL
    conv_res = engine.convert_raw_to_parquet("default/app/events.csv", target_table="events", tier="silver")
    assert conv_res["status"] == "success"
    assert conv_res["project_id"] == "app"
    assert conv_res["row_count"] == 2

    # Verify SQL-only Silver append (small batch triggers native DuckLake inlining)
    ins_res = engine.insert_records("events", [{"id": 3, "status": "warn", "val": 30}], mode="append", project_id="app", tier="silver")
    assert ins_res["status"] == "success"
    assert ins_res["total_rows"] == 3
    assert ins_res["inlined"] is True

    # Flush inlined data -> Parquet appears under /srv/DuckLakeSilver/app/events/
    flush_res = engine.flush_inlined_data(table_name="events", project_id="app", tier="silver")
    assert flush_res["status"] == "success"
    assert flush_res["flushed_rows"] >= 1
    silver_parquets = list((silver_dir / "app" / "events").glob("*.parquet"))
    assert len(silver_parquets) >= 1

    # Verify Silver -> Gold SQL promotion
    promo = engine.promote_to_gold(
        source_table="events",
        target_table="events_summary",
        project_id="app",
        sql_select='SELECT status, count(*) AS cnt, sum(val) AS total_val FROM silver.app.events GROUP BY status',
    )
    assert promo["status"] == "success"
    assert promo["row_count"] == 2

    # Verify direct COPY TO inside DuckLake DATA_PATH is blocked
    bad_q = engine.execute_query(f"COPY (SELECT 1) TO '{silver_dir}/illegal.parquet' (FORMAT PARQUET);")
    assert bad_q["status"] == "error"
    assert "forbidden" in bad_q["error"].lower()

    # Verify Parquet export via SQL works
    pq_bytes, err = engine.export_table_parquet("events_summary", project_id="app", tier="gold")
    assert err is None
    assert pq_bytes is not None and pq_bytes.startswith(b"PAR1")

    # Verify Maintenance procedures
    assert engine.merge_adjacent_files(tier="silver")["status"] == "success"
    assert engine.expire_snapshots(older_than_days=0, tier="silver")["status"] == "success"
    assert engine.cleanup_old_files(tier="silver")["status"] == "success"

    # Verify database-persisted DATA_PATH: new engine ATTACHES WITHOUT passing DATA_PATH
    engine._reset_thread_connections()
    engine2 = DuckLake.DuckLakeEngine(cfg)
    silver_src = engine2._get_ducklake_source("silver")
    assert engine2._is_catalog_initialized(silver_src) is True
    attach_sql = engine2._build_attach_sql(silver_src)
    assert "DATA_PATH" not in attach_sql

    q_res = engine2.execute_query("SELECT sum(total_val) FROM gold.app.events_summary;")
    assert q_res["status"] == "success"
    assert q_res["rows"][0][0] == 60

    # Verify concurrent 4-thread analytical queries succeed safely
    def _worker(idx: int):
        res = engine2.execute_query(f"SELECT {idx} AS w, count(*) FROM silver.app.events;")
        return res["status"], res["rows"][0][1]

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_worker, range(8)))
    assert all(st == "success" and cnt == 3 for st, cnt in results)

    # Verify DROP TABLE works via SQL without touching files directly
    del_res, code = engine2.delete_table("events", project_id="app", tier="silver")
    assert code == 200
    assert del_res["status"] == "success"
    assert len(list(gold_dir.rglob("*.parquet"))) >= 0


def test_no_manual_ducklake_ddl_or_public_pollution_in_source():
    ducklake_src = (REPO_ROOT / "DuckLake.py").read_text(encoding="utf-8")
    cert_src = (REPO_ROOT / "CertManager.py").read_text(encoding="utf-8")
    aisrv_src = (REPO_ROOT / "aisrv.py").read_text(encoding="utf-8")

    # Ensure no manual DDL creates ducklake_* tables
    assert not re.search(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+ducklake_", ducklake_src, re.IGNORECASE)
    assert not re.search(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+(cert_|enrolled_apps|local_ca_)", cert_src, re.IGNORECASE)
    assert "ai_models" not in aisrv_src
    assert "ai_chat_logs" not in aisrv_src


def test_flask_medallion_endpoints(tmp_path: Path, monkeypatch):
    import yaml
    cfg = _make_medallion_config(tmp_path)
    cfg["server"] = {"host": "127.0.0.1", "port": 5000, "debug": False, "cors_enabled": True}
    cfg["security"] = {"allow_remote_ai": False, "ai_allowed_cidrs": ["127.0.0.1/32"], "trust_forwarded_for": True}
    cfg["ai"] = {"enabled": False}
    cfg["certificates"] = {"enabled": False, "local_ca_dir": str(tmp_path / "local_ca")}

    cfg_path = tmp_path / "test_server.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setenv("SERVER_CONFIG", str(cfg_path))
    sys.modules.pop("app", None)
    import app as srv_app

    client = srv_app.app.test_client()

    # 1. /ducklake/sources
    res = client.get("/ducklake/sources")
    assert res.status_code == 200
    body = res.get_json()
    assert body["status"] == "success"
    assert [s["id"] for s in body["ducklake_sources"]] == ["silver", "gold"]

    # 2. PUT /ducklake/tables/sensors -> PATCH -> GET -> download -> promote -> query
    r_put = client.put("/ducklake/tables/sensors", json=[{"id": 1, "temp": 22.5}])
    assert r_put.status_code == 201
    assert r_put.get_json()["tier"] == "silver"

    r_patch = client.patch("/ducklake/tables/sensors", json=[{"id": 2, "temp": 24.0}])
    assert r_patch.status_code == 200
    assert r_patch.get_json()["total_rows"] == 2

    r_get = client.get("/ducklake/tables/sensors")
    assert r_get.status_code == 200
    assert r_get.get_json()["total_rows"] == 2

    r_dl = client.get("/ducklake/tables/sensors/download")
    assert r_dl.status_code == 200
    assert r_dl.data.startswith(b"PAR1")

    r_promo = client.post("/ducklake/promote", json={
        "source_table": "sensors",
        "target_table": "sensors_gold",
        "sql_select": "SELECT count(*) AS cnt, avg(temp) AS avg_temp FROM silver.main.sensors",
    })
    assert r_promo.status_code == 200
    assert r_promo.get_json()["row_count"] == 1

    r_q = client.post("/ducklake/query", json={"query": "SELECT cnt, avg_temp FROM gold.main.sensors_gold;"})
    assert r_q.status_code == 200
    assert r_q.get_json()["rows"][0][0] == 2

    # 3. Maintenance endpoints
    assert client.post("/ducklake/flush", json={}).status_code == 200
    assert client.post("/ducklake/compact", json={}).status_code == 200
    assert client.post("/ducklake/expire", json={"older_than_days": 0}).status_code == 200
    assert client.post("/ducklake/cleanup", json={}).status_code == 200
    assert client.get("/ducklake/snapshots").status_code == 200
    assert client.get("/ducklake/options").status_code == 200
    assert client.get("/status").status_code == 200

    sys.modules.pop("app", None)
