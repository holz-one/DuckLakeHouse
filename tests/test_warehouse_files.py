"""Raw Bronze files in a project: exact paths, exact bytes, and many files per request."""

import hashlib
import io
import tarfile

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
])
def test_upload_keeps_folders_and_bytes(server, kwargs):
    r = server.http.put(f"/projects/maildata/files/{NAME}", **kwargs)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["sha256"] == hashlib.sha256(BODY).hexdigest()
    assert (server.root / "default/maildata" / NAME).read_bytes() == BODY
    assert server.http.get(f"/projects/maildata/files/{NAME}").data == BODY
    assert server.http.delete(f"/projects/maildata/files/{NAME}").status_code == 200
    assert server.http.get(f"/projects/maildata/files/{NAME}").status_code == 404


def test_files_from_before_mounts_are_still_found(server):
    old = server.root / "maildata/a/b.mbox"
    old.parent.mkdir(parents=True)
    old.write_bytes(BODY)
    assert server.http.get("/projects/maildata/files/a/b.mbox").data == BODY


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
    assert stored == {f"default/maildata/{NAME}", "default/maildata/a/photo.jpg"}


def test_truncated_archive_reports_what_was_stored(server):
    good = _tar((NAME, BODY, tarfile.REGTYPE), ("b.bin", b"y" * 5000, tarfile.REGTYPE))
    r = server.http.post("/projects/maildata/files", data=good[:2500])
    assert r.status_code == 400
    assert list(r.get_json()["files"]) == [NAME]
    assert not (server.root / "default/maildata/b.bin").exists()


@pytest.mark.parametrize("project", ["..", "%2e%2e"])
def test_project_name_cannot_leave_the_warehouse(server, project):
    (server.root.parent / "secret.txt").write_text("secret")
    r = server.http.get(f"/projects/{project}/files/secret.txt")
    assert r.status_code in (404, 400) and b"secret\n" not in r.data
    assert server.ducklake_engine.find_project_file("..", "secret.txt") is None
