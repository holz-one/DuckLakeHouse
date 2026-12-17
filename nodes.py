"""
Other DuckLakeHouse servers that this one is linked to.

A node is an address and an API key made on that server. The keys have to be sent, so unlike the keys
of this server's own apps they can't be kept as hashes: they are in <db_cache_dir>/nodes.sqlite3
(mode 0600), apart from PostgreSQL, so SQL run through the lakehouse cannot reach them.
"""

import http.client
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("ducklake.nodes")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    url TEXT NOT NULL UNIQUE,
    api_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    helper INTEGER NOT NULL DEFAULT 0
);
"""


class NodeError(RuntimeError):
    """A node can't be used, with a message for the person who asked."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def check_url(url: Any) -> str:
    """
    The address of a server, without a trailing slash. The key is sent with every request, so plain
    http is only for private networks.
    """
    url = str(url or "").strip().rstrip("/")
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        parts = None
    if not parts or parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None \
            or parts.path or parts.query or parts.fragment or re.search(r"\s", url):
        raise NodeError("Enter an address such as http://10.0.2.2:5000 or https://ducklake.example.com", 400)
    if parts.scheme == "http":
        try:
            found = {info[4][0] for info in socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)}
        except (OSError, UnicodeError):
            raise NodeError(f"No address was found for '{parts.hostname}'")
        if not all(ipaddress.ip_address(ip.split("%")[0]).is_private for ip in found):
            raise NodeError("Use https:// for a server outside your own network, because the API key is sent to it", 400)
    return url


