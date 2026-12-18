"""The Warehouse file server, signed links, and keeping Warehouse and lake requests apart."""

import importlib
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml
from test_security import ADMIN_IP, OUTSIDE_IP, load_app  # noqa: F401  (fixture)

import file_links

MOVIE = bytes(range(256)) * 40_000  # 10 MB, which the lake server doesn't send itself


@pytest.fixture
def lake(load_app, monkeypatch):  # noqa: F811
    app = load_app()
    app.root = Path(app.ducklake_engine.warehouse_dir)
    (app.root / "app" / "av").mkdir(parents=True)
    (app.root / "app" / "av" / "ق film #1.mp4").write_bytes(MOVIE)
    (app.root / "app" / "page.html").write_text("<script>alert(1)</script>")
    monkeypatch.setattr(app, "file_server_online", lambda: True)
    sys.modules.pop("warehouse_server", None)
    app.files = importlib.import_module("warehouse_server").app.test_client()
    yield app
    sys.modules.pop("warehouse_server", None)


FILM = "/warehouse/files/app/av/%D9%82%20film%20%231.mp4"


def link(app, path="app/av/ق film #1.mp4", headers=None, **body):
    r = app.app.test_client().post("/warehouse/links", json={"path": path, **body}, headers=headers,
                                   environ_base={"REMOTE_ADDR": ADMIN_IP}, base_url="http://10.0.2.1:5000")
    assert r.status_code == 200, r.get_json()
    url = urlsplit(r.get_json()["url"])
    assert url.netloc == "10.0.2.1:5001"
    return f"{url.path}?{url.query}"


def require_keys(app):
    path = Path(os.environ["SERVER_CONFIG"])
    cfg = yaml.safe_load(path.read_text())
    cfg["auth"] = {"require_api_key": True}
    path.write_text(yaml.safe_dump(cfg))
    app.CONFIG["auth"]["require_api_key"] = True


def test_plays_whole_files_and_parts(lake):
    r = lake.files.get(FILM)
    assert (r.status_code, r.mimetype, r.data == MOVIE) == (200, "video/mp4", True)
    assert r.headers["Content-Disposition"].startswith("inline") and r.headers["Accept-Ranges"] == "bytes"
    part = lake.files.get(FILM, headers={"Range": "bytes=1000-1999"})
    assert (part.status_code, part.data) == (206, MOVIE[1000:2000])
    assert part.headers["Content-Range"] == f"bytes 1000-1999/{len(MOVIE)}"
    assert lake.files.get(FILM, headers={"Range": "bytes=-5"}).data == MOVIE[-5:]
    assert lake.files.get(FILM, headers={"Range": f"bytes={len(MOVIE)}-"}).status_code == 416
    assert lake.files.get(FILM, headers={"If-None-Match": r.headers["ETag"]}).status_code == 304
    head = lake.files.head(FILM)
    assert (head.status_code, head.content_length, head.data) == (200, len(MOVIE), b"")


def test_files_with_scripts_are_not_opened_in_the_browser(lake):
    r = lake.files.get("/warehouse/files/app/page.html")
    assert r.headers["Content-Disposition"].startswith("attachment")
    assert r.headers["X-Content-Type-Options"] == "nosniff"


def test_only_reads_files_of_the_warehouse(lake):
    (lake.root / "app" / ".upload-1.part").write_text("x")
    for path in ("../test_server.yaml", "%2e%2e/test_server.yaml", "app/.upload-1.part", "app", "missing.mp4"):
        assert lake.files.get(f"/warehouse/files/{path}").status_code == 404, path
    assert lake.files.get(FILM + "?store=elsewhere").status_code == 404
    for method in ("PUT", "POST", "DELETE"):
        assert lake.files.open(FILM, method=method).status_code == 405


def test_signed_links(lake):
    require_keys(lake)
    key = {"Authorization": f"Bearer {lake.auth_store().create_api_key('tv')}"}
    assert lake.files.get(FILM).status_code == 401
    assert lake.files.get(FILM, headers=key, environ_base={"REMOTE_ADDR": ADMIN_IP}).status_code == 200
    assert lake.files.get(FILM, headers=key, environ_base={"REMOTE_ADDR": OUTSIDE_IP}).status_code == 403  # not over https

    url = link(lake, headers=key)
    assert lake.files.get(url, environ_base={"REMOTE_ADDR": OUTSIDE_IP}).data == MOVIE
    assert lake.files.get(link(lake, headers=key, download=True)).headers["Content-Disposition"].startswith("attachment")
    for changed in (url.replace(FILM, "/warehouse/files/app/page.html"), url.replace("expires=1", "expires=2"),
                    url[:-1] + ("0" if url[-1] != "0" else "1"), url.replace("store=default", "store=other"),
                    FILM + "?signature=", FILM + "?store=default&expires=99999999999&signature=%C3%A9"):
        assert lake.files.get(changed).status_code == 403, changed
    expired = file_links.make_link(lake.CONFIG, "default", "app/av/ق film #1.mp4", hours=-0.01)
    assert lake.files.get(expired).status_code == 403
    secret = Path(lake.CONFIG["storage"]["db_cache_dir"]) / "file_links.key"
    assert secret.stat().st_mode & 0o777 == 0o600


