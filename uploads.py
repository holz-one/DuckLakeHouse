"""
Uploads of any size to the Warehouse, in parts, that go on after a lost connection.

    POST  /warehouse/uploads             lake server: checks the name and the space, gives a signed address
    PATCH <address>, Upload-Offset: n    Warehouse file server: adds a part (or POST, for clients without PATCH)
    GET   <address>                      how much has arrived, to go on from there
    POST  /warehouse/uploads/<id>/finish lake server: puts the file in its place and lists it

Parts go to the file server, so that a slow phone never holds one of the lake server's few threads. Until
then the file is in a hidden folder of its store, which scans and downloads leave out. Asking again for the
same file gives the same upload, so clients have nothing to remember.
"""

import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlencode

from flask import jsonify, request

import file_links
from DuckLake import StoreError, resolve_safe_path, store_online, store_root

FOLDER = ".uploads"
NOT_YOURS = "This API key has no access to the project of that file."
MAX_PART = 64 * 1024 * 1024
PART = 8 * 1024 * 1024  # what clients are told to send
KEEP_DAYS = 7
LINK_HOURS = 24
SPARE_BYTES = 200 * 1024 * 1024  # left free on the drive
_ID = re.compile(r"[0-9a-f]{40}")


def _files(store: Dict[str, Any], upload_id: str) -> Tuple[Path, Path]:
    """The unfinished file, and what is known about it."""
    folder = store_root(store) / FOLDER
    return folder / upload_id, folder / f"{upload_id}.json"


