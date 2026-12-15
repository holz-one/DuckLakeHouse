from pathlib import Path

import pytest

from ducklakehouse.warehouse import Warehouse, WarehouseError


def make(tmp_path, **extra):
    cfg = {
        "warehouse": {
            "stores": [
                {"name": "fast", "path": str(tmp_path / "a"), "default": True},
                {"name": "bulk", "path": str(tmp_path / "b")},
                {"name": "archive", "path": str(tmp_path / "c"), "read_only": True},
            ],
            "project_stores": {"maildata": "bulk"},
            **extra,
        }
    }
    (tmp_path / "c").mkdir()
    return Warehouse.from_config(cfg)


def test_legacy_single_store(tmp_path):
    wh = Warehouse.from_config({"storage": {"warehouse_dir": str(tmp_path / "wh")}})
    assert wh.names == ["default"]
    assert wh.default.path == (tmp_path / "wh").resolve()
    assert wh.default.path.is_dir()


def test_store_selection(tmp_path):
    wh = make(tmp_path)
    assert wh.default.name == "fast"
    assert wh.store_for_project("maildata").name == "bulk"
    assert wh.store_for_project("other").name == "fast"
    assert wh.writable_store(project_id="maildata").name == "bulk"
    with pytest.raises(WarehouseError, match="read-only"):
        wh.writable_store("archive")
    with pytest.raises(WarehouseError, match="Unknown"):
        wh.writable_store("nope")


def test_unknown_project_store_rejected(tmp_path):
    with pytest.raises(WarehouseError):
        Warehouse.from_config({"warehouse": {"stores": [{"name": "a", "path": str(tmp_path)}], "project_stores": {"p": "zzz"}}})


def test_unmounted_drive_is_unavailable_and_not_created(tmp_path):
    missing = tmp_path / "not-mounted" / "Warehouse"
    wh = Warehouse.from_config({"warehouse": {"stores": [
        {"name": "a", "path": str(tmp_path / "a")},
        {"name": "usb", "path": str(missing), "require_mount": True},
    ]}})
    assert not missing.exists()
    assert not wh.get("usb").available()
    assert [s.name for s in wh.available_stores()] == ["a"]
    with pytest.raises(WarehouseError, match="not available"):
        wh.writable_store("usb")


def test_locate_across_stores_without_globbing(tmp_path):
    wh = make(tmp_path)
    (tmp_path / "b" / "maildata").mkdir(parents=True)
    (tmp_path / "b" / "maildata" / "mail.sqlite").write_bytes(b"x")
    store, path = wh.locate("maildata/mail.sqlite")
    assert store.name == "bulk" and path.name == "mail.sqlite"
    store, _ = wh.locate("mail.sqlite")  # by exact file name
    assert store.name == "bulk"
    assert wh.locate("*.sqlite") is None
    assert wh.locate("../b/maildata/mail.sqlite", "fast") is None
    assert wh.locate("maildata/mail.sqlite", "fast") is None


def test_move_between_stores(tmp_path):
    wh = make(tmp_path)
    (tmp_path / "a" / "p").mkdir(parents=True)
    (tmp_path / "a" / "p" / "f.csv").write_text("a\n1\n")
    old, new = wh.move("p/f.csv", "bulk")
    assert not old.exists() and new == (tmp_path / "b" / "p" / "f.csv").resolve()
    with pytest.raises(WarehouseError):
        wh.move("p/f.csv", "archive")


def test_store_info_reports_disk_usage(tmp_path):
    info = make(tmp_path).get("fast").info()
    assert info["available"] and info["disk_total_bytes"] > 0
    assert Path(info["path"]).is_dir()


# ----------------------------------------------------------------- HTTP routes
def test_put_and_get_file_in_named_store(server_app):
    c = server_app.app.test_client()
    r = c.put("/warehouse/files/sensors/a.csv?store=bulk", data=b"x,y\n1,2\n", content_type="text/csv")
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["store"] == "bulk"
    bulk = server_app.ducklake_engine.warehouse.get("bulk").path
    assert (bulk / "sensors" / "a.csv").is_file()
    r = c.get("/warehouse/files/sensors/a.csv?store=bulk")
    assert r.status_code == 200 and r.data == b"x,y\n1,2\n"
    assert c.get("/warehouse/files/sensors/a.csv?store=fast").status_code == 404


def test_put_to_read_only_store_refused(server_app):
    c = server_app.app.test_client()
    r = c.put("/warehouse/files/x.csv?store=archive", data=b"a\n", content_type="text/csv")
    assert r.status_code == 400 and "read-only" in r.get_json()["error"]
    assert c.delete("/warehouse/files/old.csv?store=archive").status_code == 403


def test_project_files_go_to_project_store(server_app):
    c = server_app.app.test_client()
    r = c.put("/projects/maildata/files/export.json", data=b'{"a": 1}', content_type="application/json")
    assert r.get_json()["store"] == "bulk"


def test_stores_endpoint(server_app):
    r = server_app.app.test_client().get("/warehouse/stores")
    names = [s["name"] for s in r.get_json()["stores"]]
    assert names == ["fast", "bulk", "archive"]


def test_sql_can_read_every_store(server_app):
    old = server_app.ducklake_engine.warehouse.get("archive").path / "old.csv"
    res = server_app.ducklake_engine.execute_query(f"SELECT * FROM read_csv_auto('{old}')")
    assert res["status"] == "success" and res["rows"] == [[1]]
