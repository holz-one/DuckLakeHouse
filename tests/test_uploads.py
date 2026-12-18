"""Uploads in parts, on both servers, and the Linux command."""

import hashlib
import importlib
import importlib.util
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from test_security import load_app  # noqa: F401  (fixture)
from werkzeug.serving import make_server

import uploads

DATA = os.urandom(300_000)


@pytest.fixture
def lake(load_app, monkeypatch):  # noqa: F811
    app = load_app()
    app.root = Path(app.ducklake_engine.warehouse_dir)
    monkeypatch.setattr(app, "file_server_online", lambda: False)
    sys.modules.pop("warehouse_server", None)
    app.files = importlib.import_module("warehouse_server").app.test_client()
    yield app
    sys.modules.pop("warehouse_server", None)


def start(app, code=200, **body):
    r = app.app.test_client().post("/warehouse/uploads", json={"path": "default/photos/ق #1.jpg", "size": len(DATA), **body})
    assert r.status_code == code, r.get_json()
    return r.get_json()


def send(client, job, offset, data):
    return client.patch(job["url"], data=data, headers={"Upload-Offset": str(offset)})


def finish(app, job, **body):
    return app.app.test_client().post(f"/warehouse/uploads/{job['id']}/finish", json={"store": job["store"], **body})


def test_upload_goes_on_after_an_interruption(lake):
    job = start(lake, modified=1_700_000_000.5)
    assert send(lake.files, job, 0, DATA[:100_000]).get_json()["offset"] == 100_000
    assert finish(lake, job).status_code == 409
    again = start(lake, modified=1_700_000_000.5)
    assert (again["id"], again["offset"]) == (job["id"], 100_000)
    assert lake.files.get(again["url"]).get_json()["offset"] == 100_000
    r = send(lake.files, again, 0, DATA[:10])
    assert (r.status_code, r.get_json()["offset"]) == (409, 100_000)
    assert send(lake.files, again, 100_000, DATA[100_000:] + b"x").status_code == 400
    assert send(lake.app.test_client(), again, 100_000, DATA[100_000:]).status_code == 200  # the lake server can do it too
    r = finish(lake, again, sha256=hashlib.sha256(DATA).hexdigest())
    assert r.status_code == 201, r.get_json()
    file = lake.root / "default/photos/ق #1.jpg"
    assert file.read_bytes() == DATA and file.stat().st_mtime == 1_700_000_000.5
    assert list((lake.root / ".uploads").iterdir()) == []
    assert finish(lake, again).status_code == 404


def test_files_that_exist(lake):
    file = lake.root / "default/photos/ق #1.jpg"
    file.parent.mkdir(parents=True)
    file.write_bytes(DATA)
    os.utime(file, (1000, 1000))
    for how in ("skip", "rename"):
        job = start(lake, modified=1000, if_exists=how)
        assert (job["state"], job["same"]) == ("exists", True)
    assert start(lake, modified=2000)["same"] is False
    job = start(lake, size=3, if_exists="rename")
    assert job["path"] == "default/photos/ق #1 (2).jpg"
    assert send(lake.files, job, 0, b"new").status_code == 200 and finish(lake, job).status_code == 201
    assert file.read_bytes() == DATA

    job = start(lake, size=3, if_exists="replace")
    send(lake.files, job, 0, b"abc")
    assert finish(lake, job).status_code == 201 and file.read_bytes() == b"abc"

    job = start(lake, path="default/a.txt", size=1)
    send(lake.files, job, 0, b"1")
    (lake.root / "default/a.txt").write_text("someone else")
    assert finish(lake, job).status_code == 409 and (lake.root / "default/a.txt").read_text() == "someone else"


def test_damage_empty_files_and_cancel(lake):
    job = start(lake)
    send(lake.files, job, 0, DATA)
    assert finish(lake, job, sha256="0" * 64).status_code == 422
    assert start(lake)["offset"] == 0  # begins anew
    assert lake.app.test_client().delete(f"/warehouse/uploads/{job['id']}?store=default").status_code == 200
    assert lake.files.get(job["url"]).status_code == 404
    job = start(lake, path="default/empty", size=0)
    assert finish(lake, job).status_code == 201 and (lake.root / "default/empty").read_bytes() == b""


@pytest.mark.parametrize("path", ["", "..", "../x", "a/../x", "a//b", ".env", "a/.uploads/x", "a\\b", "a\nb", "a/ b", "x" * 300, None, 5])
def test_names_that_are_refused(lake, path):
    start(lake, code=400, path=path)


def test_space_and_wrong_values(lake, monkeypatch):
    for body in ({"size": -1}, {"size": "5"}, {"size": True}, {"modified": "now"}, {"if_exists": "x"}, {"store": 5}, {"store": "other"}):
        start(lake, code=400, **body)
    start(lake, code=507, size=10 ** 17)


def test_access(lake):
    job = start(lake)
    url = job["url"]
    for bad in (url.split("?")[0], url + "0", url.replace(job["id"], "0" * 40), url.replace("store=default", "store=other")):
        assert lake.files.patch(bad, data=b"x", headers={"Upload-Offset": "0"}).status_code == 403, bad
    # A link for uploading is not one for reading, nor the other way round
    query = url.split("?")[1]
    (lake.root / job["id"]).write_text("secret")
    assert lake.files.get(f"/warehouse/files/{job['id']}?{query}").status_code == 403

    lake.CONFIG["auth"]["require_api_key"] = True
    c = lake.app.test_client()
    assert c.post("/warehouse/uploads", json={}).status_code == 401
    keys = {name: {"Authorization": "Bearer " + lake.auth_store().create_api_key(name, **options)}
            for name, options in {"phone": {"warehouse_only": True}, "reader": {"read_only": True}}.items()}
    body = {"path": "default/a", "size": 1}
    assert c.post("/warehouse/uploads", json=body, headers=keys["reader"]).status_code == 403
    assert c.post("/warehouse/uploads", json=body, headers=keys["phone"]).status_code == 200
    assert c.get("/warehouse/sources", headers=keys["phone"]).status_code == 200
    assert send(c, job, 0, DATA).status_code == 200  # the signature is enough
    assert c.post(f"/warehouse/uploads/{job['id']}/finish", json={"store": "default"}).status_code == 401
    for page in ("/upload", "/upload/app.webmanifest", "/upload/sw.js", "/client/upload"):
        assert c.get(page).status_code == 200, page


