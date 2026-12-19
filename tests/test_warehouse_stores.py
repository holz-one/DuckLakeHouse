"""The Warehouse spread over several stores (drives)."""

import io
import shutil
import tarfile
from pathlib import Path

import DuckLake
import pytest
from test_security import load_app  # noqa: F401  (fixture)


@pytest.fixture
def server(load_app, tmp_path, monkeypatch):  # noqa: F811
    """Stores: default, usb (a drive that can be unplugged) and old (read-only)."""
    app = load_app()
    engine = app.ducklake_engine
    app.roots = {"default": Path(engine.warehouse_dir), "usb": tmp_path / "mnt/Warehouse", "old": tmp_path / "old"}
    app.roots["old"].mkdir()
    (app.roots["old"] / "app").mkdir(parents=True)
    (app.roots["old"] / "app/kept.txt").write_text("kept")
    app.mounted = True
    monkeypatch.setattr(DuckLake, "_on_system_drive", lambda path: not app.mounted)
    engine.config["storage"].update(
        warehouse_sources=[
            {"id": "default", "path": str(app.roots["default"])},
            {"id": "usb", "path": str(app.roots["usb"]), "require_mount": True},
            {"id": "old", "path": str(app.roots["old"]), "read_only": True},
        ],
        project_stores={"tvshows": "usb"},
    )
    engine._apply_pragmas()
    for store in engine.warehouse_sources:
        DuckLake.create_store_dir(store)
    app.http = app.app.test_client()
    return app


def where(server, rel):
    return [name for name, root in server.roots.items() if (root / rel).is_file()]


def test_choosing_a_store(server):
    for url, rel in (("/warehouse/files/a/b.txt", "a/b.txt"), ("/projects/app/files/x/y.txt", "app/x/y.txt")):
        r = server.http.put(f"{url}?store=usb", data=b"on usb")
        assert r.status_code in (200, 201) and r.get_json()["store"] == "usb", r.get_json()
        assert where(server, rel) == ["usb"]
        assert server.http.get(url).data == b"on usb"  # found without naming the store
        assert server.http.get(f"{url}?store=default").status_code == 404
        assert server.http.put(url, data=b"new").get_json()["store"] == "usb"  # replaced where it is
        assert where(server, rel) == ["usb"] and server.http.get(url).data == b"new"


def test_default_store_and_project_store(server):
    assert server.http.put("/projects/app/files/a.txt", data=b"x").get_json()["store"] == "default"
    assert server.http.put("/projects/tvshows/files/a.txt", data=b"x").get_json()["store"] == "usb"
    assert server.http.put("/projects/tvshows/files/b.txt?store=default", data=b"x").get_json()["store"] == "default"


def test_uploads_by_path_go_to_the_projects_store(server):
    for path in ("tvshows/s1/a.txt", "default/tvshows/s1/b.txt"):
        r = server.http.post("/warehouse/uploads", json={"path": path, "size": 1}).get_json()
        assert r["store"] == "usb", r
    assert server.http.put("/warehouse/files/tvshows/c.txt", data=b"x").get_json()["store"] == "usb"
    assert server.http.put("/warehouse/files/other/c.txt", data=b"x").get_json()["store"] == "default"
    assert server.http.put("/warehouse/files/tvshows/d.txt?store=default", data=b"x").get_json()["store"] == "default"


def test_a_projects_folder_is_shown_in_the_store_that_has_it(server):
    engine, roots = server.ducklake_engine, server.roots
    engine.config["storage"]["project_folders"] = {"library": ["Books"]}

    def shown():
        return engine._shown_project_dir("library")

    assert shown() == str(roots["default"] / "Books")  # nowhere yet: where new files go
    (roots["usb"] / "Books").mkdir(parents=True)
    assert shown() == str(roots["usb"] / "Books")
    (roots["default"] / "Books").mkdir()
    assert shown() == f"{roots['default'] / 'Books'}, {roots['usb'] / 'Books'}"
    assert engine.create_project("library")["warehouse_dir"] == shown()
    assert not (roots["default"] / "library").exists()

    (roots["usb"] / "films").mkdir()
    assert engine.create_project("films")["warehouse_dir"] == str(roots["usb"] / "films")
    assert not (roots["default"] / "films").exists()  # no empty second folder
    assert engine.create_project("other")["warehouse_dir"] == str(roots["default"] / "other")


