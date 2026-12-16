"""Security tests: client IP detection, admin network gating, CORS, SECRET_KEY and the DuckDB sandbox."""

import sys
from pathlib import Path

import pytest
import yaml

from test_ducklake_conformity import _MemFileStorage, _make_medallion_config

import DuckLake

ADMIN_IP = "10.0.2.50"
OUTSIDE_IP = "192.168.18.20"


@pytest.fixture
def load_app(tmp_path, monkeypatch):
    def _load(**sections):
        cfg = _make_medallion_config(tmp_path)
        cfg["server"] = {"host": "127.0.0.1", "port": 5000, "debug": False}
        cfg["security"] = {"allow_remote_ai": False}
        cfg["ai"] = {"enabled": False}
        cfg["certificates"] = {"enabled": False, "local_ca_dir": str(tmp_path / "local_ca")}
        for name, values in sections.items():
            cfg.setdefault(name, {}).update(values)
        path = tmp_path / "test_server.yaml"
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        monkeypatch.setenv("SERVER_CONFIG", str(path))
        sys.modules.pop("app", None)
        import app
        return app

    yield _load
    sys.modules.pop("app", None)


@pytest.mark.parametrize("peer,headers,expected", [
    # Untrusted peers cannot choose their own address
    (OUTSIDE_IP, {"X-Forwarded-For": ADMIN_IP}, OUTSIDE_IP),
    (OUTSIDE_IP, {"X-Real-IP": ADMIN_IP}, OUTSIDE_IP),
    # Through the local proxy, the nearest untrusted hop wins over spoofed entries
    ("127.0.0.1", {"X-Forwarded-For": ADMIN_IP}, ADMIN_IP),
    ("127.0.0.1", {"X-Forwarded-For": f"{ADMIN_IP}, {OUTSIDE_IP}"}, OUTSIDE_IP),
    ("127.0.0.1", {}, "127.0.0.1"),
])
def test_client_ip(load_app, peer, headers, expected):
    app = load_app()
    with app.app.test_request_context("/", headers=headers, environ_base={"REMOTE_ADDR": peer}):
        assert app.get_client_ip() == expected


def test_admin_endpoints_exist(load_app):
    app = load_app()
    assert app.ADMIN_ENDPOINTS <= set(app.app.view_functions)


@pytest.mark.parametrize("method,path", [
    ("patch", "/config"),
    ("post", "/services/ai"),
    ("post", "/services/remote-ai"),
    ("post", "/ducklake/options"),
    ("post", "/certs/generate"),
    ("post", "/certs/apps"),
    ("post", "/local-ca/init"),
    ("post", "/local-ca/certs"),
    ("post", "/local-ca/certs/1/revoke"),
    ("delete", "/local-ca/certs/1"),
    ("post", "/local-ca/certs/1/install-token"),
])
def test_admin_changes_blocked_outside_admin_network(load_app, method, path):
    client = load_app().app.test_client()
    res = getattr(client, method)(
        path, json={}, headers={"X-Forwarded-For": ADMIN_IP}, environ_base={"REMOTE_ADDR": OUTSIDE_IP}
    )
    assert res.status_code == 403
    assert res.get_json()["type"] == "admin_network_denied"


def test_admin_network_allowed_and_reads_stay_open(load_app):
    client = load_app().app.test_client()
    # An empty PATCH reaches the handler, which rejects the body rather than the network
    assert client.patch("/config", json={}, environ_base={"REMOTE_ADDR": ADMIN_IP}).status_code == 400
    assert client.get("/config", environ_base={"REMOTE_ADDR": OUTSIDE_IP}).status_code == 200


def test_cors(load_app):
    origin = {"Origin": "https://lab.example.com"}
    client = load_app().app.test_client()
    assert "Access-Control-Allow-Origin" not in client.get("/config", headers=origin).headers

    client = load_app(server={"cors_origins": ["https://lab.example.com"]}).app.test_client()
    res = client.get("/config", headers=origin)
    assert res.headers["Access-Control-Allow-Origin"] == "https://lab.example.com"
    assert "Origin" in res.headers["Vary"]
    assert "Access-Control-Allow-Origin" not in client.get("/config", headers={"Origin": "https://evil.test"}).headers


def test_no_hard_coded_secret_key(load_app, monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "")
    first = load_app().app.secret_key
    assert len(first) == 64
    assert load_app().app.secret_key != first


@pytest.fixture
def engine(tmp_path):
    drive = tmp_path / "usb_drive" / "shows"
    drive.mkdir(parents=True)
    (drive / "shows.csv").write_text("id\n1\n2\n")
    (tmp_path / "secret.csv").write_text("id\n9\n")
    cfg = _make_medallion_config(tmp_path)
    (Path(cfg["storage"]["warehouse_dir"]) / "usb3").symlink_to(tmp_path / "usb_drive")
    return DuckLake.DuckLakeEngine(cfg)