def test_a_late_request_can_not_write_after_its_successor(tmp_path):
    part = tmp_path / "part"
    part.write_bytes(b"abc")
    assert uploads._append(part, 3, b"def")
    assert not uploads._append(part, 3, b"XYZ")
    assert part.read_bytes() == b"abcdef"


def test_other_pages_may_only_send_parts(lake):
    r = lake.files.options("/warehouse/uploads/" + "0" * 40, headers={"Origin": "https://x", "Access-Control-Request-Method": "PATCH"})
    assert r.headers["Access-Control-Allow-Origin"] == "*" and "Upload-Offset" in r.headers["Access-Control-Allow-Headers"]
    assert "Access-Control-Allow-Origin" not in lake.files.get("/warehouse/files/a", headers={"Origin": "https://x"}).headers


def test_key_comes_with_a_code_for_the_phone(lake):
    r = lake.app.test_client().post("/api-keys", json={"app_name": "phone", "warehouse_only": True}).get_json()
    assert len(r["upload_qr"]) == len(r["upload_qr"][0]) and set("".join(r["upload_qr"])) == {"0", "1"}


@pytest.fixture
def command(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("warehouse_upload", Path(uploads.__file__).parent / "clients" / "warehouse_upload.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "CONFIG", tmp_path / "none.json")
    monkeypatch.delenv("WAREHOUSE_KEY", raising=False)
    return module


def test_linux_command(lake, command, tmp_path, monkeypatch, capsys):
    http = make_server("127.0.0.1", 0, lake.app, threaded=True)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    monkeypatch.setenv("WAREHOUSE_URL", f"http://127.0.0.1:{http.server_port}")
    monkeypatch.setattr(uploads, "PART", 100_000)
    folder = tmp_path / "Füße"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "ق.bin").write_bytes(DATA)
    (folder / "empty").touch()
    (folder / ".hidden").write_text("no")
    try:
        # The connection is lost once, after the part has arrived
        real, calls = command.request, []

        def unsteady(url, method="GET", *args, **kwargs):
            answer = real(url, method, *args, **kwargs)
            calls.append(method)
            if calls.count("PATCH") == 2 and method == "PATCH":
                raise command.Failed("lost")
            return answer

        monkeypatch.setattr(command, "request", unsteady)
        monkeypatch.setattr(command.time, "sleep", lambda s: None)
        args = ["--path", "default/box", "--verify", str(folder)]
        assert command.main(args) == 0
        assert calls.count("PATCH") == 3  # nothing was sent twice
        assert (lake.root / "default/box/Füße/sub/ق.bin").read_bytes() == DATA
        assert not (lake.root / "default/box/Füße/.hidden").exists()
        assert command.main(args) == 0 and "0 uploaded, 2 already there" in capsys.readouterr().err
        (folder / "sub" / "ق.bin").write_bytes(b"other")
        assert command.main(args) == 1 and "another file" in capsys.readouterr().err
        assert command.main([*args, "--if-exists", "rename"]) == 0
        assert (lake.root / "default/box/Füße/sub/ق (2).bin").read_bytes() == b"other"
    finally:
        http.shutdown()
        http.server_close()


def test_command_protects_the_key(command, tmp_path, monkeypatch, capsys):
    with pytest.raises(command.Failed, match="https"):
        command.check_server("http://8.8.8.8")
    command.CONFIG.write_text('{"server": "https://mine.example", "api_key": "dlh_secret"}')
    monkeypatch.setenv("WAREHOUSE_URL", "http://127.0.0.1:9")
    seen = []
    monkeypatch.setattr(command, "Uploader", lambda server, key, *a: seen.append(key) or (_ for _ in ()).throw(command.Failed("stop")))
    assert command.main(["x"]) == 1 and seen == [None]


def test_old_parts_are_removed(lake):
    job = start(lake)
    old = time.time() - 8 * 86400
    for f in (lake.root / ".uploads").iterdir():
        os.utime(f, (old, old))
    start(lake, path="default/other.txt")
    assert lake.files.get(job["url"]).status_code == 404


def test_parts_may_come_by_post(lake):
    job = start(lake)
    r = lake.files.post(job["url"], data=DATA, headers={"Upload-Offset": "0"})
    assert (r.status_code, r.get_json()["offset"]) == (200, len(DATA))
    assert finish(lake, job).status_code == 201


def test_android_app_download(lake, tmp_path, monkeypatch):
    monkeypatch.setattr(lake, "BASE_DIR", tmp_path)
    client = lake.app.test_client()
    r = client.get("/client/android")
    assert r.status_code == 404 and "built" in r.get_json()["error"]
    apk = tmp_path / "clients" / "android" / "warehouse-upload.apk"
    apk.parent.mkdir(parents=True)
    apk.write_bytes(b"PK test")
    r = client.get("/client/android")
    assert r.status_code == 200 and r.data == b"PK test" and r.mimetype == "application/vnd.android.package-archive"
