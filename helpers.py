"""
Helper nodes: heavy read-only queries of this lake, run on a faster server.

The lake's owner sends a linked server the query, its own address and a key for its lake files. The
helper opens the owner's lake read-only over HTTP, from a copy of the catalog that the owner makes, and
returns the rows. It never gets access to PostgreSQL, and nothing is stored on it but that copy.

Whatever goes wrong with a helper, the owner runs the query itself, so a helper can only make things faster.
"""

import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import duckdb

from DuckLake import _quote_ident, _quote_lit, build_pg_conninfo, format_rows, resolve_safe_path
from nodes import Node, NodeError, NodeStore, check_url

logger = logging.getLogger("ducklake.helpers")

LAKE_TOKEN_PREFIX = "dlk_"
MAX_AT_ONCE = 2  # each waiting query holds a thread of the owner, which the helper's file requests need too
QUERY_SECONDS = 90
# These describe the server that runs them, so their answers would be the helper's own
_ABOUT_THE_SERVER = re.compile(r"\b(?:duckdb_\w+|pragma_\w+|current_setting|getvariable|glob|read_\w+|which_secret|version)\b\"?\s*\(", re.IGNORECASE)


def _tables(conn, sql: str) -> Optional[List[List[str]]]:
    """The tables a SELECT names, as [catalog, schema, table] without the parts it leaves out, or None if unclear."""
    tree = json.loads(conn.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]).fetchone()[0])
    if tree.get("error"):
        return None
    tables, own = [], set()

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "BASE_TABLE":
                tables.append([p for p in (node.get("catalog_name"), node.get("schema_name"), node["table_name"]) if p])
            for entry in (node.get("cte_map") or {}).get("map", []):
                own.add(entry["key"])  # WITH name AS (...)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(tree)
    return [t for t in tables if not (len(t) == 1 and t[0] in own)]


def _empty_folder(path: Path) -> Path:
    shutil.rmtree(path, ignore_errors=True)  # from before the server was restarted
    path.mkdir(mode=0o700)
    return path