def test_sandbox_blocks_files_outside_storage(engine, tmp_path):
    outside = tmp_path / "out.csv"
    for sql in (
        "SELECT * FROM read_text('/etc/passwd')",
        f"SELECT * FROM read_csv('{tmp_path}/secret.csv')",
        f"SELECT * FROM read_csv('{tmp_path}/Warehouse/../secret.csv')",
        f"COPY (SELECT 1) TO '{outside}'",
        f"ATTACH '{tmp_path}/other.duckdb'",
        "SET enable_external_access = true",
        "SET allowed_directories = ['/']",
    ):
        assert engine.execute_query(sql)["status"] == "error", sql
    assert not outside.exists()


@pytest.mark.parametrize("sql", [
    "SELECT * FROM postgres_query('__ducklake_metadata_silver', 'SELECT 1')",
    "CALL POSTGRES_EXECUTE('x', 'SELECT 1')",
    "SELECT * FROM __ducklake_metadata_silver.ducklake_table",
    "SELECT * FROM query('SELECT * FROM postg' || 'res_query(1, 2)')",
    'SELECT * FROM "query" /* x */ (\'SELECT 1\')',
    "SELECT * FROM json_execute_serialized_sql('{}')",
])
def test_passthrough_sql_blocked(engine, sql):
    assert "not allowed" in engine.execute_query(sql)["error"]
    promoted = engine.promote_to_gold("t", "t", sql_select=sql)
    assert "not allowed" in promoted["error"]


def test_passthrough_guard_allows_ordinary_sql(engine):
    for sql in ("SELECT current_query() IS NOT NULL", "SELECT 1 AS query", "SELECT query FROM (SELECT 1 AS query)"):
        assert engine.execute_query(sql)["status"] == "success", sql


def test_sandbox_allows_symlinked_mounts_and_new_ones_after_sync(engine, tmp_path):
    shows = tmp_path / "Warehouse" / "usb3" / "shows" / "shows.csv"
    assert engine.execute_query(f"SELECT count(*) FROM read_csv('{shows}')")["rows"] == [[2]]

    late = tmp_path / "late_drive"
    late.mkdir()
    (late / "late.csv").write_text("id\n1\n")
    (tmp_path / "Warehouse" / "late").symlink_to(late)
    sql = f"SELECT count(*) FROM read_csv('{tmp_path}/Warehouse/late/late.csv')"
    assert engine.execute_query(sql)["status"] == "error"
    engine.scan_and_sync()
    assert engine.execute_query(sql)["rows"] == [[1]]


def test_sandbox_allows_symlinked_file_only(engine, tmp_path):
    target = tmp_path / "single"
    target.mkdir()
    (target / "a.csv").write_text("id\n1\n")
    (target / "b.csv").write_text("id\n1\n")
    (tmp_path / "Warehouse" / "a.csv").symlink_to(target / "a.csv")
    engine.scan_and_sync()
    assert engine.execute_query(f"SELECT count(*) FROM read_csv('{tmp_path}/Warehouse/a.csv')")["rows"] == [[1]]
    assert engine.execute_query(f"SELECT * FROM read_csv('{target}/b.csv')")["status"] == "error"


def test_upload_and_export_use_staging(engine):
    res = engine.ingest_file_to_ducklake(_MemFileStorage(b"id\n1\n2\n"), "up.csv", "up", "overwrite")
    assert res["status"] == "success", res
    payload, err = engine.export_table_parquet("up")
    assert err is None and payload.startswith(b"PAR1")
    assert list(engine.staging_dir.iterdir()) == []


def test_sandbox_can_be_disabled(tmp_path):
    cfg = _make_medallion_config(tmp_path)
    cfg["ducklake"]["sandbox"] = False
    (tmp_path / "x.csv").write_text("id\n1\n")
    engine = DuckLake.DuckLakeEngine(cfg)
    assert engine.execute_query(f"SELECT count(*) FROM read_csv('{tmp_path}/x.csv')")["rows"] == [[1]]


def test_database_user_defaults_to_the_service_account(monkeypatch):
    monkeypatch.setattr("getpass.getuser", lambda: "lakeuser")
    conninfo = DuckLake.build_pg_conninfo({"postgres": {"dbname": "", "user": ""}})
    assert "dbname=lakeuser user=lakeuser " in conninfo
    assert "dbname=lake user=me " in DuckLake.build_pg_conninfo({"postgres": {"dbname": "lake", "user": "me"}})