def test_every_upload_route_takes_a_store(server):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("t/a.txt")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    file = lambda: (io.BytesIO(b"x"), "f.txt")  # noqa: E731
    for r in (
        server.http.post("/projects/app/files?store=usb", data=buf.getvalue()),
        server.http.post("/warehouse/upload", data={"file": file(), "project_id": "app", "store": "usb"}),
        server.http.post("/projects/app/upload", data={"file": file(), "target": "warehouse", "store": "usb"}),
        server.http.post("/warehouse/write", json={"filename": "n/w.txt", "content": "x", "store": "usb"}),
    ):
        assert r.get_json()["status"] == "success", r.get_json()
    assert not [p for p in server.roots["default"].rglob("*") if p.is_file()]
    assert len([p for p in server.roots["usb"].rglob("*") if p.is_file()]) == 3  # two wrote the same path


def test_same_name_in_two_stores(server):
    for store in ("default", "usb"):
        server.http.put(f"/warehouse/files/a/same.txt?store={store}", data=store.encode())
    assert server.http.get("/warehouse/files/a/same.txt?store=usb").data == b"usb"
    preview = server.http.get("/warehouse/files/a/same.txt?store=usb&preview=true").get_json()
    assert (preview["store"], preview["content_preview"]) == ("usb", ["usb"])
    assert server.http.delete("/warehouse/files/a/same.txt?store=usb").status_code == 200
    assert where(server, "a/same.txt") == ["default"]


def test_read_only_store(server):
    url = "/projects/app/files/kept.txt"
    assert server.http.get(url).data == b"kept"
    assert server.http.delete(url).status_code == 403
    assert server.http.put(url, data=b"x").status_code == 403  # rather than a second copy elsewhere
    assert server.http.put("/warehouse/files/new.txt?store=old", data=b"x").status_code == 403
    assert where(server, "app/kept.txt") == ["old"]
    assert (server.roots["old"] / "app/kept.txt").read_text() == "kept"


def test_unplugged_drive(server):
    server.http.put("/projects/tvshows/files/a.txt", data=b"x")
    path = str(server.roots["usb"] / "tvshows/a.txt")
    shutil.rmtree(server.roots["usb"])
    server.roots["usb"].mkdir()  # the empty folder the drive was mounted on
    server.mounted = False

    for r in (
        server.http.put("/projects/tvshows/files/b.txt", data=b"x"),
        server.http.post("/projects/tvshows/files", data=b""),
        server.http.put("/warehouse/files/b.txt?store=usb", data=b"x"),
    ):
        assert r.status_code == 503 and "offline" in r.get_json()["error"]
    assert not list(server.roots["usb"].iterdir())

    r = server.http.get("/projects/tvshows/files/a.txt")
    assert r.status_code == 404 and "offline: usb" in r.get_json()["error"]
    assert server.http.put("/projects/app/files/c.txt", data=b"x").status_code == 200  # others still work

    engine = server.ducklake_engine
    stats = engine.scan_and_sync()
    assert any("usb" in e for e in stats["errors"])
    rows = [(path, "usb"), ("/gone/b.txt", "default"), (str(server.roots["old"] / "app/kept.txt"), "removed_store")]
    assert engine._gone_files(rows, set(), ["usb"]) == [rows[1][0], rows[2][0]]


def test_folder_of_an_unplugged_drive_is_not_created(server, tmp_path):
    server.mounted = False
    DuckLake.create_store_dir({"id": "x", "path": str(tmp_path / "mnt2/Warehouse"), "require_mount": True})
    assert not (tmp_path / "mnt2").exists()


def test_on_system_drive(tmp_path):
    assert DuckLake._on_system_drive("/") and DuckLake._on_system_drive("/no/such/folder")
    assert not DuckLake._on_system_drive("/proc/self")