class LakeShare:
    """The owner's side: copies of its catalogs, and the key with which helpers read them and the lake files."""

    def __init__(self, engine):
        self.engine = engine
        self.token = LAKE_TOKEN_PREFIX + secrets.token_urlsafe(32)  # a new one each time the server starts
        self.readers: Set[str] = set()  # addresses of the helpers in use
        self._copies: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self.folder = _empty_folder(engine.staging_dir / "lake_share")

    def may_read(self, token: str, ip: str) -> bool:
        return hmac.compare_digest(token.encode("utf-8", "replace"), self.token.encode()) and ip in self.readers

    def sources(self) -> List[Dict[str, Any]]:
        """The lakes on this server's own drives."""
        return [s for s in self.engine.ducklake_sources if "://" not in s["data_path"]]

    def source(self, source_id: str) -> Optional[Dict[str, Any]]:
        return next((s for s in self.sources() if s["id"] == source_id), None)

    def _meta(self, source: Dict[str, Any]) -> str:
        schema = source["meta_schema"] if self._in_postgres(source) else "main"
        return f"{_quote_ident('__ducklake_metadata_' + source['id'])}.{_quote_ident(schema)}"

    @staticmethod
    def _in_postgres(source: Dict[str, Any]) -> bool:
        return not source.get("catalog_uri") or str(source["catalog_uri"]).startswith("ducklake:postgres:")

    def version(self, source: Dict[str, Any], conn=None, meta: Optional[str] = None) -> str:
        """Changes with every change to the lake, also when only files were joined or versions deleted."""
        meta = meta or self._meta(source)
        row = (conn or self.engine._get_conn()).execute(
            f"SELECT (SELECT max(snapshot_id) FROM {meta}.ducklake_snapshot), (SELECT count(*) FROM {meta}.ducklake_snapshot), "
            f"(SELECT count(*) FROM {meta}.ducklake_data_file), (SELECT max(data_file_id) FROM {meta}.ducklake_data_file)").fetchone()
        return "-".join(str(v if v is not None else 0) for v in row)

    def current(self) -> Optional[Dict[str, Dict[str, Any]]]:
        """The copies of all catalogs, if all of them are up to date."""
        with self._lock:
            copies = dict(self._copies)
        for source in self.sources():
            copy = copies.get(source["id"])
            if not copy or copy["version"] != self.version(source):
                return None
        return copies

    def refresh(self) -> Dict[str, Dict[str, Any]]:
        """Makes the copies that are missing or out of date."""
        for source in self.sources():
            with self._lock:
                old = self._copies.get(source["id"])
            if old and old["version"] == self.version(source):
                continue
            new = self._copy(source)
            with self._lock:
                old, self._copies[source["id"]] = self._copies.get(source["id"]), new
            if old and old["path"] != new["path"]:
                os.remove(old["path"])  # a helper that is reading it keeps it open
        with self._lock:
            return dict(self._copies)

    def _attach_catalog(self, conn, source: Dict[str, Any]) -> str:
        """Opens a lake's PostgreSQL catalog read-only as `pg`, and returns its schema there."""
        uri = source.get("catalog_uri")
        info = str(uri).removeprefix("ducklake:postgres:") if uri else build_pg_conninfo(self.engine.config)
        conn.execute("LOAD postgres;")
        conn.execute(f"ATTACH {_quote_lit(info)} AS pg (TYPE postgres, SCHEMA {_quote_lit(source['meta_schema'])}, READ_ONLY);")
        return source["meta_schema"]

    def _copy(self, source: Dict[str, Any]) -> Dict[str, Any]:
        """
        Copies a catalog to a DuckDB file that DuckLake can open. PostgreSQL has no equivalent for many
        types, so DuckLake keeps small recent changes there as text or bytes: those get their types back.
        """
        fd, path = tempfile.mkstemp(prefix=f"{source['id']}_", suffix=".ducklake", dir=self.folder)
        os.close(fd)
        os.remove(path)  # DuckDB wants to create it
        lake = self.engine._get_conn()
        conn = duckdb.connect()
        try:
            conn.execute("SET memory_limit='512MB'; SET threads=2;")
            schema = self._attach_catalog(conn, source)
            conn.execute(f"ATTACH {_quote_lit(path)} AS copy;")
            conn.execute("BEGIN;")  # one state of the catalog, even if it changes meanwhile
            meta = f"pg.{_quote_ident(schema)}"
            version = self.version(source, conn, meta)
            tables = {row[0]: (row[1], row[2]) for row in conn.execute(
                f"SELECT t.table_id, s.schema_name, t.table_name FROM {meta}.ducklake_table t JOIN {meta}.ducklake_schema s USING (schema_id) "
                "WHERE t.end_snapshot IS NULL AND s.end_snapshot IS NULL").fetchall()}
            names = [r[0] for r in conn.execute(
                "SELECT table_name FROM duckdb_tables() WHERE database_name = 'pg' AND schema_name = ?", [schema]).fetchall()]
            for name in names:
                columns = [(r[0], str(r[1])) for r in conn.execute(f"DESCRIBE {meta}.{_quote_ident(name)}").fetchall()]
                wanted: Dict[str, str] = {}
                inlined = re.fullmatch(r"ducklake_inlined_data_(\d+)_\d+", name)
                if inlined:
                    table = tables.get(int(inlined[1]))
                    if not table:
                        continue  # of a dropped table
                    fq = ".".join(_quote_ident(p) for p in (source["id"], *table))
                    wanted = {r[0]: str(r[1]) for r in lake.execute(f"DESCRIBE {fq}").fetchall()}
                select = []
                for column, kind in columns:
                    value, target = _quote_ident(column), wanted.get(column)
                    if target and target != kind:
                        value = f"CAST({f'decode({value})' if kind == 'BLOB' else value} AS {target}) AS {value}"
                    select.append(value)
                conn.execute(f"CREATE TABLE copy.main.{_quote_ident(name)} AS SELECT {', '.join(select)} FROM {meta}.{_quote_ident(name)};")
            sizes = {tuple(r[:2]): int(r[2]) for r in conn.execute(
                f"SELECT s.schema_name, t.table_name, coalesce(sum(f.file_size_bytes), 0) FROM {meta}.ducklake_table t "
                f"JOIN {meta}.ducklake_schema s USING (schema_id) LEFT JOIN {meta}.ducklake_data_file f "
                "ON f.table_id = t.table_id AND f.end_snapshot IS NULL "
                "WHERE t.end_snapshot IS NULL AND s.end_snapshot IS NULL GROUP BY ALL").fetchall()}
            conn.execute("COMMIT;")
            conn.execute("DETACH copy;")
        except BaseException:
            conn.close()
            for leftover in (path, f"{path}.wal"):
                if os.path.exists(leftover):
                    os.remove(leftover)
            raise
        conn.close()
        return {"version": version, "path": path, "sizes": sizes}

    def copy_path(self, source_id: str, version: str) -> Optional[str]:
        with self._lock:
            copy = self._copies.get(source_id)
        return copy["path"] if copy and copy["version"] == version else None

    def file_path(self, source_id: str, name: str) -> Optional[Path]:
        source = self.source(source_id)
        path = resolve_safe_path(Path(source["data_path"]), name, allow_mounted_symlinks=False) if source else None
        return path if path and path.is_file() else None


