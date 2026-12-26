"""Linked servers: a second, real DuckLakeHouse server answers over HTTP."""

import sys
import threading
import time

import pytest
import yaml
from test_ducklake_conformity import _make_medallion_config
from werkzeug.serving import make_server

import nodes


@pytest.fixture
def servers(tmp_path, monkeypatch):
    """(this server, the node, the node's address)"""
    def load(name):
        cfg = _make_medallion_config(tmp_path / name)
        cfg.update(security={"allow_remote_ai": False}, ai={"enabled": False},
                   certificates={"enabled": False, "local_ca_dir": str(tmp_path / name / "ca")})
        path = tmp_path / f"{name}.yaml"
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        monkeypatch.setenv("SERVER_CONFIG", str(path))
        sys.modules.pop("app", None)
        import app
        return app

    node, here = load("node"), load("here")
    http = make_server("127.0.0.1", 0, node.app, threaded=True)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield here, node, f"http://127.0.0.1:{http.server_port}"
    http.shutdown()
    http.server_close()
    sys.modules.pop("app", None)


def link(here, node, url, **options):
    key = node.auth_store().create_api_key("console", **options)
    r = here.app.test_client().post("/nodes", json={"name": "opi5plus", "url": url + "/", "api_key": key})
    assert r.status_code == 201, r.get_json()
    return f"/nodes/{r.get_json()['id']}", key


def sql(app, query):
    result = app.ducklake_engine.execute_query(query)
    assert result["status"] == "success", result
    return result["rows"]


def make_table(app, rows=1000):
    app.ducklake_engine.create_project("mail")
    sql(app, f"CREATE OR REPLACE TABLE silver.mail.letters AS SELECT range AS id, 'نص ' || range AS body, "
             f"TIMESTAMP '2026-01-01' + to_days(range::INT) AS at, [range, 2] AS list FROM range({rows})")


def copy(here, path, direction, **extra):
    r = here.app.test_client().post(f"{path}/copy", json={"direction": direction, "project": "mail", "table": "letters", **extra})
    if r.status_code != 202:
        return r
    for _ in range(400):
        job = here.app.test_client().get("/nodes").get_json()["copy"]
        if not job["running"]:
            return job
        time.sleep(0.05)
    pytest.fail("the copy did not finish")


def test_link_browse_and_remove(servers):
    here, node, url = servers
    make_table(node)
    path, key = link(here, node, url)
    client = here.app.test_client()
    listing = client.get("/nodes")
    assert key not in listing.text
    assert [(n["name"], n["url"]) for n in listing.get_json()["nodes"]] == [("opi5plus", url)]
    assert here.node_store.path.stat().st_mode & 0o777 == 0o600
    status = client.get(f"{path}/status").get_json()["node"]
    assert status["tables"] == 1 and status["read_only"] is False
    table, = client.get(f"{path}/tables").get_json()["tables"]
    assert (table["project_id"], table["table_name"], table["row_count"]) == ("mail", "letters", 1000)
    assert client.delete(path).status_code == 200
    assert client.get(f"{path}/status").status_code == 404


@pytest.mark.parametrize("direction", ["from_node", "to_node"])
def test_copy(servers, direction):
    here, node, url = servers
    source, target = (node, here) if direction == "from_node" else (here, node)
    make_table(source)
    path, _ = link(here, node, url)
    job = copy(here, path, direction)
    assert (job.get("error"), job["rows"], job["notes"]) == (None, 1000, [])
    everything = "SELECT * FROM silver.mail.letters ORDER BY id"
    assert sql(target, everything) == sql(source, everything)
    assert not [p for p in here.ducklake_engine.staging_dir.iterdir() if p.is_file()]

    # An existing table is only replaced when asked to
    make_table(source, 5)
    refused = copy(here, path, direction)
    assert refused.status_code == 409 and refused.get_json()["exists"]
    assert sql(target, "SELECT count(*) FROM silver.mail.letters") == [[1000]]
    assert copy(here, path, direction, replace=True)["rows"] == 5
    assert sql(target, "SELECT count(*) FROM silver.mail.letters") == [[5]]