def test_changed_settings_apply_at_once(lake):
    assert lake.files.get(FILM).status_code == 200
    require_keys(lake)
    assert lake.files.get(FILM).status_code == 401
    config = Path(os.environ["SERVER_CONFIG"])
    for broken in ("", "auth: ["):
        config.write_text(broken)
        assert lake.files.get(FILM).status_code == 401  # keeps the last good rules
    config.unlink()
    assert lake.files.get(FILM).status_code == 401


def test_settings_are_saved_in_one_step(lake):
    path = Path(os.environ["SERVER_CONFIG"])
    path.chmod(0o640)
    lake.save_server_config({"server": {"warehouse_port": 5009}})
    assert yaml.safe_load(path.read_text())["server"]["warehouse_port"] == 5009
    assert path.stat().st_mode & 0o777 == 0o640
    assert not [p for p in path.parent.iterdir() if p.name.startswith(f".{path.name}-")]


def test_lake_server_passes_large_files_on(lake, monkeypatch):
    client = lake.app.test_client()
    r = client.get(FILM, base_url="http://10.0.2.1:5000")
    assert r.status_code == 307
    target = urlsplit(r.headers["Location"])
    assert target.netloc == "10.0.2.1:5001"
    assert lake.files.get(f"{target.path}?{target.query}").data == MOVIE
    assert client.get("/warehouse/files/app/page.html").status_code == 200

    # Over https only with an https address of its own, and never when it isn't running
    https = {"headers": {"X-Forwarded-Proto": "https"}, "environ_base": {"REMOTE_ADDR": "127.0.0.1"}}
    assert client.get(FILM, **https).status_code == 200
    assert client.post("/warehouse/links", json={"path": "app/page.html"}, **https).status_code == 503
    lake.CONFIG["server"]["warehouse_url"] = "https://warehouse.lab.example.com/"
    assert client.get(FILM, **https).headers["Location"].startswith("https://warehouse.lab.example.com/warehouse/files/")
    monkeypatch.setattr(lake, "file_server_online", lambda: False)
    assert client.get(FILM).data == MOVIE


def test_link_requests_are_checked(lake):
    client = lake.app.test_client()
    for body, code in (({}, 400), ({"path": 5}, 400), ({"path": "app/page.html", "hours": 0}, 400), ({"path": "app/page.html", "hours": 169}, 400),
                       ({"path": "app/page.html", "hours": float("nan")}, 400), ({"path": "../test_server.yaml"}, 404), ({"path": "app/page.html", "store": "x"}, 400)):
        assert client.post("/warehouse/links", json=body).status_code == code, body


def test_warehouse_only_keys(lake):
    key = {"X-API-Key": lake.auth_store().create_api_key("tv", read_only=True, warehouse_only=True)}
    client = lake.app.test_client()
    assert client.get("/warehouse/files/app/page.html", headers=key).status_code == 200
    assert lake.files.get(link(lake, headers=key)).status_code == 200  # a read-only key may make links
    assert client.put("/warehouse/files/new.txt", headers=key, data=b"x").get_json()["type"] == "read_only_key"
    assert client.get("/", headers=key).status_code == 200
    for method, path in (("POST", "/ducklake/query"), ("GET", "/ducklake/tables"), ("GET", "/ducklake/catalog"), ("GET", "/projects"),
                         ("PUT", "/projects/app/tables/t"), ("GET", "/ducklake/queries")):
        assert client.open(path, method=method, headers=key).get_json()["type"] == "warehouse_only_key", path
    assert lake.WAREHOUSE_ENDPOINTS | lake.READING_POST_ENDPOINTS <= set(lake.app.view_functions)


def test_file_server_is_noticed(load_app):  # noqa: F811
    import socket
    app = load_app()
    with socket.create_server(("127.0.0.1", 0)) as s:
        app.CONFIG["server"]["warehouse_port"] = s.getsockname()[1]
        assert app.file_server_online()
    app._file_server_seen["at"] = time.monotonic() - 11
    assert not app.file_server_online()


def test_browsers_get_a_page(lake, monkeypatch):
    assert lake.files.get("/").get_json()["status"] == "online"  # scripts and health checks
    html = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    r = lake.files.get("/", headers=html)
    assert r.mimetype == "text/html" and "server.console_url" in r.text and "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    import warehouse_server
    config, stores = warehouse_server.settings()
    monkeypatch.setitem(config["server"], "console_url", "https://ducklake.lab.example.com/")
    assert 'href="https://ducklake.lab.example.com/#warehouse"' in lake.files.get("/", headers=html).text
    monkeypatch.setitem(config["server"], "console_url", "javascript:alert(1)")
    assert "javascript:" not in lake.files.get("/", headers=html).text