class HelperPool:
    """The owner's side: decides which queries go to a helper, and sends them."""

    def __init__(self, engine, store: NodeStore, share: LakeShare, port):
        self.engine, self.store, self.share, self.port = engine, store, share, port
        self._slots = threading.BoundedSemaphore(MAX_AT_ONCE)
        self._checked = 0.0
        self._resting: Dict[int, float] = {}  # helpers that failed, and until when they are left alone
        self._refreshing = threading.Lock()
        self._refresh_after = 0.0  # when copying the catalog may be tried again

    def _refresh_in_background(self):
        def work():
            try:
                self.share.refresh()
            except Exception as e:
                self._refresh_after = time.monotonic() + 300
                logger.warning(f"The catalog could not be copied for the helpers: {e}")
            finally:
                self._refreshing.release()
        if time.monotonic() >= self._refresh_after and self._refreshing.acquire(blocking=False):
            threading.Thread(target=work, name="lake-share", daemon=True).start()

    def _lake_bytes(self, sql: str, copies, home: str, schema: str) -> Optional[int]:
        """The size of the lake tables that a query reads, or None if it isn't a plain query of only those."""
        conn = self.engine._get_conn()
        statements = conn.extract_statements(sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            return None
        if self.engine._validate_sql_storage_isolation(sql) or _ABOUT_THE_SERVER.search(sql):
            return None
        sizes = {(source.lower(), s.lower(), t.lower()): n for source, copy in copies.items() for (s, t), n in copy["sizes"].items()}
        total = 0
        tables = _tables(conn, sql)
        if not tables:
            return None
        for parts in ([p.lower() for p in t] for t in tables):
            if len(parts) == 1 and parts[0] in {v.lower() for v in self.engine._raw_views}:
                return None  # a Warehouse file, which comes before a table of that name
            options = {1: [(home, schema, *parts)], 2: [(home, *parts), (parts[0], "main", parts[-1])], 3: [tuple(parts)]}.get(len(parts), [])
            found = next((sizes[o] for o in options if o in sizes), None)
            if found is None:
                return None
            total += found
        return total

    def run(self, sql: str, params=None, project_id=None, tier=None, max_rows=None, only_heavy: bool = True) -> Optional[Dict[str, Any]]:
        """The helper's answer, or None if this server should run the query."""
        try:
            helpers = [n for n in self.store.list() if n["helper"] and self._resting.get(n["id"], 0) < time.monotonic()]
            if not helpers:
                return None
            home = self.engine._get_ducklake_source(tier if project_id else None)["id"]
            schema = self.engine._project_to_schema(project_id)[1] if project_id else "main"
            copies = self.share._copies
            size = self._lake_bytes(sql, copies, home, schema) if copies else None
            least = float(self.engine.config.get("ducklake", {}).get("helper_min_mb", 20)) * 1024 ** 2
            if copies and (size is None or (only_heavy and size < least)):
                if time.monotonic() - self._checked > 300:  # this may be about a table that is new, or has grown
                    self._checked = time.monotonic()
                    if self.share.current() is None:
                        self._refresh_in_background()
                return None
            copies = self.share.current()
            if copies is None:
                # Making the copy takes seconds, which would be longer than the query. The next one can use it
                self._refresh_in_background()
                return None
        except Exception as e:
            logger.debug(f"Not sent to a helper: {e}")
            return None
        if not self._slots.acquire(blocking=False):
            return None
        try:
            for helper in helpers:
                try:
                    return self._ask(self.store.connect(helper["id"]), copies, sql, params, home, schema, max_rows)
                except Exception as e:
                    logger.warning(f"Helper {helper['name']} could not run a query, so this server does: {e}")
                    if getattr(e, "node_status", None) not in (422, 503):  # it works, but not for this query, or not now
                        self._resting[helper["id"]] = time.monotonic() + 60
        finally:
            self._slots.release()
        return None

    def check(self, node_id: int):
        """Runs a small query on a node, to see that it can help. Raises NodeError if not."""
        copies = self.share.refresh()
        home = self.engine._get_ducklake_source(None)["id"]
        answer = self._ask(self.store.connect(node_id), copies, f"SELECT count(*) FROM {_quote_ident(home)}.snapshots()", None, home, "main", 1)
        if answer.get("row_count") != 1:
            raise NodeError("The node gave an unexpected answer")
        self._resting.pop(node_id, None)

    def _ask(self, node: Node, copies, sql, params, home, schema, max_rows) -> Dict[str, Any]:
        parts = urllib.parse.urlsplit(node.url)
        with socket.create_connection((parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)), timeout=2) as s:
            ours, theirs = s.getsockname()[0], s.getpeername()[0]
        if not ipaddress.ip_address(theirs.split("%")[0]).is_private:
            raise NodeError("Helpers must be on your own network, because they read the lake over plain http")
        self.share.readers.add(theirs)
        answer = node._json("/helper/query", method="POST", timeout=QUERY_SECONDS + 10, body={
            "owner": f"http://{f'[{ours}]' if ':' in ours else ours}:{self.port()}",
            "token": self.share.token,
            "lakes": {source: copy["version"] for source, copy in copies.items()},
            "query": sql, "params": params, "lake": home, "schema": schema,
            "max_rows": self.engine.row_limit(max_rows),
            "timezone": self.engine._get_conn().execute("SELECT current_setting('TimeZone')").fetchone()[0],
        })
        if answer.get("status") != "success" or not isinstance(answer.get("rows"), list):
            raise NodeError(f"{node.name}: {answer.get('error')}")
        return {**answer, "ran_on": node.name}


