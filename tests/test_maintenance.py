"""Warehouse scans, and cleaning up the lake."""

import os
import threading
import time
from pathlib import Path

import pytest
from test_security import load_app  # noqa: F401  (fixture)


@pytest.fixture
def server(load_app, monkeypatch):  # noqa: F811
    """A server whose PostgreSQL table of files is the dict `rows`."""
    app = load_app()
    engine = app.ducklake_engine
    app.rows, app.saved, app.http = {}, [], app.app.test_client()
    app.root = Path(engine.warehouse_dir)

    def save(entries):
        app.saved = [e[0] for e in entries]
        written = [e for e in entries if app.rows.get(e[0]) != e]
        app.rows.update((e[0], e) for e in written)
        return len(written)

    def update(projects, gone):
        for path in gone:
            del app.rows[path]
        return len(gone)

    monkeypatch.setattr(engine, "_save_raw_file_entries", save)
    monkeypatch.setattr(engine, "_known_files", lambda: {p: (e[1], e[8], e[2], e[3], e[6]) for p, e in app.rows.items()})
    monkeypatch.setattr(engine, "_update_projects_and_gone_files", update)
    return app


def put(server, rel, text="x"):
    path = server.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return str(path)


def counts(stats):
    return stats["new_files"], stats["updated_files"], stats["removed_files"]


def finished(engine):
    for _ in range(200):
        if not engine.scan_status["running"]:
            return engine.scan_status
        time.sleep(0.05)
    pytest.fail("the scan did not finish")


def test_scan_only_handles_what_changed(server):
    engine = server.ducklake_engine
    a, b, _ = put(server, "a.txt"), put(server, "app/b.txt"), put(server, "default/app/sub/c.txt")
    for hidden in (".secret/d.txt", "e.tmp", "f.part", ".g"):
        put(server, hidden)
    assert counts(engine.scan_and_sync()) == (3, 0, 0)
    assert server.rows[b][1:7] == ("default", "default", "app", "b.txt", "app/b.txt", "default/app")

    assert counts(engine.scan_and_sync()) == (0, 0, 0) and server.saved == []
    put(server, "a.txt", "longer")
    os.remove(b)
    d = put(server, "d.txt")
    assert counts(engine.scan_and_sync()) == (1, 1, 1)
    assert sorted(server.saved) == sorted([a, d]) and server.rows[a][8] == 6


def test_scan_notices_a_folder_that_got_another_owner(server):
    path = put(server, "Mail/me/x.txt")
    server.ducklake_engine.scan_and_sync()
    assert server.rows[path][3] == "me"
    server.ducklake_engine.config["storage"]["project_folders"] = {"maildata": ["Mail"]}
    assert counts(server.ducklake_engine.scan_and_sync()) == (0, 1, 0)
    assert server.rows[path][3] == "maildata"


def test_full_scan_repairs_the_rest_of_a_row(server):
    engine, path = server.ducklake_engine, put(server, "a.txt")
    engine.scan_and_sync()
    server.rows[path] = (*server.rows[path][:7], "wrong", *server.rows[path][8:])
    assert counts(engine.scan_and_sync()) == (0, 0, 0)
    assert counts(engine.scan_and_sync(full=True)) == (0, 1, 0)
    assert server.rows[path][7] == "txt"


def test_folder_loops_are_entered_once(server):
    put(server, "app/a.txt")
    (server.root / "app" / "loop").symlink_to(server.root)
    assert server.ducklake_engine.scan_and_sync()["warehouse_files"] == 1


def test_without_postgresql_the_views_still_work(load_app):  # noqa: F811
    app = load_app()
    put_csv = Path(app.ducklake_engine.warehouse_dir) / "nums.csv"
    put_csv.write_text("a\n1\n")
    assert any("PostgreSQL" in e for e in app.ducklake_engine.scan_and_sync()["errors"])
    assert app.ducklake_engine.execute_query("SELECT a FROM raw_nums")["rows"] == [[1]]


def test_one_data_file_does_not_start_a_scan(server, monkeypatch):
    engine = server.ducklake_engine

    def query(sql):
        return engine.execute_query(sql).get("rows")

    engine.scan_and_sync()
    monkeypatch.setattr(engine, "_scan", lambda full: pytest.fail("scanned"))
    server.http.put("/warehouse/files/app/nums.csv", data=b"a\n1\n2\n")
    assert query("SELECT count(a) FROM raw_nums") == query("SELECT count(a) FROM raw_default_nums") == [[2]]
    assert server.rows[str(server.root / "app/nums.csv")][9] == [{"name": "a", "type": "BIGINT"}]

    server.http.put("/warehouse/files/app/nums.csv", data=b"b,c\nx,y\n")  # other columns
    assert query("SELECT b, c FROM raw_nums") == [["x", "y"]]
    server.http.put("/warehouse/files/other/nums.csv", data=b"z\n3\n")
    assert query("SELECT b FROM raw_nums") == [["x"]]
    server.http.delete("/warehouse/files/app/nums.csv")
    assert query("SELECT z FROM raw_nums") == [[3]]  # the one that is left
    server.http.delete("/warehouse/files/other/nums.csv")
    assert query("SELECT * FROM raw_nums") is None


