"""Raw Bronze files in a project: exact paths, exact bytes, and many files per request."""

import hashlib
import io
import os
import tarfile
import time
from pathlib import Path

import DuckLake
import pytest
from test_security import load_app  # noqa: F401  (fixture)

NAME = "me@example.com/2024/03/05/msg_1.mbox"
BODY = b"From x\r\n\xff\xfe caf\xe9\n"  # not valid UTF-8


@pytest.fixture
def server(load_app):  # noqa: F811
    app = load_app()
    app.root = app.ducklake_engine.warehouse_dir
    app.http = app.app.test_client()
    return app


def _tar(*members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data, kind in members:
            info = tarfile.TarInfo(name)
            info.type, info.size = kind, len(data)
            info.linkname = "/etc/passwd" if kind == tarfile.SYMTYPE else ""
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.parametrize("kwargs", [
    {"data": BODY, "content_type": "application/octet-stream"},
    {"data": {"file": (io.BytesIO(BODY), "other.name")}},
    {"data": BODY, "content_type": "application/x-www-form-urlencoded"},  # what curl --data-binary sends
])
def test_upload_keeps_folders_and_bytes(server, kwargs):
    r = server.http.put(f"/projects/maildata/files/{NAME}", **kwargs)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["sha256"] == hashlib.sha256(BODY).hexdigest()
    assert (server.root / "maildata" / NAME).read_bytes() == BODY
    assert server.http.get(f"/projects/maildata/files/{NAME}").data == BODY
    assert server.http.delete(f"/projects/maildata/files/{NAME}").status_code == 200
    assert server.http.get(f"/projects/maildata/files/{NAME}").status_code == 404


def test_form_without_a_file_is_refused(server):
    r = server.http.put("/projects/maildata/files/a.txt", data={"other": "x"}, content_type="multipart/form-data")
    assert r.status_code == 400 and not (server.root / "maildata/a.txt").exists()


def test_projects_used_to_be_in_a_folder_called_default(server):
    http, root = server.http, server.root
    old = root / "default/maildata/a/b.mbox"
    old.parent.mkdir(parents=True)
    old.write_bytes(BODY)
    assert DuckLake.parse_warehouse_rel_path(Path("default/maildata/a/b.mbox")) == ("default", "maildata", "default/maildata")
    assert http.get("/projects/maildata/files/a/b.mbox").data == BODY
    assert http.put("/projects/maildata/files/a/b.mbox", data=b"new").status_code == 200
    assert old.read_bytes() == b"new" and not (root / "maildata/a/b.mbox").exists()  # no second copy

    # Clients that still ask for the old folder get the new one
    for url, rel in (("/warehouse/files/default/app/x/c.txt", "app/x/c.txt"), ("/projects/app/files/d.txt", "app/d.txt")):
        assert http.put(url, data=b"x").status_code in (200, 201)
        assert (root / rel).read_bytes() == b"x" and http.get(url).data == b"x"
    r = http.post("/projects/app/upload", data={"target": "warehouse", "file": (io.BytesIO(b"x"), "e.txt")}).get_json()
    assert (r["relative_path"], r["project_id"]) == ("app/e.txt", "app")
    r = http.post("/warehouse/upload", data={"project_id": "app", "destination_path": "in", "file": (io.BytesIO(b"x"), "f.txt")})
    assert r.get_json()["relative_path"] == "app/in/f.txt"
    assert not (root / "default/app").exists()


def test_linked_drive_in_the_warehouse(server, tmp_path):
    (tmp_path / "drive/shows/s1").mkdir(parents=True)
    (server.root / "usb3").symlink_to(tmp_path / "drive")
    r = server.http.put("/projects/shows/files/s1/a.txt?mount=usb3", data=b"x")
    assert r.status_code == 200 and (tmp_path / "drive/shows/s1/a.txt").is_file()
    path = Path("usb3/shows/s1/a.txt")
    assert DuckLake.parse_warehouse_rel_path(path, server.root) == ("usb3", "shows", "usb3/shows")
    assert DuckLake.parse_warehouse_rel_path(Path("plain/shows/a.txt"), server.root) == ("default", "plain", "plain")
    r = server.http.put("/projects/shows/files/a.txt?mount=usb4", data=b"x")
    assert r.status_code == 400 and not (server.root / "usb4").exists()


def test_archive(server):
    reg = tarfile.REGTYPE
    r = server.http.post("/projects/maildata/files", data=_tar(
        (NAME, BODY, reg), ("a/photo.jpg", b"jpg", reg),
        ("../../escape.txt", b"x", reg), ("a/.hidden", b"x", reg), ("a/link", b"", tarfile.SYMTYPE),
    ))
    res = r.get_json()
    assert r.status_code == 200 and res["status"] == "partial"
    assert res["files"][NAME] == {"file_size_bytes": len(BODY), "sha256": hashlib.sha256(BODY).hexdigest()}
    assert set(res["files"]) == {NAME, "a/photo.jpg"}
    assert set(res["errors"]) == {"../../escape.txt", "a/.hidden", "a/link"}
    stored = {str(p.relative_to(server.root)) for p in server.root.rglob("*") if p.is_file()}
    assert stored == {f"maildata/{NAME}", "maildata/a/photo.jpg"}


def test_truncated_archive_reports_what_was_stored(server):
    good = _tar((NAME, BODY, tarfile.REGTYPE), ("b.bin", b"y" * 5000, tarfile.REGTYPE))
    r = server.http.post("/projects/maildata/files", data=good[:2500])
    assert r.status_code == 400
    assert list(r.get_json()["files"]) == [NAME]
    assert not (server.root / "maildata/b.bin").exists()


@pytest.mark.parametrize("project", ["..", "%2e%2e"])
def test_project_name_cannot_leave_the_warehouse(server, project):
    (server.root.parent / "secret.txt").write_text("secret")
    r = server.http.get(f"/projects/{project}/files/secret.txt")
    assert r.status_code in (404, 400) and b"secret\n" not in r.data
    assert server.ducklake_engine.find_project_file("..", "secret.txt") is None


def test_project_owns_a_top_level_folder(load_app):  # noqa: F811
    app = load_app()
    app.ducklake_engine.config["storage"]["project_folders"] = {"maildata": ["MailBoxData"]}
    http, root, name = app.app.test_client(), app.ducklake_engine.warehouse_dir, f"MailBoxData/{NAME}"

    r = http.post("/projects/maildata/files", data=_tar((name, BODY, tarfile.REGTYPE), ("other/a.txt", b"x", tarfile.REGTYPE)))
    assert r.get_json()["status"] == "success"
    assert (root / name).read_bytes() == BODY
    assert (root / "MailBoxData/other/a.txt").is_file() and not (root / "maildata").exists()
    assert http.get(f"/projects/maildata/files/{name}").data == BODY
    assert DuckLake.parse_warehouse_rel_path(Path(name)) == ("default", "maildata", "MailBoxData/me@example.com")

    # Its data files are stored but never read: no SQL view, and no full scan on upload
    r = http.post("/projects/maildata/files", data=_tar(
        ("MailBoxData/a/x/sheet.csv", b"a,b\n1,2\n", tarfile.REGTYPE)))
    assert r.get_json()["status"] == "success"
    http.put("/projects/other/files/own.csv", data=b"a,b\n1,2\n")
    app.ducklake_engine.scan_and_sync()
    assert "raw_own" in app.ducklake_engine._raw_views and "raw_sheet" not in app.ducklake_engine._raw_views

    # The projects page shows that folder, and the usual one for other projects
    assert app.ducklake_engine.create_project("maildata")["warehouse_dir"] == str(root / "MailBoxData")
    assert app.ducklake_engine.create_project("other")["warehouse_dir"] == str(root / "other")

    # Not through another project, and not out of the folder
    assert http.put(f"/projects/other/files/{name}", data=b"x").status_code == 400
    assert http.get(f"/projects/other/files/{name}").status_code == 404
    r = http.post("/projects/maildata/files", data=_tar(("MailBoxData/../../up.txt", b"x", tarfile.REGTYPE)))
    assert list(r.get_json()["errors"]) == ["MailBoxData/../../up.txt"]

    # Deleting the project cannot take the folder with it
    body, status = app.ducklake_engine.delete_project("maildata", purge_files=True)
    assert status == 409 and "MailBoxData" in body["error"] and (root / name).is_file()


@pytest.mark.parametrize("folder", ["a/b", ".hidden", ""])
def test_project_folder_must_be_top_level(monkeypatch, folder):
    monkeypatch.setitem(DuckLake._MODULE_CONFIG, "storage", {"project_folders": {"maildata": [folder]}})
    with pytest.raises(ValueError):
        DuckLake.project_folders()


def test_missing_exact_path_does_not_search_the_warehouse(server, monkeypatch):
    monkeypatch.setattr(server.ducklake_engine, "_walk_warehouse_root", lambda _: pytest.fail("searched"))
    assert server.http.get("/warehouse/files/MailBoxData/none.mbox").status_code == 404


def test_uploads_keep_the_name_and_description_of_a_project(load_app, monkeypatch):  # noqa: F811
    psycopg = pytest.importorskip("psycopg")
    info = os.environ.get("TEST_POSTGRES")
    if not info:
        pytest.skip("TEST_POSTGRES is not set")
    pg = dict(part.split("=", 1) for part in info.split())
    name = f"projects_{time.time_ns()}"
    monkeypatch.setattr(DuckLake, "psycopg", psycopg)
    with psycopg.connect(info, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    try:
        for key, value in {**pg, "dbname": name}.items():
            monkeypatch.setenv(f"PG_{key.upper()}", value)  # else a .env here would name another server
        app = load_app()
        http = app.app.test_client()

        def shown():
            project = next(p for p in http.get("/projects").get_json()["projects"] if p["project_id"] == "library")
            return project["display_name"], project["description"]

        http.post("/projects", json={"project_id": "library", "display_name": "My Library", "description": "Books"})
        assert shown() == ("My Library", "Books")
        assert http.put("/projects/library/files/a.txt", data=BODY, content_type="application/octet-stream").status_code == 200
        assert http.post("/projects/library/files", data=_tar(("b.txt", BODY, tarfile.REGTYPE)), content_type="application/x-tar").status_code == 200
        assert http.put("/projects/library/tables/t", json=[{"a": 1}]).status_code == 200
        assert shown() == ("My Library", "Books")
        answer = http.post("/projects", json={"project_id": "library", "display_name": "Library"}).get_json()
        assert (answer["display_name"], answer["description"]) == shown() == ("Library", "Books")
        http.post("/projects", json={"project_id": "library", "description": ""})
        assert shown() == ("Library", "")
    finally:
        DuckLake.close_pg_pool()
        with psycopg.connect(info, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE {name} WITH (FORCE)")