def test_copy_problems_are_reported(servers):
    here, node, url = servers
    make_table(here)
    path, _ = link(here, node, url)
    assert copy(here, path, "from_node").status_code == 404
    assert copy(here, path, "sideways").status_code == 400
    assert copy(here, path, "to_node", table="let-ters").status_code == 400
    assert here.table_copier.status == {"running": False}  # a refused copy doesn't block the next one
    node.CONFIG["storage"]["max_upload_size_mb"] = 0.0001
    assert "accepts" in copy(here, path, "to_node")["error"]


def test_read_only_key(servers):
    here, node, url = servers
    make_table(node)
    path, key = link(here, node, url, read_only=True)
    assert copy(here, path, "from_node")["rows"] == 1000
    assert copy(here, path, "to_node", replace=True).status_code == 403

    client, headers = node.app.test_client(), {"Authorization": f"Bearer {key}"}
    for method, route in (("POST", "/ducklake/query"), ("PUT", "/ducklake/tables/x"), ("DELETE", "/projects/mail"),
                          ("POST", "/ducklake/scan"), ("GET", "/ducklake/sync"), ("POST", "/ducklake/cleanup")):
        r = client.open(route, method=method, headers=headers, json={} if method != "GET" else None)
        assert (r.status_code, r.get_json()["type"]) == (403, "read_only_key"), route


def test_key_limited_to_a_network(servers):
    _, node, _ = servers
    store = node.auth_store()
    key = store.create_api_key("console", network="10.0.2.1/24")
    assert store.list_api_keys()[0]["network"] == "10.0.2.0/24"
    assert store.check_api_key(key, "10.0.2.9")
    assert store.check_api_key(key, "::ffff:10.0.2.9")
    assert not store.check_api_key(key, "192.168.18.20")
    with pytest.raises(ValueError):
        store.create_api_key("other", network="everywhere")


def test_keys_from_an_older_version_keep_working(servers):
    _, node, _ = servers
    store = node.auth_store()
    key = store.create_api_key("old")
    with store._db() as db:
        db.execute("ALTER TABLE api_keys DROP COLUMN network")
        db.execute("ALTER TABLE api_keys DROP COLUMN read_only")
        db.execute("ALTER TABLE api_keys DROP COLUMN warehouse_only")
        db.execute("ALTER TABLE api_keys DROP COLUMN projects")
    assert store.check_api_key(key, "10.0.2.9") == {
        "app_name": "old", "can_pull_certs": False, "read_only": False, "warehouse_only": False, "projects": None}


def test_only_working_servers_are_linked(servers):
    here, node, url = servers
    key = node.auth_store().create_api_key("console")
    for address, api_key, code in ((url, key[:-3] + "xyz", 502), (url, "secret", 400), ("http://127.0.0.1:1", key, 502),
                                   ("http://8.8.8.8", key, 400), ("ftp://10.0.2.2", key, 400), (url + "/x", key, 400),
                                   ("http://a:b@10.0.2.2", key, 400), (None, key, 400)):
        r = here.app.test_client().post("/nodes", json={"name": "n", "url": address, "api_key": api_key})
        assert r.status_code == code, (address, r.get_json())
        assert key not in r.text
    link_again = {"name": "n", "url": url, "api_key": key}
    assert here.app.test_client().post("/nodes", json=link_again).status_code == 201
    assert here.app.test_client().post("/nodes", json={**link_again, "name": "m"}).status_code == 409


def test_only_admins_use_nodes(servers):
    here, node, url = servers
    path, _ = link(here, node, url)
    client, outside = here.app.test_client(), {"REMOTE_ADDR": "203.0.113.9"}
    key = here.auth_store().create_api_key("app")
    for method, route in (("POST", "/nodes"), ("DELETE", path), ("GET", f"{path}/status"), ("GET", f"{path}/tables"), ("POST", f"{path}/copy")):
        assert client.open(route, method=method, environ_base=outside).status_code == 403, route
        assert client.open(route, method=method, headers={"X-API-Key": key}).status_code == 403, route
    here.auth_store().save_admin("admin@example.com", None)
    assert client.get(f"{path}/tables").status_code == 401


def test_the_key_is_not_sent_on_to_a_redirect(servers):
    here, node, url = servers
    seen = []

    def elsewhere():
        seen.append(node.request.path)
        return node.Response(status=302, headers={"Location": f"{url}/other"})

    node.app.before_request_funcs[None].insert(0, elsewhere)
    with pytest.raises(nodes.NodeError):
        nodes.Node(url, "dlh_" + "x" * 43).status()
    assert seen == ["/status"]