def test_sources_and_sql(server):
    server.http.put("/projects/app/files/nums.csv?store=usb", data=b"a\n1\n2\n")
    sources = {s["id"]: s for s in server.http.get("/warehouse/sources").get_json()["warehouse_sources"]}
    assert [sources[s]["online"] for s in ("default", "usb", "old")] == [True, True, True]
    assert sources["default"]["default"] and sources["usb"]["disk_free_bytes"] > 0
    engine = server.ducklake_engine
    for view in ("raw_nums", "raw_usb_default_nums"):
        assert engine.execute_query(f"SELECT sum(a) FROM {view}")["rows"] == [[3]]
    r = server.http.post("/ducklake/convert", json={"source_file": "app/nums.csv", "store": "usb"}).get_json()
    assert (r["status"], r["project_id"], r["row_count"]) == ("success", "app", 2), r


def test_purging_a_project_clears_its_folder_in_every_store(server):
    for store in ("default", "usb"):
        server.http.put(f"/projects/gone/files/a.txt?store={store}", data=b"x")
    (server.roots["usb"] / "default/gone").mkdir(parents=True)
    (server.roots["usb"] / "default/gone/old.txt").write_text("x")
    server.http.put("/projects/app/files/a.txt?store=usb", data=b"x")
    engine = server.ducklake_engine
    engine.config["postgres"] = {}
    engine.get_pg_connection = FakePostgres
    assert engine.delete_project("gone", purge_files=True)[1] == 200
    assert where(server, "gone/a.txt") == where(server, "default/gone/old.txt") == [] and where(server, "app/a.txt") == ["usb"]

    server.http.put("/projects/app/files/b.txt", data=b"x")
    FakePostgres.rows = [("old",)]  # the catalog says the project also has files in the read-only store
    try:
        body, status = engine.delete_project("app", purge_files=True)
    finally:
        FakePostgres.rows = []
    assert status == 409 and "old" in body["error"] and where(server, "app/b.txt") == ["default"]


class FakePostgres:
    rows = []

    def __enter__(self):
        return self

    def cursor(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.result = self.rows if "DISTINCT source_id" in sql else []

    def executemany(self, *a):
        pass

    def commit(self):
        pass

    def fetchall(self):
        return self.result

    def fetchone(self):
        return None


def test_unknown_store_and_bad_names(server):
    for r in (server.http.get("/warehouse/files/a.txt?store=nope"), server.http.put("/warehouse/files/a.txt?store=nope", data=b"x")):
        assert r.status_code == 400 and "default, usb, old" in r.get_json()["error"]
    assert server.http.put("/warehouse/files/..%2f..%2fx.txt?store=usb", data=b"x").status_code in (400, 404)
    assert not (server.roots["usb"].parent.parent / "x.txt").exists()


@pytest.mark.parametrize("sources, extra, message", [
    ([("a", "wh"), ("a", "wh2")], {}, "Duplicate"),
    ([("a", "wh"), ("b", "wh/sub")], {}, "overlap"),
    ([("silver", "wh")], {}, "Duplicate"),
    ([("a", "/")], {}, "contains this application"),
    ([("a", "wh")], {"project_stores": {"p": "zzz"}}, "zzz"),
])
def test_bad_configuration_is_refused(tmp_path, sources, extra, message):
    config = {"storage": {"warehouse_sources": [{"id": i, "path": str(tmp_path / p)} for i, p in sources],
                          "ducklake_silver_dir": str(tmp_path / "s"), "ducklake_gold_dir": str(tmp_path / "g"), **extra}}
    with pytest.raises(ValueError, match=message):
        DuckLake.validate_storage_sources(*DuckLake.normalize_storage_config(config))


def test_file_names_cannot_run_scripts_on_the_page():
    page = (Path(DuckLake.__file__).parent / "templates/index.html").read_text()
    for call in ("previewWarehouseFile('", "convertToParquet('", "deleteWarehouseFile('", "filterRawFilesByCategory('"):
        assert call not in page