def _append(path: Path, offset: int, data: bytes) -> bool:
    """
    Adds data if the file ends at offset. It is locked only for this moment: a request of a lost connection
    may hang on for long, and must neither block its successor nor write after it.
    """
    with open(path, "r+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        if f.seek(0, os.SEEK_END) != offset:
            return False
        try:
            f.write(data)
            f.flush()
        except OSError:
            f.truncate(offset)
            raise
        return True


def _fail(message: str, code: int, **extra):
    return jsonify({"status": "error", "error": message, **extra}), code


def add_routes(app, settings):
    """The addresses that take parts, on either server. settings() returns (config, stores)."""

    @app.route("/warehouse/uploads/<upload_id>", methods=["GET", "PATCH", "POST"])
    def upload_part(upload_id):
        """Adds the next part of an upload, or tells with GET how much has arrived."""
        config, stores = settings()
        args = request.args
        if not _ID.fullmatch(upload_id) or not file_links.link_is_valid(
                config, args.get("store"), upload_id, args.get("expires"), args.get("signature", ""), kind="warehouse-upload"):
            return _fail("This upload address is not valid, or no longer. Start the upload again: it goes on where it was.", 403)
        store = next((s for s in stores if s["id"] == args["store"]), None)
        if not store or store["read_only"] or not store_online(store):
            return _fail(f"Warehouse store '{args['store']}' can't be written to now.", 503)
        path, info = _files(store, upload_id)
        try:
            size = json.loads(info.read_text(encoding="utf-8"))["size"]
            offset = path.stat().st_size
        except FileNotFoundError:
            return _fail("There is no such upload. Start it again.", 404)
        if request.method == "GET":
            return jsonify({"status": "success", "offset": offset, "size": size})

        length = request.content_length
        if length is None or length > MAX_PART:
            return _fail(f"Send parts of at most {MAX_PART} bytes, with their length.", 413)
        start = request.headers.get("Upload-Offset", "")
        if not start.isascii() or not start.isdigit() or int(start) != offset:
            return _fail("The upload goes on from another place.", 409, offset=offset)
        if offset + length > size:
            return _fail("This is more than the size that was announced.", 400, offset=offset)
        while length:
            data = request.stream.read(min(length, 256 * 1024))
            if not data:
                break  # cut off: what came is kept
            try:
                if not _append(path, offset, data):
                    return _fail("Another connection has taken over this upload.", 409, offset=path.stat().st_size)
            except FileNotFoundError:
                return _fail("There is no such upload any more.", 404)
            except OSError as e:
                if e.errno in (errno.ENOSPC, errno.EDQUOT):
                    return _fail("The drive is full.", 507, offset=offset)
                raise
            offset += len(data)
            length -= len(data)
        return jsonify({"status": "success", "offset": offset, "size": size})


class Uploads:
    """Starts and finishes uploads, on the lake server."""

    def __init__(self, engine):
        self.engine = engine
        self._lock = threading.Lock()

    @staticmethod
    def _same(path: Path, size: int, modified: Optional[float]) -> bool:
        """Whether a file that exists is the one to upload: uploads keep the time of change."""
        st = path.stat()
        return st.st_size == size and (modified is None or abs(st.st_mtime - modified) < 2)

    def _remove_old(self, store: Dict[str, Any]):
        for path in (store_root(store) / FOLDER).glob("*"):
            try:
                if path.stat().st_mtime < time.time() - KEEP_DAYS * 86400:
                    path.unlink()
            except OSError:
                pass

    def start(self, config: Dict[str, Any], body: Dict[str, Any], allowed: Callable[[Path], bool] = lambda path: True) -> Dict[str, Any]:
        """
        allowed(path) says whether this client may write there.

        Body: `path` and `size`, and optionally `store`, `modified` (Unix time), and `if_exists`: skip (default),
        replace, or rename, which keeps both. `state` in the answer is exists, or upload with where to go on.
        """
        name, size, modified = body.get("path"), body.get("size"), body.get("modified")
        store_id, if_exists = body.get("store") or None, body.get("if_exists") or "skip"
        if not isinstance(name, str) or not (store_id is None or isinstance(store_id, str)):
            raise StoreError("'path' is required")
        name = name.strip("/")
        parts = name.split("/")
        # The same file must get the same name on every system, and hidden files are the server's own
        if not name or any(not p or p.startswith(".") or p != p.strip() or len(p.encode("utf-8", "replace")) > 240 for p in parts) \
                or re.search(r"[\x00-\x1f\x7f\\\ud800-\udfff]", name) or len(name) > 1000:
            raise StoreError("'path' must be a path such as photos/a.jpg, without hidden files, '..' or backslashes")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise StoreError("'size' must be the number of bytes")
        if modified is not None and (isinstance(modified, bool) or not isinstance(modified, (int, float)) or not 0 <= modified < 2 ** 33):
            raise StoreError("'modified' must be a Unix time")
        if if_exists not in ("skip", "replace", "rename"):
            raise StoreError("'if_exists' must be skip, replace or rename")

        with self._lock:
            path = self.engine.warehouse_write_path(name, store_id)
            if not path:
                raise StoreError("'path' is not valid")
            if not allowed(path):
                raise StoreError(NOT_YOURS, 403)
            store = self.engine._store_of(path)
            if path.is_dir():
                raise StoreError(f"'{name}' is a folder", 409)
            original, n = path, 1
            while path.exists() and if_exists != "replace":
                same = self._same(path, size, modified)
                if same or if_exists == "skip":
                    return {"state": "exists", "same": same, "store": store["id"], "path": str(path.relative_to(store_root(store)))}
                n += 1
                path = original.with_name(f"{original.stem} ({n}){original.suffix}")

            name = str(path.relative_to(store_root(store)))
            upload_id = hashlib.sha256(json.dumps([name, size, modified]).encode()).hexdigest()[:40]
            file, info = _files(store, upload_id)
            self._remove_old(store)
            have = file.stat().st_size if file.exists() and info.exists() else 0
            if shutil.disk_usage(store_root(store)).free < size - have + SPARE_BYTES:
                raise StoreError(f"There is not enough space in Warehouse store '{store['id']}'", 507)
            file.parent.mkdir(mode=0o700, exist_ok=True)
            info.write_text(json.dumps({"path": name, "size": size, "modified": modified, "replace": if_exists == "replace"}), encoding="utf-8")
            file.touch()
        expires, signature = file_links.sign(config, store["id"], upload_id, LINK_HOURS, kind="warehouse-upload")
        query = urlencode({"store": store["id"], "expires": expires, "signature": signature})
        return {"state": "upload", "id": upload_id, "store": store["id"], "path": name, "offset": have, "size": size,
                "part_size": PART, "address": f"/warehouse/uploads/{upload_id}?{query}"}

    def _find(self, upload_id: str, store_id: Any) -> Tuple[Dict[str, Any], Path, Path]:
        if not _ID.fullmatch(upload_id) or not isinstance(store_id, str) or not store_id:
            raise StoreError("'store' and the id of an upload are required")
        store = self.engine._check_writable(self.engine._stores(store_id)[0])
        file, info = _files(store, upload_id)
        if not file.exists() or not info.exists():
            raise StoreError("There is no such upload. Start it again.", 404)
        return store, file, info

    def finish(self, upload_id: str, body: Dict[str, Any], allowed: Callable[[Path], bool] = lambda path: True) -> Dict[str, Any]:
        """Optional in the body: `sha256`, which the whole file is checked against."""
        with self._lock:
            store, file, info_file = self._find(upload_id, body.get("store"))
            info = json.loads(info_file.read_text(encoding="utf-8"))
            if not allowed(store_root(store) / info["path"]):
                raise StoreError(NOT_YOURS, 403)
            if file.stat().st_size != info["size"]:
                raise StoreError(f"Only {file.stat().st_size} of {info['size']} bytes have arrived", 409)
            if body.get("sha256") is not None:
                with open(file, "rb") as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() != str(body["sha256"]).lower():
                        self._remove(file, info_file)
                        raise StoreError("The file was damaged on the way. Upload it again.", 422)
            path = resolve_safe_path(store_root(store), info["path"])
            if path.exists() and not info["replace"]:
                raise StoreError(f"'{info['path']}' has been added by someone else meanwhile. Start the upload again.", 409)
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(file, "rb+") as f:
                os.fsync(f.fileno())
            if info["modified"] is not None:
                os.utime(file, (info["modified"], info["modified"]))
            try:
                os.replace(file, path)
            except OSError as e:
                if e.errno != errno.EXDEV:
                    raise
                # The folder is on another drive, linked into the store
                near = path.with_name(f".{upload_id}.part")
                try:
                    shutil.copy2(file, near)
                    os.replace(near, path)
                finally:
                    near.unlink(missing_ok=True)
            self._remove(file, info_file)
        self.engine._catalog_changes([path])
        return {"store": store["id"], "path": info["path"], "size": info["size"]}

    @staticmethod
    def _remove(*files: Path):
        for f in files:
            f.unlink(missing_ok=True)

    def cancel(self, upload_id: str, store_id: Any, allowed: Callable[[Path], bool] = lambda path: True):
        with self._lock:
            store, file, info_file = self._find(upload_id, store_id)
            if not allowed(store_root(store) / json.loads(info_file.read_text(encoding="utf-8"))["path"]):
                raise StoreError(NOT_YOURS, 403)
            self._remove(file, info_file)