class HelperRunner:
    """The helper's side: opens another server's lake and runs a query on it."""

    def __init__(self, engine):
        self.engine = engine
        self._lakes: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(MAX_AT_ONCE)
        self.folder = _empty_folder(engine.staging_dir / "helped_lakes")

    @staticmethod
    def check_owner(owner: Any, client_ip: str) -> str:
        """The owner's address. It must be where the request came from, so nobody can point this server elsewhere."""
        url = check_url(owner)
        if urllib.parse.urlsplit(url).hostname != client_ip:
            raise NodeError("The lake must be on the server that asks", 403)
        return url

    def run(self, owner: str, body: Dict[str, Any]) -> Dict[str, Any]:
        sql, lakes, token = body.get("query"), body.get("lakes"), body.get("token")
        params, max_rows, home, schema = body.get("params"), body.get("max_rows"), body.get("lake"), body.get("schema")
        if not (isinstance(sql, str) and isinstance(lakes, dict) and lakes and isinstance(token, str) and token.startswith(LAKE_TOKEN_PREFIX)
                and home in lakes and isinstance(schema, str) and isinstance(max_rows, int) and 0 < max_rows <= 1_000_000
                and (params is None or isinstance(params, list))
                and all(re.fullmatch(r"[A-Za-z0-9_]{1,64}", k) and re.fullmatch(r"[0-9-]{1,80}", str(v)) for k, v in lakes.items())):
            raise NodeError("Incomplete helper request", 400)
        statements = duckdb.extract_statements(sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT or self.engine._validate_sql_storage_isolation(sql):
            raise NodeError("Helpers only run single SELECT queries", 422)
        if not self._slots.acquire(blocking=False):
            raise NodeError("This helper is busy", 503)
        timer = None
        try:
            started = time.time()
            conn = self._open(owner, lakes, token).cursor()
            try:
                timer = threading.Timer(QUERY_SECONDS, conn.interrupt)
                timer.daemon = True
                timer.start()
                conn.execute(f"SET TimeZone = {_quote_lit(str(body.get('timezone') or 'UTC'))};")
                conn.execute(f"USE {_quote_ident(home)}.{_quote_ident(schema)};")
                result = conn.execute(sql, params) if params else conn.execute(sql)
                columns = [d[0] for d in result.description]
                types = [str(d[1]) for d in result.description]
                rows = result.fetchmany(max_rows + 1)
            except duckdb.Error as e:
                raise NodeError(str(e)[:1000], 422)
            finally:
                timer and timer.cancel()
                conn.close()
            return {
                "status": "success", "columns": columns, "types": types, "rows": format_rows(rows[:max_rows]),
                "row_count": min(len(rows), max_rows), "truncated": len(rows) > max_rows,
                "execution_time_ms": round((time.time() - started) * 1000, 2),
            }
        finally:
            self._slots.release()

    def _open(self, owner: str, lakes: Dict[str, str], token: str) -> duckdb.DuckDBPyConnection:
        """A connection that can read the owner's lake files and nothing else. Kept until the lake changes."""
        wanted = (token, tuple(sorted(lakes.items())))
        with self._lock:
            opened = self._lakes.get(owner)
            if opened and opened["wanted"] == wanted:
                return opened["conn"]
            self._lakes.pop(owner, None)  # queries that still use it keep it open until they end
            folder = Path(tempfile.mkdtemp(dir=self.folder))
            conn = duckdb.connect()
            try:
                limits = self.engine.config.get("ducklake", {})
                conn.execute(f"SET memory_limit={_quote_lit(limits.get('memory_limit', '1GB'))};")
                conn.execute(f"SET threads={int(limits.get('threads', 4))};")
                conn.execute("INSTALL httpfs; LOAD httpfs; LOAD ducklake;")
                files = f"{owner}/lake/files/"
                conn.execute(f"CREATE SECRET lake_owner (TYPE http, BEARER_TOKEN {_quote_lit(token)}, SCOPE {_quote_lit(files)});")
                for lake, version in lakes.items():
                    path = folder / f"{lake}.ducklake"
                    self._download(owner, lake, str(version), token, path)
                    conn.execute(f"ATTACH {_quote_lit(f'ducklake:{path}')} AS {_quote_ident(lake)} "
                                 f"(DATA_PATH {_quote_lit(f'{files}{lake}/')}, OVERRIDE_DATA_PATH true, READ_ONLY);")
                conn.execute("SET allowed_directories = ?;", [[files]])
                conn.execute("SET enable_external_access = false;")
            except BaseException as e:
                conn.close()
                if isinstance(e, duckdb.Error):
                    raise NodeError(f"The lake could not be opened: {str(e)[:500]}")
                raise
            finally:
                shutil.rmtree(folder, ignore_errors=True)  # DuckDB has the files open, so it can still read them
            self._lakes[owner] = {"wanted": wanted, "conn": conn}
            return conn

    @staticmethod
    def _download(owner: str, lake: str, version: str, token: str, path: Path):
        try:
            with Node.for_lake(owner, token)._open(f"/lake/catalog/{lake}", params={"version": version}) as res, open(path, "wb") as out:
                shutil.copyfileobj(res, out, 1024 * 1024)
                if out.tell() != int(res.headers.get("Content-Length") or -1):
                    raise NodeError("The catalog was cut off")
        except NodeError as e:
            if getattr(e, "node_status", None) == 404:
                raise NodeError("The lake has changed meanwhile", 422)
            raise