class NodeStore:
    """The linked servers and their keys."""

    def __init__(self, path: Path):
        self.path = Path(path)

    @contextmanager
    def _db(self):
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.row_factory = sqlite3.Row
            db.executescript(_SCHEMA)
            if "helper" not in {r["name"] for r in db.execute("PRAGMA table_info(nodes)")}:  # made by an older version
                db.execute("ALTER TABLE nodes ADD COLUMN helper INTEGER NOT NULL DEFAULT 0")
            with db:
                yield db
        finally:
            db.close()

    def list(self) -> List[Dict[str, Any]]:
        """Every node, without its key."""
        with self._db() as db:
            return [{**dict(r), "helper": bool(r["helper"])} for r in db.execute("SELECT id, name, url, created_at, helper FROM nodes ORDER BY name")]

    def set_helper(self, node_id: int, helper: bool):
        with self._db() as db:
            db.execute("UPDATE nodes SET helper = ? WHERE id = ?", (int(helper), node_id))

    def add(self, name: Any, url: str, api_key: str) -> int:
        name = str(name or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", name):
            raise NodeError("Use 1-64 letters, digits, spaces, dots, dashes or underscores for the name", 400)
        try:
            with self._db() as db:
                return db.execute("INSERT INTO nodes (name, url, api_key, created_at) VALUES (?, ?, ?, ?)",
                                  (name, url, api_key, time.time())).lastrowid
        except sqlite3.IntegrityError:
            raise NodeError("There is already a node with this name or address. Remove it first to change it.", 409)

    def remove(self, node_id: int) -> bool:
        with self._db() as db:
            return db.execute("DELETE FROM nodes WHERE id = ?", (node_id,)).rowcount > 0

    def connect(self, node_id: int) -> "Node":
        with self._db() as db:
            row = db.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
        if not row:
            raise NodeError("Node not found", 404)
        return Node(row["url"], row["api_key"], row["name"])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # the key must only go to the address that was entered


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class Node:
    """Requests to one linked server."""

    def __init__(self, url: str, api_key: Any, name: str = ""):
        self.url = check_url(url)
        self.api_key = str(api_key or "").strip()
        if not re.fullmatch(r"dlh_[A-Za-z0-9_-]{20,100}", self.api_key):
            raise NodeError("That is not a DuckLakeHouse API key. It starts with dlh_.", 400)
        self.name = name or self.url

    @classmethod
    def for_lake(cls, url: str, token: str) -> "Node":
        """The server whose lake this one helps with. The token only opens its lake files."""
        node = cls.__new__(cls)
        node.url, node.api_key, node.name = check_url(url), token, "The server that asked"
        return node

    @contextmanager
    def _open(self, path: str, params: Optional[Dict[str, Any]] = None, method: str = "GET", data=None,
              headers: Optional[Dict[str, str]] = None, timeout: float = 60):
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        req = urllib.request.Request(
            f"{self.url}{path}{'?' + query if query else ''}", data=data, method=method,
            headers={"Authorization": f"Bearer {self.api_key}", **(headers or {})})
        try:
            with _OPENER.open(req, timeout=timeout) as res:
                yield res
        except urllib.error.HTTPError as e:
            try:
                reason = json.loads(e.read(65536)).get("error")
            except (ValueError, AttributeError, OSError):
                reason = None
            if e.code == 413:
                reason = "the table is larger than its upload limit (storage.max_upload_size_mb)"
            error = NodeError(f"{self.name}: {str(reason or f'HTTP {e.code}')[:500]}")
            error.node_status = e.code
            raise error
        except (OSError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", None) or e
            raise NodeError(f"{self.name} could not be reached: {reason}")

    def _json(self, path: str, body: Any = None, **kwargs) -> Dict[str, Any]:
        if body is not None:
            kwargs.update(data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with self._open(path, **kwargs) as res:
            try:
                answer = json.load(res)
            except ValueError:
                answer = None
        if not isinstance(answer, dict):
            raise NodeError(f"{self.name} did not answer like a DuckLakeHouse server")
        if answer.get("status") == "error":  # some come with HTTP 200
            raise NodeError(f"{self.name}: {str(answer.get('error') or 'unknown error')[:500]}")
        return answer

    def status(self) -> Dict[str, Any]:
        """What the console shows about a node."""
        s = self._json("/status", timeout=8)
        if s.get("service") != "DuckLakeHouse":
            raise NodeError(f"{self.name} did not answer like a DuckLakeHouse server")
        storage, key = s.get("storage") or {}, (s.get("client") or {}).get("api_key")
        if not key:
            raise NodeError(f"{self.name} runs a DuckLakeHouse version that is too old to be linked. Update it first.")
        return {
            "architecture": s.get("architecture"),
            "tables": storage.get("parquet_tables_count"),
            "lake": storage.get("lake", True),
            "files": storage.get("raw_warehouse_files_count"),
            "disk_free_gb": storage.get("disk_free_gb"),
            "read_only": bool(key.get("read_only")),
            "max_upload_mb": storage.get("max_upload_size_mb"),
        }

    def warehouse(self) -> Dict[str, Any]:
        """Its stores and categories."""
        stores = self._json("/warehouse/sources").get("warehouse_sources") or []
        return {"stores": [{k: v for k, v in s.items() if k != "mounts"} for s in stores],
                "categories": self._json("/warehouse/categories").get("categories") or []}

    def warehouse_files(self, args) -> Dict[str, Any]:
        params = {k: args.get(k) for k in ("q", "store", "category", "format", "offset")}
        found = self._json("/warehouse/files", params={**params, "limit": args.get("limit") or 500})
        return {"files": found.get("files") or [], "total_count": found.get("total_count") or 0}

    def warehouse_preview(self, path: str, store: Optional[str]) -> Dict[str, Any]:
        # Dots would be resolved on the way, and lead to another address
        if not path or any(part in ("", ".", "..") for part in path.split("/")):
            raise NodeError("'path' must be the path of a file", 400)
        return self._json(f"/warehouse/files/{urllib.parse.quote(path)}", params={"store": store, "preview": "true", "max_lines": 300})

    def warehouse_link(self, body: Dict[str, Any], https: bool) -> Dict[str, Any]:
        link = self._json("/warehouse/links", body, method="POST")
        url = str(link.get("url") or "")
        scheme = urllib.parse.urlsplit(url).scheme
        if scheme not in ("http", "https"):
            raise NodeError(f"{self.name} did not give a link")
        if https and scheme != "https":  # browsers don't load it in a page that came over https
            raise NodeError(f"{self.name} only gave an http:// link. Set server.warehouse_url to its https:// address there, "
                            "or open this page over http://.", 409)
        return {"url": url, "expires_at": link.get("expires_at")}

    def tables(self) -> List[Dict[str, Any]]:
        fields = ("project_id", "tier", "table_name", "row_count", "column_count", "file_size_bytes")
        return [{f: t.get(f) for f in fields} for t in self._json("/ducklake/tables", params={"files": "false"}).get("tables") or []]

    def table(self, project: str, table: str, tier: str) -> Optional[Dict[str, Any]]:
        """A table's columns and number of rows, or None if the node doesn't have it."""
        try:
            return self._json(self._table_path(table), params={"project_id": project, "tier": tier, "limit": 1})
        except NodeError as e:
            if getattr(e, "node_status", None) == 404 and "does not exist" in str(e):
                return None
            raise

    @staticmethod
    def _table_path(table: str) -> str:
        return f"/ducklake/tables/{urllib.parse.quote(table, safe='')}"

    def download(self, project: str, table: str, tier: str, path: str):
        with self._open(f"{self._table_path(table)}/download", params={"project_id": project, "tier": tier},
                        timeout=600) as res, open(path, "wb") as out:
            shutil.copyfileobj(res, out, 1024 * 1024)
            expected = res.headers.get("Content-Length")
            if expected is None or out.tell() != int(expected):
                raise NodeError(f"{self.name}: the download was cut off")

    def upload(self, project: str, table: str, tier: str, path: str) -> Dict[str, Any]:
        route = f"/projects/{urllib.parse.quote(project, safe='')}/tables/{urllib.parse.quote(table, safe='')}"
        with open(path, "rb") as data:
            return self._json(route, params={"tier": tier}, method="PUT", data=data, timeout=600, headers={
                "Content-Type": "application/x-parquet", "Content-Length": str(os.path.getsize(path))})


class _Downloaded:
    """A file on disk, offered like an uploaded one."""

    def __init__(self, path: str):
        self.path = path

    def save(self, dst):
        os.replace(self.path, dst)


class TableCopier:
    """Copies whole tables between this server and a node, one at a time in the background."""

    def __init__(self, engine, store: NodeStore):
        self.engine, self.store = engine, store
        self.status: Dict[str, Any] = {"running": False}
        self._lock = threading.Lock()

    def _local(self, project: str, table: str, tier: str) -> Optional[Dict[str, Any]]:
        info = self.engine.get_table_preview(table, 1, project_id=project, tier=tier)
        if info.get("status") == "success":
            return info
        if "does not exist" in str(info.get("error")):
            return None
        raise NodeError(f"This server: {info.get('error')}", 500)

    def start(self, node_id: int, direction: Any, project: Any, table: Any, tier: Any = "silver", replace: bool = False):
        """Checks that the copy can be made, and starts it. Never replaces a table unless told to."""
        if direction not in ("from_node", "to_node"):
            raise NodeError("'direction' must be from_node or to_node", 400)
        if tier not in ("silver", "gold"):
            raise NodeError("'tier' must be silver or gold", 400)
        for value in (project, table):
            # Anything else would be renamed on the way, and could land on another table
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,128}", value):
                raise NodeError("'project' and 'table' must be existing names", 400)
        node = self.store.connect(node_id)
        with self._lock:
            if self.status["running"]:
                raise NodeError("Another table is being copied. Try again when it is done.", 409)
            self.status = {"running": True, "node": node.name, "direction": direction, "project": project,
                           "table": table, "tier": tier, "started_at": time.time()}
        try:
            ours, theirs = self._local(project, table, tier), node.table(project, table, tier)
            source, target = (theirs, ours) if direction == "from_node" else (ours, theirs)
            names = (node.name, "this server") if direction == "from_node" else ("This server", node.name)
            limit = None
            if direction == "to_node":
                access = node.status()
                if access["read_only"]:
                    raise NodeError(f"This server's key for {node.name} is read-only. Link it again with a key that can write.", 403)
                limit = access["max_upload_mb"]
            if source is None:
                raise NodeError(f"{names[0]} has no table {project}.{table}", 404)
            if target is not None and not replace:
                error = NodeError(f"There is already a table {project}.{table} on {names[1]}, with "
                                  f"{target['total_rows']:,} rows", 409)
                error.exists = True
                raise error
        except Exception:
            self.status = {"running": False}
            raise
        threading.Thread(target=self._run, args=(node, source, limit), name="table-copy", daemon=True).start()

    def _run(self, node: Node, source: Dict[str, Any], limit_mb: Optional[int]):
        job = dict(self.status)
        try:
            job["rows"], job["notes"] = self._copy(node, source, job, limit_mb)
        except Exception as e:
            logger.error(f"Copying {job['project']}.{job['table']} ({job['direction']}, {node.name}) failed: {e}")
            job["error"] = str(e)
        self.status = {**job, "running": False, "finished_at": time.time()}

    def _copy(self, node: Node, source: Dict[str, Any], job: Dict[str, Any], limit_mb: Optional[int]):
        project, table, tier = job["project"], job["table"], job["tier"]
        fd, path = tempfile.mkstemp(prefix="node_copy_", suffix=".parquet", dir=str(self.engine.staging_dir))
        os.close(fd)
        try:
            if job["direction"] == "from_node":
                node.download(project, table, tier, path)
                sent = self.engine.parquet_rows(path)
                self.engine.create_project(project)
                result = self.engine.ingest_file_to_ducklake(_Downloaded(path), f"{table}.parquet", table, "replace",
                                                             project_id=project, tier=tier)
                if result.get("status") != "success":
                    raise NodeError(f"This server could not store the table: {result.get('error')}")
                copy = self._local(project, table, tier)
            else:
                error = self.engine.export_table_to(path, table, project, tier)
                if error:
                    raise NodeError(f"This server could not export the table: {error}")
                sent = self.engine.parquet_rows(path)
                size_mb = os.path.getsize(path) / 1024 ** 2
                if limit_mb and size_mb > limit_mb:
                    raise NodeError(f"The table takes {size_mb:,.0f} MB, and {node.name} accepts {limit_mb} MB at most "
                                    "(storage.max_upload_size_mb)")
                node.upload(project, table, tier, path)
                copy = node.table(project, table, tier)
        finally:
            if os.path.exists(path):
                os.remove(path)
        if not copy or copy["total_rows"] != sent:
            raise NodeError(f"The copy has {copy['total_rows'] if copy else 0:,} rows instead of {sent:,}. Check it before using it.")
        before = {c["name"]: c["type"] for c in source["schema"]}
        after = {c["name"]: c["type"] for c in copy["schema"]}
        # Parquet has no equivalent for a few types, such as HUGEINT
        changed = [f"{name} is {after.get(name, 'missing')} instead of {kind}" for name, kind in before.items() if after.get(name) != kind]
        return sent, changed