def test_views_reach_threads_that_were_already_connected(server):
    engine, ready, go, seen = server.ducklake_engine, threading.Event(), threading.Event(), []

    def reader():
        engine.execute_query("SELECT 1")
        ready.set()
        go.wait(10)
        seen.append(engine.execute_query("SELECT a FROM raw_late").get("rows"))

    thread = threading.Thread(target=reader)
    thread.start()
    ready.wait(10)
    put(server, "late.csv", "a\n7\n")
    engine.scan_and_sync()
    go.set()
    thread.join()
    assert seen == [[[7]]]


def test_background_scan(server, monkeypatch):
    engine, go = server.ducklake_engine, threading.Event()
    assert server.http.get("/ducklake/scan").get_json()["scan"] == {"running": False}
    real = engine._scan
    monkeypatch.setattr(engine, "_scan", lambda full: go.wait(10) and real(full))
    put(server, "a.txt")
    r = server.http.post("/ducklake/scan", json={"full": True})
    assert r.status_code == 202 and r.get_json()["started"] and r.get_json()["scan"]["running"]
    assert server.http.post("/ducklake/scan", json={}).get_json()["started"] is False
    assert server.http.get("/status").status_code == 200  # others are served meanwhile
    go.set()
    scan = finished(engine)
    assert scan["full"] and scan["reason"] == "manual" and scan["result"]["new_files"] == 1

    monkeypatch.setattr(engine, "_scan", lambda full: 1 / 0)
    server.http.post("/ducklake/scan", json={})
    assert "division" in finished(engine)["error"]


def test_server_starts_before_the_scan_is_done(load_app, monkeypatch):  # noqa: F811
    import DuckLake

    go = threading.Event()
    monkeypatch.setattr(DuckLake.DuckLakeEngine, "_scan", lambda self, full: go.wait(10) and {"errors": []})
    app = load_app(ducklake={"auto_scan_on_startup": True})
    assert app.app.test_client().get("/status").status_code == 200
    assert app.ducklake_engine.scan_status["running"] and app.ducklake_engine.scan_status["reason"] == "startup"
    go.set()
    finished(app.ducklake_engine)


def test_delete_old_versions(server):
    engine, silver = server.ducklake_engine, Path(server.ducklake_engine.silver_dir)

    def sql(q):
        r = engine.execute_query(q)
        assert r["status"] == "success", r
        return r.get("rows")

    for schema in ("old_project", "kept"):
        sql(f"CREATE SCHEMA silver.{schema}")
        sql(f"CREATE TABLE silver.{schema}.t AS SELECT range AS n FROM range(1000)")
    sql("CREATE TABLE silver.kept.empty (n INTEGER)")
    (silver / "kept/empty").mkdir(exist_ok=True)
    sql("DROP TABLE silver.old_project.t")
    sql("DROP SCHEMA silver.old_project")
    assert list(silver.glob("old_project/t/*.parquet"))

    expire = lambda **body: server.http.post("/ducklake/expire", json=body)  # noqa: E731
    would = expire(older_than_days=0, dry_run=True).get_json()
    assert would["dry_run"] and would["expired_snapshots"] > 0
    assert expire(older_than_days=30, dry_run=True).get_json()["expired_snapshots"] == 0
    for bad in (-1, "x", 1.5, True):
        assert expire(older_than_days=bad).status_code == 400
    assert expire(older_than_days=0).get_json()["expired_snapshots"] == would["expired_snapshots"]
    cleaned = server.http.post("/ducklake/cleanup", json={"cleanup_all": True}).get_json()
    assert cleaned["status"] == "success" and cleaned["cleaned_files"] == 1
    assert cleaned["freed_bytes"] > 0 and cleaned["removed_folders"] == 2
    assert not (silver / "old_project").exists() and (silver / "kept/empty").is_dir()
    assert sql("SELECT count(*) FROM silver.kept.t") == [[1000]]


def test_ssh_enrollment_is_gone(server):
    page = server.http.get("/").get_data(as_text=True)
    assert "Maintenance" in page and "Enroll App" not in page
    assert server.http.post("/certs/apps", json={}).status_code == 404
    assert "ssh_public_key" not in server.http.get("/certs/status").get_json()
