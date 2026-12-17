"""A server with only a Warehouse, and browsing it from the one that has the lake."""

import sys
import threading

import pytest
import yaml
from test_ducklake_conformity import _make_medallion_config
from test_nodes import link
from werkzeug.serving import make_server


@pytest.fixture
def servers(tmp_path, monkeypatch):
    """(the server with the lake, the one with only a Warehouse, its address)"""
    def load(name, **ducklake):
        cfg = _make_medallion_config(tmp_path / name)
        cfg.update(security={"allow_remote_ai": False}, ai={"enabled": False}, ducklake=ducklake,
                   certificates={"enabled": False, "local_ca_dir": str(tmp_path / name / "ca")})
        path = tmp_path / f"{name}.yaml"
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        monkeypatch.setenv("SERVER_CONFIG", str(path))
        sys.modules.pop("app", None)
        import app
        return app

    node, here = load("node", enabled=False), load("here")
    monkeypatch.setattr(node, "file_server_online", lambda: True)
    http = make_server("127.0.0.1", 0, node.app, threaded=True)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield here, node, f"http://127.0.0.1:{http.server_port}"
    http.shutdown()
    http.server_close()
    sys.modules.pop("app", None)


def test_a_server_without_a_lake(servers):
    _, node, _ = servers
    c = node.app.test_client()
    storage = c.get("/status").get_json()["storage"]
    assert (storage["lake"], storage["ducklake_silver_dir"], storage["parquet_tables_count"]) == (False, None, 0)
    assert c.get("/").status_code == c.get("/manifest").status_code == c.get("/openapi.json").status_code == 200
    assert c.get("/ducklake/tables?files=false").get_json()["tables"] == []
    assert c.get("/warehouse/sources").get_json()["ducklake_sources"] == []

    assert c.put("/warehouse/files/app/notes/a%20b.txt", data="one\ntwo").status_code == 201
    assert c.get("/warehouse/files/app/notes/a%20b.txt").data == b"one\ntwo"
    stats = c.post("/ducklake/sync").get_json()["synced"]
    assert stats["warehouse_files"] == 1 and stats["parquet_tables"] == 0
    assert c.post("/projects", json={"project_id": "mail"}).get_json()["silver_dir"] is None

    for method, path, body in (
        ("post", "/ducklake/query", {"query": "SELECT 1"}), ("post", "/ducklake/insert", {}), ("post", "/ducklake/compact", {}),
        ("get", "/ducklake/tables/x", None), ("put", "/projects/mail/tables/x", [{"a": 1}]), ("post", "/projects/mail/upload", {}),
    ):
        r = getattr(c, method)(path, json=body)
        assert (r.status_code, r.get_json()["type"]) == (409, "no_lake"), path
    r = c.patch("/config", json={"ducklake": {"enabled": True}})
    assert r.status_code == 409 and "restart" in r.get_json()["error"]
    assert c.patch("/config", json={"ducklake": {"threads": 2}}).status_code == 200


def test_browsing_a_linked_warehouse(servers, monkeypatch):
    here, node, url = servers
    node.app.test_client().put("/warehouse/files/app/notes/%D9%82%20%231.txt", data="one\ntwo")
    path, key = link(here, node, url, read_only=True, warehouse_only=True)
    c = here.app.test_client()
    assert c.get(f"{path}/status").get_json()["node"]["lake"] is False

    info = c.get(f"{path}/warehouse").get_json()
    assert [(s["id"], s["online"]) for s in info["stores"]] == [("default", True)] and info["categories"] == []  # no PostgreSQL in tests
    r = c.get(f"{path}/warehouse/files?q=x")
    assert r.status_code == 502 and "opi5plus" in r.get_json()["error"]
    found = {"status": "success", "files": [{"relative_path": "app/notes/ق #1.txt"}], "total_count": 7}
    asked = {}
    monkeypatch.setattr(node.ducklake_engine, "search_warehouse_files", lambda **kw: asked.update(kw) or dict(found))
    r = c.get(f"{path}/warehouse/files?q=a%26b&store=default&format=txt&limit=20").get_json()
    assert (r["files"], r["total_count"]) == (found["files"], 7)
    assert (asked["query"], asked["store"], asked["format_filter"], asked["limit"]) == ("a&b", "default", "txt", 20)

    r = c.get(f"{path}/warehouse/preview", query_string={"path": "app/notes/ق #1.txt", "store": "default"})
    assert r.get_json()["content_preview"] == ["one", "two"]
    for bad in ("", "../nodes", "a/../../nodes", "/etc"):
        assert c.get(f"{path}/warehouse/preview", query_string={"path": bad}).status_code == 400

    body = {"path": "app/notes/ق #1.txt", "store": "default"}
    r = c.post(f"{path}/warehouse/links", json=body).get_json()
    assert r["url"].startswith("http://127.0.0.1:5001/") and key not in r["url"]
    r = c.post(f"{path}/warehouse/links", json=body, base_url="https://lake.example.com")
    assert r.status_code == 409 and "warehouse_url" in r.get_json()["error"]
    node.CONFIG["server"]["warehouse_url"] = "https://warehouse.example.com"
    r = c.post(f"{path}/warehouse/links", json=body, base_url="https://lake.example.com")
    assert r.get_json()["url"].startswith("https://warehouse.example.com/")


def test_linked_warehouses_are_for_admins(servers):
    here, node, url = servers
    path, _ = link(here, node, url)
    key = here.auth_store().create_api_key("app")
    for method, route in (("get", "warehouse"), ("get", "warehouse/files"), ("get", "warehouse/preview?path=a"), ("post", "warehouse/links")):
        r = getattr(here.app.test_client(), method)(f"{path}/{route}", headers={"Authorization": f"Bearer {key}"})
        assert (r.status_code, r.get_json()["type"]) == (403, "admin_only")
        r = getattr(here.app.test_client(), method)(f"{path}/{route}", environ_base={"REMOTE_ADDR": "203.0.113.5"})
        assert r.status_code == 403, route
