#!/usr/bin/env python3
"""
DuckLake.py - Native DuckLake Medallion Engine & Bronze Warehouse Module
=========================================================================
Implements strict DuckLake specification conformity using DuckDB's native
`ducklake` extension attached to PostgreSQL metadata catalogs, alongside a
multi-drive Bronze raw warehouse layer:

  - Bronze Layer (/srv/Warehouse/<project>/<files>):
      Raw, unformatted source files in one or more stores (drives), tracked in
      PostgreSQL schema `warehouse`. A drive linked or mounted inside a store
      (e.g., usb3/) holds <project>/<files> of its own.
  - Silver Layer (/srv/DuckLakeSilver, META_SCHEMA 'ducklake_silver'):
      Native DuckLake catalog storing immutable Parquet files, deletion vectors,
      snapshots, and inlined small-batch rows per project schema.
  - Gold Layer (/srv/DuckLakeGold, META_SCHEMA 'ducklake_gold'):
      Native DuckLake catalog storing curated/aggregated datasets promoted via
      DuckDB SQL from Silver or Bronze.
"""

import decimal
import getpass
import hashlib
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
import threading
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

import duckdb
import pandas as pd
from werkzeug.utils import secure_filename

try:
    import psycopg
except ImportError:  # pragma: no cover - optional when running offline DuckLake-only unit tests
    psycopg = None

try:
    from psycopg_pool import ConnectionPool
except ImportError:  # pragma: no cover
    ConnectionPool = None

logger = logging.getLogger("DuckLake")

_PG_POOLS: Dict[str, Any] = {}
_PG_POOL_LOCK = threading.Lock()
_SCHEMA_INIT_LOCK = threading.Lock()

_MODULE_CONFIG: Dict[str, Any] = {
    "storage": {
        "ducklake_silver_dir": "/srv/DuckLakeSilver",
        "ducklake_gold_dir": "/srv/DuckLakeGold",
        "warehouse_dir": "/srv/Warehouse",
        "db_cache_dir": "/cluster/database",
        "warehouse_sources": [
            {"id": "default", "path": "/srv/Warehouse", "tier": "bronze", "read_only": False}
        ],
        "ducklake_sources": [
            {
                "id": "silver",
                "data_path": "/srv/DuckLakeSilver",
                "meta_schema": "ducklake_silver",
                "tier": "silver",
                "default": True,
                "override_data_path": False,
                "read_only": False,
            },
            {
                "id": "gold",
                "data_path": "/srv/DuckLakeGold",
                "meta_schema": "ducklake_gold",
                "tier": "gold",
                "default": False,
                "override_data_path": False,
                "read_only": False,
            },
        ],
    },
    "postgres": {
        "dbname": "",
        "user": "",
        "host": "",
        "port": 5432,
        "password": "",
        "network_mode": "trusted_network",
        "allowed_cidrs": ["127.0.0.1/32", "::1/128", "10.0.2.0/24"],
        "sslmode": "prefer",
        "sslrootcert": "",
        "sslcert": "",
        "sslkey": "",
        "pgbouncer_pool_mode": "session",
        "connect_timeout": 10,
        "min_connections": 1,
        "max_connections": 5,
    },
    "ducklake": {
        "memory_limit": "1GB",
        "threads": 4,
        "auto_scan_on_startup": True,
        "auto_create_views": True,
        "max_query_rows": 5000,
        "max_query_rows_limit": 100_000,
        "data_inlining_row_limit": 10,
        "expire_older_than_days": 30,
    },
}


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _quote_lit(val: Any) -> str:
    return "'" + str(val).replace("'", "''") + "'"


def _sanitize_ident(name: str, default_prefix: str = "t") -> str:
    clean = re.sub(r"[^a-zA-Z0-9_]", "_", str(name).strip().lower())
    clean = re.sub(r"_+", "_", clean).strip("_")
    if not clean or clean[0].isdigit():
        clean = f"{default_prefix}_{clean}"
    return clean[:63]


def _is_uri(path_str: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", str(path_str or "").strip()))


def normalize_storage_config(config: Optional[Dict[str, Any]] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Normalizes Bronze (warehouse_sources) and Silver/Gold (ducklake_sources) configuration.
    Supports legacy `storage.ducklake_dir` as a fallback for the `silver` tier.
    """
    cfg = config or _MODULE_CONFIG
    storage = cfg.get("storage", {}) or {}

    # 1. Bronze warehouse_sources
    raw_wh = storage.get("warehouse_sources")
    wh_sources: List[Dict[str, Any]] = []
    if isinstance(raw_wh, list) and raw_wh:
        for item in raw_wh:
            if not isinstance(item, dict) or not item.get("path"):
                continue
            sid = _sanitize_ident(item.get("id") or Path(item["path"]).name or "default", "wh")
            wh_sources.append({
                "id": sid,
                "path": str(item["path"]).rstrip("/") or "/",
                "tier": "bronze",
                "read_only": bool(item.get("read_only", False)),
                "require_mount": bool(item.get("require_mount", False)),
            })
    if not wh_sources:
        wh_dir = str(storage.get("warehouse_dir") or "/srv/Warehouse").rstrip("/") or "/"
        wh_sources = [{"id": "default", "path": wh_dir, "tier": "bronze", "read_only": False, "require_mount": False}]
    for project_id, store in project_stores(cfg).items():
        if store not in {w["id"] for w in wh_sources}:
            raise ValueError(f"storage.project_stores: '{project_id}' is set to '{store}', which is not in warehouse_sources")

    # 2. Silver & Gold ducklake_sources. Without a lake, this server only has a Warehouse.
    if (cfg.get("ducklake") or {}).get("enabled", True) is False:
        return wh_sources, []
    raw_dl = storage.get("ducklake_sources")
    dl_sources: List[Dict[str, Any]] = []
    if isinstance(raw_dl, list) and raw_dl:
        for idx, item in enumerate(raw_dl):
            if not isinstance(item, dict) or not item.get("data_path"):
                continue
            sid = _sanitize_ident(item.get("id") or ("silver" if idx == 0 else f"lake_{idx}"), "dl")
            meta_schema = _sanitize_ident(item.get("meta_schema") or f"ducklake_{sid}", "ducklake")
            tier = str(item.get("tier") or ("gold" if "gold" in sid else "silver")).lower()
            dl_sources.append({
                "id": sid,
                "data_path": str(item["data_path"]).rstrip("/") or "/",
                "meta_schema": meta_schema,
                "tier": tier,
                "default": bool(item.get("default", idx == 0)),
                "override_data_path": bool(item.get("override_data_path", False)),
                "read_only": bool(item.get("read_only", False)),
                "catalog_uri": item.get("catalog_uri"),
            })
    if not dl_sources:
        silver_dir = str(storage.get("ducklake_silver_dir") or storage.get("ducklake_dir") or "/srv/DuckLakeSilver").rstrip("/") or "/"
        gold_dir = str(storage.get("ducklake_gold_dir") or "/srv/DuckLakeGold").rstrip("/") or "/"
        dl_sources = [
            {
                "id": "silver",
                "data_path": silver_dir,
                "meta_schema": "ducklake_silver",
                "tier": "silver",
                "default": True,
                "override_data_path": False,
                "read_only": False,
                "catalog_uri": None,
            },
            {
                "id": "gold",
                "data_path": gold_dir,
                "meta_schema": "ducklake_gold",
                "tier": "gold",
                "default": False,
                "override_data_path": False,
                "read_only": False,
                "catalog_uri": None,
            },
        ]

    # Ensure exactly one default DuckLake catalog if none marked
    if dl_sources and not any(s.get("default") for s in dl_sources):
        dl_sources[0]["default"] = True

    return wh_sources, dl_sources


def format_rows(rows: Iterable[Tuple]) -> List[List[Any]]:
    """Query results as values that JSON can hold."""
    def plain(value):
        if hasattr(value, "isoformat"):
            return value.isoformat()
        if isinstance(value, decimal.Decimal):
            return float(value)
        if isinstance(value, (bytes, bytearray)):
            return f"<blob {len(value)} bytes>"
        return value
    return [[plain(value) for value in row] for row in rows]


def _paths_overlap(path_a: str, path_b: str) -> bool:
    """Checks whether two POSIX paths (or resolved targets) overlap or nest."""
    if _is_uri(path_a) or _is_uri(path_b):
        return path_a.rstrip("/") == path_b.rstrip("/")
    candidates_a = {os.path.normpath(os.path.abspath(path_a)), str(Path(path_a).resolve())}
    candidates_b = {os.path.normpath(os.path.abspath(path_b)), str(Path(path_b).resolve())}
    for a in candidates_a:
        for b in candidates_b:
            try:
                common = os.path.commonpath([a, b])
                if common == a or common == b:
                    return True
            except ValueError:
                continue
    return False


def validate_storage_sources(
    warehouse_sources: List[Dict[str, Any]],
    ducklake_sources: List[Dict[str, Any]],
) -> None:
    """
    Validates strict isolation between Bronze warehouse directories and DuckLake DATA_PATHs,
    as well as uniqueness of DuckLake META_SCHEMA and DATA_PATH entries.
    """
    seen_schemas = set()
    seen_ids = set()
    app_dir = Path(__file__).resolve().parent
    for i, wh in enumerate(warehouse_sources):
        if wh["id"] in seen_ids:
            raise ValueError(f"Duplicate warehouse source id '{wh['id']}'")
        seen_ids.add(wh["id"])
        if app_dir.is_relative_to(Path(wh["path"]).resolve()):
            raise ValueError(f"Warehouse path '{wh['path']}' contains this application, with its configuration and keys")
        for other in warehouse_sources[i + 1 :]:
            if _paths_overlap(wh["path"], other["path"]):
                raise ValueError(f"Warehouse sources '{wh['id']}' and '{other['id']}' overlap ({wh['path']}, {other['path']})")

    for dl in ducklake_sources:
        sid = dl["id"]
        ms = dl["meta_schema"]
        if sid in seen_ids:
            raise ValueError(f"Duplicate ducklake source id '{sid}'")
        if ms in seen_schemas:
            raise ValueError(f"Duplicate ducklake META_SCHEMA '{ms}'")
        seen_ids.add(sid)
        seen_schemas.add(ms)

    # Check DuckLake sources against each other so Silver and Gold do not nest
    for i, dl_a in enumerate(ducklake_sources):
        for dl_b in ducklake_sources[i + 1 :]:
            if _paths_overlap(dl_a["data_path"], dl_b["data_path"]):
                raise ValueError(
                    f"DuckLake DATA_PATH overlap between '{dl_a['id']}' ({dl_a['data_path']}) "
                    f"and '{dl_b['id']}' ({dl_b['data_path']})"
                )

    # Check every Bronze warehouse root (and any immediate mounted/symlinked subdir) against DuckLake DATA_PATHs
    for wh in warehouse_sources:
        wh_path = wh["path"]
        wh_check_paths = [wh_path]
        wh_p = Path(wh_path)
        if wh_p.is_dir():
            try:
                for child in wh_p.iterdir():
                    if child.is_dir():
                        wh_check_paths.append(str(child.resolve()))
            except OSError:
                pass
        for dl in ducklake_sources:
            for wp in wh_check_paths:
                if _paths_overlap(wp, dl["data_path"]):
                    raise ValueError(
                        f"Storage path isolation violation: Bronze warehouse path '{wp}' "
                        f"overlaps DuckLake DATA_PATH '{dl['data_path']}' ({dl['id']})"
                    )


def set_config(config: Dict[str, Any]):
    """Updates the module-level configuration dictionary and resets PG pool cache if needed."""
    global _MODULE_CONFIG
    _MODULE_CONFIG.update(config)


def pg_user_name(config: Dict[str, Any]) -> str:
    """postgres.user, or the account running this process (the PostgreSQL default)."""
    return str((config.get("postgres") or {}).get("user") or "").strip() or getpass.getuser()


def pg_database_name(config: Dict[str, Any]) -> str:
    """postgres.dbname, or the same name as the user (the PostgreSQL default)."""
    return str((config.get("postgres") or {}).get("dbname") or "").strip() or pg_user_name(config)


def build_pg_conninfo(config: Optional[Dict[str, Any]] = None) -> str:
    """
    Constructs a libpq connection string respecting PostgreSQL network_mode:
      - 'local': Unix socket (empty host) or loopback without requiring remote TLS
      - 'trusted_network': TCP on trusted LAN/bridge CIDR (default sslmode=prefer before certs)
      - 'mtls': Enforces sslmode=verify-full or verify-ca with sslrootcert/sslcert/sslkey
    """
    cfg = config or _MODULE_CONFIG
    pg = cfg.get("postgres", {}) or {}
    mode = str(pg.get("network_mode") or "trusted_network").strip().lower()
    if mode not in {"local", "trusted_network", "mtls"}:
        raise ValueError(f"Unsupported postgres.network_mode '{mode}'. Use local, trusted_network, or mtls.")

    parts = [
        f"dbname={pg_database_name(cfg)}",
        f"user={pg_user_name(cfg)}",
        f"connect_timeout={int(pg.get('connect_timeout', 10))}",
    ]

    host = str(pg.get("host") or "").strip()
    if host:
        parts.append(f"host={host}")
        parts.append(f"port={int(pg.get('port', 5432))}")
    elif mode != "mtls":
        port = int(pg.get("port", 5432))
        run_sock_dir = Path("/var/run/postgresql")
        if run_sock_dir.is_dir() and (run_sock_dir / f".s.PGSQL.{port}").exists():
            parts.append(f"host={run_sock_dir}")
            parts.append(f"port={port}")
    if pg.get("password"):
        parts.append(f"password={pg['password']}")

    default_ssl = "verify-full" if mode == "mtls" else "prefer"
    sslmode = str(pg.get("sslmode") or default_ssl).strip().lower()

    if mode == "mtls":
        if sslmode not in {"verify-full", "verify-ca"}:
            raise ValueError(
                f"PostgreSQL network_mode='mtls' requires sslmode='verify-full' or 'verify-ca', got '{sslmode}'"
            )
        if not host:
            # Default TCP loopback when mTLS is explicitly requested so cert verification engages
            parts.append("host=127.0.0.1")
            parts.append(f"port={int(pg.get('port', 5432))}")
        parts.append(f"sslmode={sslmode}")
        for key, default_fname in (
            ("sslrootcert", "root.crt"),
            ("sslcert", "postgresql.crt"),
            ("sslkey", "postgresql.key"),
        ):
            val = str(pg.get(key) or "").strip() or str(Path.home() / ".postgresql" / default_fname)
            if os.path.exists(val):
                parts.append(f"{key}={val}")
    elif host and sslmode:
        parts.append(f"sslmode={sslmode}")
        for key in ("sslrootcert", "sslcert", "sslkey"):
            val = str(pg.get(key) or "").strip()
            if val and os.path.exists(val):
                parts.append(f"{key}={val}")

    return " ".join(parts)


def close_pg_pool():
    """Closes any cached psycopg connection pools."""
    with _PG_POOL_LOCK:
        for pool in _PG_POOLS.values():
            try:
                pool.close()
            except Exception:
                pass
        _PG_POOLS.clear()


@contextmanager
def get_pg_connection(config: Optional[Dict[str, Any]] = None):
    """
    Context manager returning a PostgreSQL connection from psycopg_pool (when available)
    or a direct psycopg.connect() connection using build_pg_conninfo().
    """
    if psycopg is None:
        raise RuntimeError("PostgreSQL driver 'psycopg' is not installed in this Python environment.")

    cfg = config or _MODULE_CONFIG
    pg = cfg.get("postgres", {}) or {}
    conninfo = build_pg_conninfo(cfg)

    if ConnectionPool is not None:
        pool_key = f"{conninfo}|{pg.get('min_connections', 1)}|{pg.get('max_connections', 5)}"
        with _PG_POOL_LOCK:
            pool = _PG_POOLS.get(pool_key)
            if pool is None:
                min_size = max(1, int(pg.get("min_connections", 1)))
                max_size = max(min_size, int(pg.get("max_connections", 5)))
                pool = ConnectionPool(conninfo=conninfo, min_size=min_size, max_size=max_size, open=True)
                _PG_POOLS[pool_key] = pool
        with pool.connection() as conn:
            yield conn
    else:
        with psycopg.connect(conninfo) as conn:
            yield conn


def resolve_safe_path(
    base_dir: Path,
    target_relative: str,
    allow_mounted_symlinks: bool = True,
) -> Optional[Path]:
    """
    Ensures target_relative remains strictly inside base_dir without '..' traversal.
    When allow_mounted_symlinks=True (used for Bronze /srv/Warehouse/<project>),
    symlinked drive directories (e.g. /srv/Warehouse/cluster or /srv/Warehouse/usb3) are
    permitted provided the lexical path and symlink node itself reside inside base_dir.
    """
    if not target_relative or "\x00" in target_relative:
        return None
    rel_clean = target_relative.strip().lstrip("/")
    if not rel_clean:
        return None

    try:
        base_abs = Path(os.path.normpath(os.path.abspath(str(base_dir))))
        candidate_abs = Path(os.path.normpath(os.path.abspath(str(base_abs / rel_clean))))
        if os.path.commonpath([str(base_abs), str(candidate_abs)]) != str(base_abs):
            return None
        if candidate_abs == base_abs:
            return None

        if not allow_mounted_symlinks:
            resolved_base = base_dir.resolve()
            resolved_target = candidate_abs.resolve()
            if os.path.commonpath([str(resolved_base), str(resolved_target)]) != str(resolved_base):
                return None
            return resolved_target

        return candidate_abs
    except Exception:
        return None


NO_LAKE = "This server only has a Warehouse, no lake (ducklake.enabled is false). Use the server that has the lake."


class StoreError(ValueError):
    """A Warehouse store that is unknown, offline or read-only. `status` is the matching HTTP status."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def project_stores(config: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Which Warehouse store gets a project's new files, as {project_id: store id} (storage.project_stores)."""
    entries = ((config or _MODULE_CONFIG).get("storage") or {}).get("project_stores") or {}
    return {_sanitize_ident(project_id, "p"): _sanitize_ident(store, "wh") for project_id, store in entries.items()}


def _on_system_drive(path: str) -> bool:
    """Whether a path, or the nearest folder above it that exists, is on the drive mounted at /."""
    while not os.path.exists(path) and path != os.path.dirname(path):
        path = os.path.dirname(path)
    return os.stat(path).st_dev == os.stat("/").st_dev


def store_root(store: Dict[str, Any]) -> Path:
    return Path(os.path.abspath(store["path"]))


def store_online(store: Dict[str, Any]) -> bool:
    """
    Whether a Warehouse store can be used now. With require_mount, its folder must be on a drive of its
    own: otherwise the drive isn't mounted, and what is there is only the empty folder it mounts on.
    """
    try:
        return not _is_uri(store["path"]) and os.path.isdir(store["path"]) and not (
            store.get("require_mount") and _on_system_drive(os.path.abspath(store["path"])))
    except OSError:
        return False


def create_store_dir(store: Dict[str, Any]):
    """Creates a store's folder, but never in place of a drive that isn't mounted."""
    if _is_uri(store["path"]) or os.path.isdir(store["path"]):
        return
    if store.get("require_mount") and _on_system_drive(os.path.abspath(store["path"])):
        logger.warning(f"Warehouse store '{store['id']}' is offline: no drive is mounted for {store['path']}")
        return
    os.makedirs(store["path"], exist_ok=True)


def scan_tree(base: str) -> Iterator[Tuple[os.DirEntry, bool]]:
    """
    Everything below a folder, as (entry, is a folder). Follows symlinks, but enters each real folder only
    once, and leaves hidden folders out. The entries come with their type, which saves a lookup per file.
    """
    entered, pending = set(), [base]
    while pending:
        folder = pending.pop()
        try:
            st = os.stat(folder)
            if (st.st_dev, st.st_ino) in entered:
                continue
            entered.add((st.st_dev, st.st_ino))
            with os.scandir(folder) as found:
                entries = list(found)
        except OSError:
            continue
        for entry in entries:
            try:
                is_dir = entry.is_dir()
            except OSError:
                continue
            if is_dir:
                if entry.name.startswith("."):
                    continue
                pending.append(entry.path)
            yield entry, is_dir


PERSONAL_PROJECT = "personal"  # for files that belong to no project


def project_folders() -> Dict[str, str]:
    """Top-level Warehouse folders that belong to one project, as {folder: project_id} (storage.project_folders)."""
    owners: Dict[str, str] = {}
    for project_id, folders in ((_MODULE_CONFIG.get("storage") or {}).get("project_folders") or {}).items():
        for folder in [folders] if isinstance(folders, str) else folders or []:
            if not folder or "/" in folder or folder.startswith("."):
                raise ValueError(f"storage.project_folders: '{folder}' must be the name of a top-level Warehouse folder")
            owners[folder] = _sanitize_ident(project_id, "p")
    return owners


def owned_folders(project_id: str) -> List[str]:
    """The top-level folders that storage.project_folders gives to a project."""
    pid = _sanitize_ident(project_id, "p")
    return sorted(folder for folder, owner in project_folders().items() if owner == pid)


def is_mount(root: Path, folder: str) -> bool:
    """Whether a top-level folder of a store is a drive linked or mounted there, with folders of projects in it."""
    path = os.path.join(root, folder)
    return os.path.islink(path) or os.path.ismount(path)


def place_in_store(root: Path, filename: str) -> Optional[Path]:
    """
    Where to write a path within a store. Projects used to be in default/<project>/ and clients may still
    ask for that: such a file goes to <project>/, unless it is there already, which replaces it.
    """
    path = resolve_safe_path(root, filename)
    if not path or path.is_file():
        return path
    parts = path.relative_to(os.path.abspath(root)).parts
    return Path(os.path.abspath(root), *parts[1:]) if len(parts) >= 3 and parts[0] == "default" else path


def raw_view_reader(rel_path: Path) -> Optional[str]:
    """
    The DuckDB function for a data file that gets an automatic raw_* view. Files in a project's own
    top-level folder don't: those hold whatever the app stores, such as attachments from strangers.
    """
    reader = _RAW_VIEW_READERS.get(rel_path.suffix.lower())
    return reader if reader and not (len(rel_path.parts) >= 2 and rel_path.parts[0] in project_folders()) else None


def parse_warehouse_rel_path(rel_path: Path, root: Optional[Path] = None) -> Tuple[str, str, str]:
    """
    Parses a path within a Bronze store into (warehouse_mount, project_id, category):
      - app/a/file.csv             -> ('default', 'app', 'app')
      - Folder/a/file.csv          -> ('default', 'app', 'Folder/a') if storage.project_folders gives Folder to app
      - usb3/tvshows/ep.csv        -> ('usb3', 'tvshows', 'usb3/tvshows') if usb3 is a drive linked or mounted in root
      - default/app/file.csv       -> ('default', 'app', 'default/app'), where projects used to be
      - file.csv                   -> ('default', 'default', 'default/general')
    """
    parts = rel_path.parts
    if len(parts) < 2:
        return "default", "default", "default/general"
    owner = project_folders().get(parts[0])
    if owner:
        return "default", owner, "/".join(parts[:2] if len(parts) >= 3 else parts[:1])
    if len(parts) >= 3 and (parts[0] == "default" or (root and is_mount(root, parts[0]))):
        return _sanitize_ident(parts[0], "wh"), _sanitize_ident(parts[1], "p"), f"{parts[0]}/{parts[1]}"
    return "default", _sanitize_ident(parts[0], "p"), parts[0]


def init_postgres_metadata(config: Optional[Dict[str, Any]] = None):
    """
    Initializes isolated PostgreSQL schemas (`warehouse`, `ai`, `ca`, and DuckLake
    META_SCHEMA namespaces such as `ducklake_silver` / `ducklake_gold`).
    Never creates manual `ducklake_*` system tables; those are created natively by DuckDB.
    """
    cfg = config or _MODULE_CONFIG
    wh_sources, dl_sources = normalize_storage_config(cfg)
    validate_storage_sources(wh_sources, dl_sources)

    with _SCHEMA_INIT_LOCK:
        try:
            with get_pg_connection(cfg) as conn:
                with conn.cursor() as cur:
                    # 1. Isolated operational & metadata schemas
                    cur.execute("CREATE SCHEMA IF NOT EXISTS warehouse;")
                    cur.execute("CREATE SCHEMA IF NOT EXISTS ai;")
                    cur.execute("CREATE SCHEMA IF NOT EXISTS ca;")
                    for dl in dl_sources:
                        cur.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_ident(dl['meta_schema'])};")

                    # 2. Bronze Warehouse Source & Mount Registry
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS warehouse.sources (
                            source_id VARCHAR(64) PRIMARY KEY,
                            source_type VARCHAR(16) NOT NULL,
                            tier VARCHAR(16) NOT NULL,
                            root_path TEXT NOT NULL,
                            meta_schema VARCHAR(64) DEFAULT '',
                            read_only BOOLEAN DEFAULT FALSE,
                            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                        );
                    """)

                    # 3. Projects Registry
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS warehouse.projects (
                            project_id VARCHAR(64) PRIMARY KEY,
                            display_name VARCHAR(128) NOT NULL,
                            description TEXT DEFAULT '',
                            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                        );
                    """)
                    cur.execute("""
                        INSERT INTO warehouse.projects (project_id, display_name, description)
                        VALUES ('default', 'Default Lake', 'Root schema (main) for standalone tables and general raw warehouse files'),
                               ('personal', 'Personal', 'Files that belong to no project')
                        ON CONFLICT (project_id) DO NOTHING;
                    """)

                    # 4. Bronze Raw Warehouse Inventory
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS warehouse.raw_files (
                            file_path TEXT PRIMARY KEY,
                            source_id VARCHAR(64) DEFAULT 'default',
                            warehouse_mount VARCHAR(64) DEFAULT 'default',
                            project_id VARCHAR(64) DEFAULT 'default',
                            file_name VARCHAR(255) NOT NULL,
                            relative_path TEXT,
                            category VARCHAR(128) DEFAULT 'default/general',
                            file_format VARCHAR(32) NOT NULL,
                            file_size_bytes BIGINT DEFAULT 0,
                            status VARCHAR(32) DEFAULT 'raw',
                            schema_info JSONB DEFAULT '[]'::jsonb,
                            row_count BIGINT,
                            detected_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                            last_scanned TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                        );
                        CREATE INDEX IF NOT EXISTS idx_wh_raw_files_category ON warehouse.raw_files(category);
                        CREATE INDEX IF NOT EXISTS idx_wh_raw_files_format ON warehouse.raw_files(file_format);
                        CREATE INDEX IF NOT EXISTS idx_wh_raw_files_project ON warehouse.raw_files(project_id);
                        CREATE INDEX IF NOT EXISTS idx_wh_raw_files_mount ON warehouse.raw_files(warehouse_mount);
                    """)

                    # 5. Analytical Query Telemetry
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS warehouse.query_history (
                            id BIGSERIAL PRIMARY KEY,
                            query_text TEXT NOT NULL,
                            client_ip VARCHAR(64),
                            execution_time_ms DOUBLE PRECISION,
                            row_count BIGINT,
                            status VARCHAR(32),
                            error_message TEXT,
                            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                        );
                    """)

                    # 6. AI Registry & Chat Logs (isolated in `ai` schema)
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS ai.models (
                            id VARCHAR(255) PRIMARY KEY,
                            owned_by VARCHAR(128),
                            directory_path TEXT NOT NULL,
                            variant_name VARCHAR(128),
                            model_type VARCHAR(64),
                            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                        );
                    """)
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS ai.chat_logs (
                            id BIGSERIAL PRIMARY KEY,
                            model_id VARCHAR(255),
                            role VARCHAR(32),
                            content TEXT,
                            client_ip VARCHAR(64),
                            prompt_tokens INTEGER DEFAULT 0,
                            completion_tokens INTEGER DEFAULT 0,
                            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                        );
                    """)

                    # 7. Sync configured Bronze & DuckLake sources into warehouse.sources
                    for wh in wh_sources:
                        cur.execute("""
                            INSERT INTO warehouse.sources (source_id, source_type, tier, root_path, meta_schema, read_only, updated_at)
                            VALUES (%s, 'warehouse', 'bronze', %s, '', %s, CURRENT_TIMESTAMP)
                            ON CONFLICT (source_id) DO UPDATE SET
                                root_path = EXCLUDED.root_path,
                                read_only = EXCLUDED.read_only,
                                updated_at = CURRENT_TIMESTAMP;
                        """, (wh["id"], wh["path"], wh["read_only"]))

                    for dl in dl_sources:
                        cur.execute("""
                            INSERT INTO warehouse.sources (source_id, source_type, tier, root_path, meta_schema, read_only, updated_at)
                            VALUES (%s, 'ducklake', %s, %s, %s, %s, CURRENT_TIMESTAMP)
                            ON CONFLICT (source_id) DO UPDATE SET
                                tier = EXCLUDED.tier,
                                root_path = EXCLUDED.root_path,
                                meta_schema = EXCLUDED.meta_schema,
                                read_only = EXCLUDED.read_only,
                                updated_at = CURRENT_TIMESTAMP;
                        """, (dl["id"], dl["tier"], dl["data_path"], dl["meta_schema"], dl["read_only"]))

                    conn.commit()
                    logger.info("PostgreSQL isolated schemas (warehouse, ai, ca, ducklake_*) verified successfully.")
        except Exception as e:
            logger.error(f"Failed to initialize PostgreSQL schemas: {e}")


def cleanup_legacy_public_ducklake_tables(config: Optional[Dict[str, Any]] = None) -> List[str]:
    """
    Removes legacy hand-rolled tables/views from `public` so no non-conforming `ducklake_*`
    or `ai_*` objects remain in `public`. Returns list of dropped objects.
    """
    legacy_views = ["models", "chat_logs"]
    legacy_tables = [
        "ducklake_projects",
        "ducklake_tables",
        "ducklake_raw_files",
        "ducklake_queries",
        "ducklake_options",
        "ducklake_inlined_data",
        "ducklake_file_column_stats",
        "ducklake_table_stats",
        "ducklake_tag",
        "ducklake_column_tag",
        "ducklake_data_file",
        "ducklake_column",
        "ducklake_table",
        "ducklake_snapshot_changes",
        "ducklake_snapshot",
        "ai_models",
        "ai_chat_logs",
        "cert_distribution_tokens",
        "cert_distribution_logs",
        "enrolled_apps",
        "local_ca_install_tokens",
        "local_ca_certs",
    ]
    dropped: List[str] = []
    with get_pg_connection(config) as conn:
        with conn.cursor() as cur:
            for v in legacy_views:
                cur.execute(f"DROP VIEW IF EXISTS public.{_quote_ident(v)} CASCADE;")
                dropped.append(f"VIEW public.{v}")
            for t in legacy_tables:
                cur.execute(f"DROP TABLE IF EXISTS public.{_quote_ident(t)} CASCADE;")
                dropped.append(f"TABLE public.{t}")
        conn.commit()
    return dropped


_PASSTHROUGH_SQL_RE = re.compile(
    r"postgres_(?:query|execute)|__ducklake_metadata|json_execute_serialized_sql"
    r"|(?<!\w)\"?query\"?\s*\(",
    re.IGNORECASE,
)


# Bronze formats that are also exposed as SQL views
_READ_STATEMENTS = {duckdb.StatementType.SELECT, duckdb.StatementType.EXPLAIN}
_RAW_VIEW_READERS = {
    ".csv": "read_csv_auto", ".tsv": "read_csv_auto",
    ".json": "read_json_auto", ".jsonl": "read_json_auto",
}


class DuckLakeEngine:
    """
    Core Native DuckLake Medallion Engine.
    Uses DuckDB's official `ducklake` extension attached to isolated PostgreSQL
    META_SCHEMA catalogs (`ducklake_silver`, `ducklake_gold`) and scans multi-drive
    Bronze `/srv/Warehouse/<project>` storage.
    """

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        set_config(config)
        self.warehouse_sources, self.ducklake_sources = normalize_storage_config(config)
        validate_storage_sources(self.warehouse_sources, self.ducklake_sources)

        self.warehouse_dir = Path(self.warehouse_sources[0]["path"])  # the default store
        for i, wh in enumerate(self.warehouse_sources):
            try:
                create_store_dir(wh)
            except OSError as e:
                if i == 0:
                    raise
                logger.warning(f"Warehouse store '{wh['id']}' is offline: {e}")

        default_silver = next((d for d in self.ducklake_sources if d.get("default")), next(iter(self.ducklake_sources), None))
        gold_src = next((d for d in self.ducklake_sources if d["tier"] == "gold"), None)
        # None on a server without a lake
        self.silver_dir = Path(default_silver["data_path"]) if default_silver else None
        self.gold_dir = Path(gold_src["data_path"]) if gold_src else Path("/srv/DuckLakeGold") if default_silver else None
        self.ducklake_dir = self.silver_dir  # legacy attribute alias

        for dl in self.ducklake_sources:
            if not _is_uri(dl["data_path"]):
                Path(dl["data_path"]).mkdir(parents=True, exist_ok=True)

        self._root_conn: Optional[duckdb.DuckDBPyConnection] = None
        self._conn_epoch: int = 0
        self._thread_local = threading.local()
        self._init_lock = threading.RLock()
        self._write_lock = threading.Lock()
        # Data files with an automatic view: {path: (view name, name without its folder, (SQL source, mtime))}
        self._raw_files: Dict[str, Tuple[str, str, Tuple[str, int]]] = {}
        self._raw_views: Dict[str, Tuple[str, int]] = {}
        self._scan_lock = threading.RLock()  # held while the catalog of data files is being changed
        self._scan_state_lock = threading.Lock()
        self.scan_status: Dict[str, Any] = {"running": False}
        self._sandbox_paths: Optional[Tuple[List[str], List[str]]] = None
        self.staging_dir = self._init_staging_dir()

        if self.config.get("ducklake", {}).get("auto_scan_on_startup", True):
            self.start_scan(reason="startup")  # meanwhile PostgreSQL has what earlier scans found

    def get_pg_connection(self):
        """Returns a context-managed PostgreSQL connection."""
        return get_pg_connection(self.config)

    @staticmethod
    def sanitize_table_name(name: str) -> str:
        return _sanitize_ident(name, "t")

    @staticmethod
    def _project_to_schema(project_id: Optional[str]) -> Tuple[str, str]:
        """Maps project_id ('default' -> 'main') to (project_id, ducklake_schema_name)."""
        if not project_id or str(project_id).strip().lower() in {"", "default", "main"}:
            return "default", "main"
        pid = _sanitize_ident(project_id, "p")
        return pid, pid

    def _get_ducklake_source(self, tier_or_id: Optional[str] = None) -> Dict[str, Any]:
        if not self.ducklake_sources:
            raise StoreError(NO_LAKE, 409)
        target = (tier_or_id or "").strip().lower()
        if target:
            for dl in self.ducklake_sources:
                if dl["id"] == target or dl["tier"] == target:
                    return dl
        return next((d for d in self.ducklake_sources if d.get("default")), self.ducklake_sources[0])

    def _is_catalog_initialized(self, dl_source: Dict[str, Any]) -> bool:
        """
        Checks whether ducklake_metadata already exists for this source.
        When initialized, ATTACH omits DATA_PATH so DuckLake loads it from PostgreSQL.
        """
        uri = dl_source.get("catalog_uri")
        if uri and not str(uri).startswith("ducklake:postgres:"):
            meta_file = str(uri).removeprefix("ducklake:")
            return os.path.exists(meta_file) and os.path.getsize(meta_file) > 0

        try:
            with self.get_pg_connection() as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT 1 FROM information_schema.tables
                        WHERE table_schema = %s AND table_name = 'ducklake_metadata';
                        """,
                        (dl_source["meta_schema"],),
                    )
                    return cur.fetchone() is not None
        except Exception:
            return False

    def _build_attach_sql(self, dl_source: Dict[str, Any]) -> str:
        alias = _quote_ident(dl_source["id"])
        meta_schema = dl_source["meta_schema"]
        uri = dl_source.get("catalog_uri")
        is_pg = not uri or str(uri).startswith("ducklake:postgres:")
        if not uri:
            uri = f"ducklake:postgres:{build_pg_conninfo(self.config)}"

        initialized = self._is_catalog_initialized(dl_source)
        opts: List[str] = []

        if not initialized:
            opts.append(f"DATA_PATH {_quote_lit(dl_source['data_path'])}")
        elif dl_source.get("override_data_path"):
            opts.append(f"DATA_PATH {_quote_lit(dl_source['data_path'])}")
            opts.append("OVERRIDE_DATA_PATH true")

        if is_pg:
            opts.append(f"META_SCHEMA {_quote_lit(meta_schema)}")
        if dl_source.get("read_only"):
            opts.append("READ_ONLY")

        opt_clause = f" ({', '.join(opts)})" if opts else ""
        return f"ATTACH {_quote_lit(uri)} AS {alias}{opt_clause};"

    def _configure_connection(self, conn: duckdb.DuckDBPyConnection):
        mem_limit = self.config.get("ducklake", {}).get("memory_limit", "1GB")
        threads = int(self.config.get("ducklake", {}).get("threads", 4))
        conn.execute(f"PRAGMA memory_limit={_quote_lit(mem_limit)};")
        conn.execute(f"PRAGMA threads={threads};")
        if not self.ducklake_sources:
            return
        conn.execute("LOAD ducklake;")

        # Load postgres extension only when needed by postgres-backed DuckLake sources
        needs_pg = any(
            not dl.get("catalog_uri") or str(dl.get("catalog_uri", "")).startswith("ducklake:postgres:")
            for dl in self.ducklake_sources
        )
        if needs_pg:
            conn.execute("LOAD postgres;")

        inlining_limit = int(self.config.get("ducklake", {}).get("data_inlining_row_limit", 10))
        with self._init_lock:
            for dl in self.ducklake_sources:
                if not _is_uri(dl["data_path"]):
                    Path(dl["data_path"]).mkdir(parents=True, exist_ok=True)
                attach_sql = self._build_attach_sql(dl)
                conn.execute(attach_sql)
                try:
                    conn.execute(
                        f"CALL {_quote_ident(dl['id'])}.set_option('data_inlining_row_limit', {inlining_limit});"
                    )
                except Exception:
                    pass

        default_src = self._get_ducklake_source(None)
        conn.execute(f"USE {_quote_ident(default_src['id'])};")

    def _init_staging_dir(self) -> Path:
        """
        Private staging area for uploads and exports. It sits outside the lakes and
        warehouse so scans never register half-written files, but inside the paths
        DuckDB is allowed to access.
        """
        cache_dir = self.config.get("storage", {}).get("db_cache_dir")
        if cache_dir:
            try:
                staging = (Path(cache_dir) / "staging").resolve()
                staging.mkdir(mode=0o700, parents=True, exist_ok=True)
                if os.access(staging, os.W_OK | os.X_OK):
                    return staging
            except OSError:
                pass
        staging = Path(tempfile.mkdtemp(prefix="ducklake_staging_")).resolve()
        logger.warning(f"db_cache_dir is not writable; staging uploads in {staging}")
        return staging

    def _compute_sandbox_paths(self) -> Tuple[List[str], List[str]]:
        """
        Returns (directories, files) DuckDB may access. DuckDB checks the resolved path,
        so targets of symlinks inside the warehouse (mounted SSD/USB drives) are listed too.
        """
        dirs = {str(self.staging_dir)}
        files = set()
        for path in [w["path"] for w in self.warehouse_sources] + [d["data_path"] for d in self.ducklake_sources]:
            dirs.add(str(path) if _is_uri(path) else str(Path(path).resolve()))

        for wh in self.warehouse_sources:
            if _is_uri(wh["path"]):
                continue
            for entry, is_dir in scan_tree(str(wh["path"])):
                if not entry.is_symlink():
                    continue
                if is_dir:
                    dirs.add(os.path.realpath(entry.path))
                elif not entry.name.startswith(".") and os.path.isfile(entry.path):
                    files.add(os.path.realpath(entry.path))
        return sorted(f"{d.rstrip('/')}/" for d in dirs), sorted(files)

    def _apply_sandbox(self, conn: duckdb.DuckDBPyConnection):
        """
        Restricts DuckDB file access to the lakes, warehouse and staging directories.

        /ducklake/query runs caller-supplied SQL, so without this any client could read or
        write arbitrary files as the service user. Must run after extensions are loaded and
        catalogs attached, because both are blocked afterwards. Errors propagate: the engine
        must not serve SQL unsandboxed unless ducklake.sandbox is explicitly false.
        """
        if not self.config.get("ducklake", {}).get("sandbox", True):
            self._sandbox_paths = None
            logger.warning("DuckDB sandbox disabled (ducklake.sandbox: false): SQL can access the whole filesystem.")
            return
        paths = self._compute_sandbox_paths()
        conn.execute("SET allowed_directories = ?;", [paths[0]])
        conn.execute("SET allowed_paths = ?;", [paths[1]])
        conn.execute("SET enable_external_access = false;")
        self._sandbox_paths = paths
        logger.info(f"DuckDB sandbox enabled; file access limited to {paths[0]}")

    def _refresh_sandbox(self):
        """Reconnects if warehouse symlinks changed, since a live sandbox cannot be widened."""
        if self._root_conn is not None and self._sandbox_paths is not None:
            if self._compute_sandbox_paths() != self._sandbox_paths:
                self._reset_thread_connections()

    def _ensure_root_conn(self) -> duckdb.DuckDBPyConnection:
        with self._init_lock:
            if self._root_conn is None:
                root = duckdb.connect(database=":memory:")
                self._configure_connection(root)
                self._apply_sandbox(root)
                self._root_conn = root
            return self._root_conn

    def _get_conn(self) -> duckdb.DuckDBPyConnection:
        """Returns a thread-local DuckDB cursor backed by a single root DuckLake connection."""
        root = self._ensure_root_conn()
        epoch = self._conn_epoch
        cursor = getattr(self._thread_local, "conn", None)
        cursor_epoch = getattr(self._thread_local, "epoch", -1)
        if cursor is None or cursor_epoch != epoch:
            cursor = root.cursor()
            if self.ducklake_sources:
                cursor.execute(f"USE {_quote_ident(self._get_ducklake_source(None)['id'])};")
            self._thread_local.conn = cursor
            self._thread_local.epoch = epoch
            self._thread_local.views = {}
        self._use_raw_views(cursor)
        return cursor

    def _use_raw_views(self, cursor: duckdb.DuckDBPyConnection):
        """Brings this thread's raw_* views up to date with the last scan, whichever thread ran it."""
        have, want = self._thread_local.views, self._raw_views
        if have is want or not self.config.get("ducklake", {}).get("auto_create_views", True):
            return
        for name in have.keys() - want.keys():
            cursor.execute(f"DROP VIEW IF EXISTS temp.main.{_quote_ident(name)};")
        for name, view in want.items():
            if have.get(name) != view:
                try:
                    cursor.execute(f"CREATE OR REPLACE TEMP VIEW {_quote_ident(name)} AS SELECT * FROM {view[0]};")
                except Exception:
                    pass
        self._thread_local.views = want

    def _reset_thread_connections(self):
        with self._init_lock:
            self._conn_epoch += 1
            cursor = getattr(self._thread_local, "conn", None)
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
                self._thread_local.conn = None
            if self._root_conn is not None:
                try:
                    self._root_conn.close()
                except Exception:
                    pass
                self._root_conn = None

    def _apply_pragmas(self):
        self.warehouse_sources, self.ducklake_sources = normalize_storage_config(self.config)
        validate_storage_sources(self.warehouse_sources, self.ducklake_sources)
        self.warehouse_dir = Path(self.warehouse_sources[0]["path"])
        self._reset_thread_connections()

    def _ensure_project_schema(self, conn: duckdb.DuckDBPyConnection, catalog_id: str, schema_name: str):
        if schema_name != "main":
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_ident(catalog_id)}.{_quote_ident(schema_name)};")

    def _validate_sql_storage_isolation(self, sql_query: str) -> Optional[str]:
        """
        Blocks direct COPY ... TO writes into any managed DuckLake DATA_PATH, and functions
        that would send SQL to PostgreSQL through DuckLake's metadata connection. Those run
        outside DuckDB's file sandbox with the privileges of the PostgreSQL role. Functions
        that execute SQL built at runtime are blocked too, as they would hide such calls.
        """
        if self.config.get("ducklake", {}).get("sandbox", True):
            stripped = re.sub(r"/\*[\s\S]*?\*/|--[^\n]*", " ", sql_query)
            for text in (sql_query, stripped):
                if _PASSTHROUGH_SQL_RE.search(text):
                    return (
                        "PostgreSQL pass-through and dynamic SQL functions are not allowed "
                        "while ducklake.sandbox is enabled."
                    )
        copy_targets = re.findall(r"\bCOPY\b[\s\S]*?\bTO\b\s+(['\"])([^'\"]+)\1", sql_query, flags=re.IGNORECASE)
        for _, target in copy_targets:
            for dl in self.ducklake_sources:
                if _paths_overlap(target, dl["data_path"]):
                    return (
                        f"Direct COPY TO inside DuckLake DATA_PATH '{dl['data_path']}' is forbidden. "
                        f"Use CREATE TABLE / INSERT INTO on catalog '{dl['id']}'."
                    )
        return None

    # ==========================================================================
    # Catalog Options & Snapshots (Native DuckLake Functions)
    # ==========================================================================
    def get_options(self, tier: Optional[str] = None) -> Dict[str, str]:
        dl = self._get_ducklake_source(tier)
        conn = self._get_conn()
        rows = conn.execute(f"SELECT option_name, value FROM {_quote_ident(dl['id'])}.options();").fetchall()
        return {str(r[0]): str(r[1]) for r in rows}

    def get_option(self, option_name: str, default: Any = None, tier: Optional[str] = None) -> Any:
        try:
            opts = self.get_options(tier=tier)
            if option_name in opts:
                return opts[option_name]
        except Exception:
            pass
        return default

    def set_option(self, option_name: str, option_value: Any, tier: Optional[str] = None):
        dl = self._get_ducklake_source(tier)
        conn = self._get_conn()
        val_str = str(option_value)
        if val_str.isdigit():
            val_sql = val_str
        else:
            val_sql = _quote_lit(val_str)
        conn.execute(f"CALL {_quote_ident(dl['id'])}.set_option({_quote_lit(option_name)}, {val_sql});")

    def get_snapshots(self, limit: int = 100, tier: Optional[str] = None) -> List[Dict[str, Any]]:
        dl = self._get_ducklake_source(tier)
        try:
            conn = self._get_conn()
            rows = conn.execute(
                f"""
                SELECT snapshot_id, snapshot_time, schema_version, changes, author, commit_message
                FROM {_quote_ident(dl['id'])}.snapshots()
                ORDER BY snapshot_id DESC
                LIMIT {int(max(1, limit))};
                """
            ).fetchall()
            out = []
            for r in rows:
                changes = r[3]
                if isinstance(changes, dict):
                    op = ",".join(changes.keys()) or "SNAPSHOT"
                    desc = json.dumps(changes, default=str)
                else:
                    op = "SNAPSHOT"
                    desc = str(changes or "")
                out.append({
                    "catalog": dl["id"],
                    "tier": dl["tier"],
                    "snapshot_id": r[0],
                    "snapshot_time": r[1].isoformat() if hasattr(r[1], "isoformat") else str(r[1]),
                    "schema_version": r[2],
                    "operation": op,
                    "description": r[5] or desc,
                    "author": r[4],
                })
            return out
        except Exception as e:
            logger.warning(f"Failed to fetch DuckLake snapshots for {dl['id']}: {e}")
            return []

    # ==========================================================================
    # Bronze Warehouse Scanning & DuckLake Catalog Sync
    # ==========================================================================
    def _stores(self, store_id: Optional[str] = None, project_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """The stores to look in: the named one, or all of them with the project's own store first."""
        if store_id:
            found = [w for w in self.warehouse_sources if w["id"] == _sanitize_ident(store_id, "wh")]
            if not found:
                names = ", ".join(w["id"] for w in self.warehouse_sources)
                raise StoreError(f"Unknown Warehouse store '{store_id}'. Stores: {names}")
            return found
        preferred = project_stores(self.config).get(_sanitize_ident(project_id, "p")) if project_id else None
        return sorted(self.warehouse_sources, key=lambda w: w["id"] != preferred)

    def _store_of(self, path: Path) -> Dict[str, Any]:
        return next(w for w in self.warehouse_sources if path.is_relative_to(store_root(w)))

    @staticmethod
    def _check_writable(store: Dict[str, Any]) -> Dict[str, Any]:
        if store["read_only"]:
            raise StoreError(f"Warehouse store '{store['id']}' is read-only", 403)
        if not store_online(store):
            raise StoreError(f"Warehouse store '{store['id']}' is offline. Is its drive mounted at {store['path']}?", 503)
        return store

    def _write_path(self, locate, store_id: Optional[str] = None, project_id: Optional[str] = None) -> Optional[Path]:
        """
        Where to write a file, given locate(store) -> its path in a store, or None if the name is unsafe.
        Without store_id, a file that already exists is replaced where it is, so there is never a second copy.
        """
        stores = self._stores(store_id, project_id)
        paths = [(w, locate(w)) for w in stores]
        if not paths[0][1]:
            return None
        store, path = next(((w, p) for w, p in paths if p and store_online(w) and p.is_file()), paths[0])
        self._check_writable(store)
        return path

    def warehouse_write_path(self, filename: str, store: Optional[str] = None, project_id: Optional[str] = None) -> Optional[Path]:
        """Where to write a file given its path within a store. Without a store, its project's own store is used."""
        if not project_id and filename:
            project_id = parse_warehouse_rel_path(Path(filename.strip("/")))[1]
        return self._write_path(lambda w: place_in_store(store_root(w), filename), store, project_id)

    def project_of(self, path: Path) -> str:
        """The project that a file in the Warehouse belongs to, by where it is."""
        root = store_root(self._store_of(path))
        return parse_warehouse_rel_path(path.relative_to(root), root)[1]

    def _walk_warehouse_root(self, wh_source: Dict[str, Any]) -> Iterator[Tuple[str, int]]:
        """(path, size) of every file in a Bronze store, including mounted and symlinked folders."""
        if not store_online(wh_source):
            return
        for entry, is_dir in scan_tree(str(store_root(wh_source))):
            name = entry.name
            if is_dir or (name.startswith(".") and name != ".env") or name.endswith((".tmp", ".part")):
                continue
            try:
                if entry.is_file():
                    yield entry.path, entry.stat().st_size
            except OSError:  # deleted meanwhile
                continue

    @staticmethod
    def _raw_file_entry(source_id: str, base_path: Path, fpath: Path, schema_info: List[Dict[str, str]]) -> Tuple:
        """A warehouse.raw_files row for one Bronze file."""
        str(fpath).encode()  # PostgreSQL cannot store a name that isn't UTF-8; fail for this file only
        # Slicing, because Path.relative_to dominates a scan of many files
        rel = Path(str(fpath)[len(str(base_path)):].lstrip("/"))
        mount, project_id, category = parse_warehouse_rel_path(rel, base_path)
        return (
            str(fpath), source_id, mount, project_id, fpath.name, str(rel), category,
            fpath.suffix.lower().lstrip(".")[:32] or "unknown", fpath.stat().st_size, schema_info,
        )

    def _save_raw_file_entries(self, entries: List[Tuple]) -> int:
        """
        Records Bronze files in PostgreSQL in one transaction, writing only new or changed rows.
        Returns how many it wrote.
        `last_scanned` is therefore when a file was first seen or last changed.
        """
        if not entries:
            return 0
        try:
            with self.get_pg_connection() as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT file_path, source_id, warehouse_mount, project_id, file_name, relative_path,
                               category, file_format, file_size_bytes, schema_info
                        FROM warehouse.raw_files WHERE file_path = ANY(%s);
                        """,
                        ([e[0] for e in entries],),
                    )
                    known = {row[0]: row for row in cur.fetchall()}
                    entries = [e for e in entries if known.get(e[0]) != e]
                    if not entries:
                        return 0
                    cur.executemany(
                        "INSERT INTO warehouse.projects (project_id, display_name, description)"
                        " VALUES (%s, %s, %s) ON CONFLICT (project_id) DO NOTHING;",
                        [(p, p, f"Project partition for {p}") for p in sorted({e[3] for e in entries}) if p != "default"],
                    )
                    cur.executemany(
                        """
                        INSERT INTO warehouse.raw_files (
                            file_path, source_id, warehouse_mount, project_id, file_name,
                            relative_path, category, file_format, file_size_bytes, schema_info, last_scanned
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (file_path) DO UPDATE SET
                            source_id = EXCLUDED.source_id,
                            warehouse_mount = EXCLUDED.warehouse_mount,
                            project_id = EXCLUDED.project_id,
                            file_name = EXCLUDED.file_name,
                            relative_path = EXCLUDED.relative_path,
                            category = EXCLUDED.category,
                            file_format = EXCLUDED.file_format,
                            file_size_bytes = EXCLUDED.file_size_bytes,
                            schema_info = EXCLUDED.schema_info,
                            last_scanned = CURRENT_TIMESTAMP;
                        """,
                        [(*e[:-1], json.dumps(e[-1])) for e in entries],
                    )
                    pg_conn.commit()
            return len(entries)
        except Exception as e:
            logger.warning(f"Could not record {len(entries)} warehouse file(s) in PostgreSQL: {e}")
            return 0

    def _known_files(self) -> Dict[str, Tuple]:
        """What PostgreSQL has for each Bronze file: {path: (store, size, mount, project, category)}."""
        known: Dict[str, Tuple] = {}
        last = ""
        with self.get_pg_connection() as conn:
            with conn.cursor() as cur:
                while True:
                    # As JSON, because unpacking rows one by one takes far longer than the query
                    cur.execute(
                        """
                        SELECT json_agg(json_build_array(file_path, source_id, file_size_bytes,
                                                         warehouse_mount, project_id, category) ORDER BY file_path)::text
                        FROM (SELECT * FROM warehouse.raw_files WHERE file_path > %s ORDER BY file_path LIMIT 50000) page;
                        """,
                        (last,),
                    )
                    page = json.loads(cur.fetchone()[0] or "[]")
                    if not page:
                        return known
                    known.update((row[0], tuple(row[1:])) for row in page)
                    last = page[-1][0]

    def _data_file(self, wh: Dict[str, Any], mount: str, path: str, reader: str) -> Tuple[List[Dict[str, str]], Optional[Tuple]]:
        """A data file's columns, and its entry for _raw_files (None if DuckDB can't read it)."""
        source = f"{reader}({_quote_lit(os.path.realpath(path))})"
        try:
            rows = self._get_conn().execute(f"DESCRIBE SELECT * FROM {source} LIMIT 0").fetchall()
            mtime = os.stat(path).st_mtime_ns
        except Exception:
            return [], None
        prefix = "raw" if wh is self.warehouse_sources[0] else f"raw_{wh['id']}"
        stem = _sanitize_ident(Path(path).stem, "raw")
        return [{"name": r[0], "type": r[1]} for r in rows], (f"{prefix}_{mount}_{stem}", f"raw_{stem}", (source, mtime))

    def _set_raw_files(self, files: Dict[str, Tuple]):
        """Replaces the data files that have a view. The short name goes to the first file that has it."""
        views: Dict[str, Tuple[str, int]] = {}
        for name, short, view in files.values():
            views[name] = view
            views.setdefault(short, view)
        self._raw_files, self._raw_views = files, views

    def _catalog_changes(self, paths: List[Path]):
        """Catalogs files that were just written, and creates the SQL views of data files among them."""
        entries, data_files = [], []
        for path in paths:
            wh = self._store_of(path)
            reader = raw_view_reader(path.relative_to(store_root(wh)))
            if reader:
                data_files.append((wh, path, reader))
            else:
                entries.append(self._raw_file_entry(wh["id"], store_root(wh), path, []))
        if data_files:
            with self._scan_lock:
                files = dict(self._raw_files)
                for wh, path, reader in data_files:
                    mount = parse_warehouse_rel_path(path.relative_to(store_root(wh)), store_root(wh))[0]
                    schema_info, data_file = self._data_file(wh, mount, str(path), reader)
                    entries.append(self._raw_file_entry(wh["id"], store_root(wh), path, schema_info))
                    files.pop(str(path), None)
                    if data_file:
                        files[str(path)] = data_file
                self._set_raw_files(files)
        self._save_raw_file_entries(entries)

    def _forget_data_file(self, path: str):
        """Removes the SQL views of a data file that was just deleted."""
        with self._scan_lock:
            if path in self._raw_files:
                self._set_raw_files({p: f for p, f in self._raw_files.items() if p != path})

    def _project_dir(self, store: Dict[str, Any], project_id: str, mount: str = "default") -> Path:
        if mount != "default":
            return store_root(store) / self.sanitize_table_name(mount) / self.sanitize_table_name(project_id)
        return store_root(store) / next(iter(owned_folders(project_id)), self.sanitize_table_name(project_id))

    def _old_project_dir(self, store: Dict[str, Any], project_id: str) -> Path:
        """Where projects used to be. Files that are still there are found."""
        return store_root(store) / "default" / self.sanitize_table_name(project_id)

    def _shown_project_dir(self, project_id: str) -> str:
        """Where the project's files are, for people to read: each of its folders, in the store that has it."""
        stores = self._stores(None, project_id)
        shown: List[Path] = []
        for folder in owned_folders(project_id) or [self.sanitize_table_name(project_id)]:
            places = [store_root(w) / folder for w in stores]
            shown += [p for p in places if p.is_dir()] or places[:1]
        return ", ".join(map(str, shown + [p for w in stores if (p := self._old_project_dir(w, project_id)).is_dir()]))

    @staticmethod
    def _owned_folder_file(store: Dict[str, Any], project_id: str, filename: str) -> Optional[Path]:
        """The path of 'Folder/...' when that top-level Warehouse folder belongs to this project."""
        folder, _, rest = filename.partition("/")
        if not rest or project_folders().get(folder) != _sanitize_ident(project_id, "p"):
            return None
        return resolve_safe_path(store_root(store) / folder, rest, allow_mounted_symlinks=True)

    def _project_file_path(self, store: Dict[str, Any], project_id: str, filename: str, mount: str = "default") -> Optional[Path]:
        """Where a project's file belongs in a store, or None if the name is unsafe or would never be catalogued."""
        if filename.partition("/")[0] in project_folders():
            path = self._owned_folder_file(store, project_id, filename)
        else:
            path = resolve_safe_path(self._project_dir(store, project_id, mount), filename, allow_mounted_symlinks=True)
            old = resolve_safe_path(self._old_project_dir(store, project_id), filename) if mount == "default" else None
            if path and not path.is_file() and old and old.is_file():
                path = old  # replaced where it is
        if not path or len(os.fsencode(path.name)) > 240 or path.name.endswith((".tmp", ".part")):
            return None
        if any(part.startswith(".") for part in Path(filename).parts):
            return None
        return path

    def _check_mount(self, mount: str, stores: List[Dict[str, Any]]):
        if mount != "default" and not any(is_mount(store_root(w), self.sanitize_table_name(mount)) for w in stores):
            raise StoreError(f"No drive is linked or mounted as '{mount}' in the Warehouse")

    def _project_write_path(self, project_id: str, filename: str, mount: str, store: Optional[str]) -> Optional[Path]:
        self._check_mount(mount, self._stores(store, project_id))
        return self._write_path(lambda w: self._project_file_path(w, project_id, filename, mount), store, project_id)

    def find_project_file(
        self, project_id: str, filename: str, mount: str = "default", store: Optional[str] = None
    ) -> Optional[Path]:
        """Finds a project's file, including in the folder where projects used to be."""
        for wh in self._stores(store, project_id):
            if not store_online(wh):
                continue
            candidates = [self._owned_folder_file(wh, project_id, filename)]
            for base in (self._project_dir(wh, project_id, mount), self._project_dir(wh, project_id), self._old_project_dir(wh, project_id)):
                candidates.append(resolve_safe_path(base, filename, allow_mounted_symlinks=True))
            for path in candidates:
                if path and path.is_file():
                    return path
        return None

    def not_found(self, filename: str, store: Optional[str] = None) -> str:
        """The message for a missing file, which says so if it may be on a drive that isn't mounted."""
        offline = [w["id"] for w in self._stores(store) if not store_online(w)]
        hint = f". It may be in a store that is offline: {', '.join(offline)}" if offline else ""
        return f"File '{filename}' not found in Warehouse{hint}"

    @staticmethod
    def _write_stream(stream, path: Path) -> Tuple[int, str]:
        """Writes bytes exactly as received, replacing the file only once it is complete. Returns size and SHA-256."""
        path.parent.mkdir(parents=True, exist_ok=True)
        digest, size = hashlib.sha256(), 0
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".upload-", suffix=".part")
        try:
            with os.fdopen(fd, "wb") as out:
                while chunk := stream.read(1024 * 1024):
                    out.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise
        return size, digest.hexdigest()

    def save_project_file(self, project_id: str, filename: str, stream, mount: str = "default", store: Optional[str] = None) -> Dict[str, Any]:
        """Stores one file at exactly this path inside a project, keeping its subfolders."""
        path = self._project_write_path(project_id, filename, mount, store)
        if not path:
            return {"status": "error", "error": "Invalid filename or path traversal detected"}
        size, sha256 = self._write_stream(stream, path)
        self._catalog_changes([path])
        return {
            "status": "success",
            "file_name": path.name,
            "warehouse_mount": mount,
            "project_id": project_id,
            "store": self._store_of(path)["id"],
            "relative_path": str(path.relative_to(store_root(self._store_of(path)))),
            "file_path": str(path),
            "file_size_bytes": size,
            "sha256": sha256,
            "format": path.suffix.lower().lstrip("."),
        }

    def save_project_archive(self, project_id: str, stream, mount: str = "default", store: Optional[str] = None) -> Dict[str, Any]:
        """Stores every file of an uncompressed tar stream in a project. Only regular files are accepted."""
        self._check_writable(self._stores(store, project_id)[0])  # before reading what may be a large upload
        saved: Dict[str, Dict[str, Any]] = {}
        errors: Dict[str, str] = {}
        paths: List[Path] = []
        try:
            with tarfile.open(fileobj=stream, mode="r|") as tar:
                for member in tar:
                    if member.isdir():
                        continue
                    try:
                        path = self._project_write_path(project_id, member.name, mount, store) if member.isreg() else None
                    except StoreError as e:
                        errors[member.name] = str(e)
                        continue
                    if not path:
                        errors[member.name] = "Invalid name or not a regular file"
                        continue
                    try:
                        size, sha256 = self._write_stream(tar.extractfile(member), path)
                    except OSError as e:
                        errors[member.name] = e.strerror or str(e)
                        continue
                    paths.append(path)
                    saved[member.name] = {"file_size_bytes": size, "sha256": sha256}
        except tarfile.TarError as e:
            return {"status": "error", "error": f"Not a readable tar archive: {e}", "files": saved, "errors": errors}
        finally:
            if paths:
                os.sync()  # clients may delete their own copy once this returns
                self._catalog_changes(paths)
        return {"status": "success" if not errors else "partial", "files": saved, "errors": errors}

    def start_scan(self, full: bool = False, reason: str = "manual") -> bool:
        """Runs scan_and_sync() in the background; scan_status tells how it goes. False if one is already running."""
        with self._scan_state_lock:
            if self.scan_status["running"]:
                return False
            self.scan_status = {"running": True, "full": full, "reason": reason, "started_at": time.time()}

        def run():
            try:
                self.scan_and_sync(full, reason)
            except Exception as e:
                logger.error(f"Warehouse scan ({reason}) failed: {e}")

        threading.Thread(target=run, name="warehouse-scan", daemon=True).start()
        return True

    def scan_and_sync(self, full: bool = False, reason: str = "manual") -> Dict[str, Any]:
        """
        Syncs Bronze warehouse files into PostgreSQL `warehouse.raw_files`, registers the projects of the
        DuckLake schemas and files found, and exposes Bronze `raw_*` temp views.
        Never writes or modifies files inside DuckLake DATA_PATHs.

        Files whose place and size match what PostgreSQL has are left alone. With full, every row is
        worked out again and compared, which is slow but also repairs the rest of a row.
        """
        with self._scan_lock:
            status = {"full": full, "reason": reason, "started_at": time.time()}
            self.scan_status = {"running": True, **status}
            try:
                stats = self._scan(full)
                status["result"] = stats
                return stats
            except Exception as e:
                status["error"] = str(e)
                raise
            finally:
                status["finished_at"] = time.time()
                self.scan_status = {"running": False, **status}

    def _scan(self, full: bool) -> Dict[str, Any]:
        stats: Dict[str, Any] = {
            "parquet_tables": 0,
            "warehouse_files": 0,
            "new_files": 0,
            "updated_files": 0,
            "removed_files": 0,
            "warehouse_mounts": [],
            "projects": 0,
            "errors": [],
        }

        # 1. Projects of the native DuckLake tables across Silver & Gold catalogs
        self._refresh_sandbox()
        names = ", ".join(_quote_lit(dl["id"]) for dl in self.ducklake_sources)
        schemas = self._get_conn().execute(
            f"SELECT schema_name, count(*) FROM duckdb_tables() WHERE database_name IN ({names}) GROUP BY 1;"
        ).fetchall() if names else []
        stats["parquet_tables"] = sum(count for _, count in schemas)
        discovered_projects = {"default"} | {name for name, _ in schemas if name != "main"}

        # 2. Find the files of all Bronze warehouse_sources (following links, for cluster/, usb3/, etc.)
        found: Dict[str, Tuple] = {}
        data_files: Dict[str, Tuple[Dict[str, Any], str]] = {}
        places: Dict[Tuple[str, ...], Tuple[str, str, str]] = {}
        discovered_mounts = set()
        stores = {wh["id"]: wh for wh in self.warehouse_sources}
        offline = [wh["id"] for wh in self.warehouse_sources if not store_online(wh)]
        for wh in self.warehouse_sources:
            if wh["id"] in offline:
                stats["errors"].append(f"Warehouse store '{wh['id']}' is offline ({wh['path']}); its catalog entries are kept")
                continue
            root = str(store_root(wh))
            for path, size in self._walk_warehouse_root(wh):
                rel = path[len(root):].lstrip("/")
                # Where a file belongs depends only on its first two folders
                key = tuple(rel.split("/", 2)[:-1])
                if key not in places:
                    places[key] = parse_warehouse_rel_path(Path(*key, "file"), store_root(wh))
                    discovered_mounts.add(f"{wh['id']}:{places[key][0]}")
                    discovered_projects.add(places[key][1])
                found[path] = (wh["id"], size, *places[key])
                if os.path.splitext(path)[1].lower() in _RAW_VIEW_READERS:
                    reader = raw_view_reader(Path(rel))
                    if reader:
                        data_files[path] = (wh, reader)
        stats["warehouse_files"] = len(found)

        # 3. Data files: read their columns, and expose them as views
        schemas_of: Dict[str, List[Dict[str, str]]] = {}
        raw_files: Dict[str, Tuple] = {}
        for path, (wh, reader) in data_files.items():
            schemas_of[path], data_file = self._data_file(wh, found[path][2], path, reader)
            if data_file:
                raw_files[path] = data_file
        self._set_raw_files(raw_files)

        # 4. Update PostgreSQL where it differs
        try:
            known = self._known_files()
        except Exception as e:
            logger.warning(f"Warehouse files not recorded, PostgreSQL is not available: {e}")
            stats["errors"].append(f"Files were not recorded, PostgreSQL is not available: {e}")
        else:
            entries: List[Tuple] = []
            for path, details in found.items():
                if full or path in schemas_of or known.get(path) != details:
                    try:
                        wh = stores[details[0]]
                        entries.append(self._raw_file_entry(wh["id"], store_root(wh), Path(path), schemas_of.get(path, [])))
                    except FileNotFoundError:  # deleted meanwhile
                        continue
                    except Exception as e:
                        err_msg = f"Failed to catalog raw file {path!r}: {e}"
                        logger.error(err_msg)
                        stats["errors"].append(err_msg)
            written = self._save_raw_file_entries(entries)
            stats["new_files"] = min(written, sum(1 for e in entries if e[0] not in known))
            stats["updated_files"] = written - stats["new_files"]
            gone = self._gone_files([(p, row[0]) for p, row in known.items() if p not in found], found, offline)
            stats["removed_files"] = self._update_projects_and_gone_files(discovered_projects, gone)

        stats["warehouse_mounts"] = sorted(discovered_mounts)
        stats["projects"] = len(discovered_projects)
        return stats

    def _update_projects_and_gone_files(self, projects: set, gone: List[str]) -> int:
        """Registers projects that are new, and removes the entries of deleted files. Returns how many it removed."""
        try:
            with self.get_pg_connection() as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute("SELECT project_id FROM warehouse.projects;")
                    for pid in sorted(projects - {"default"} - {r[0] for r in cur.fetchall()}):
                        cur.execute(
                            """
                            INSERT INTO warehouse.projects (project_id, display_name, description)
                            VALUES (%s, %s, %s)
                            ON CONFLICT (project_id) DO NOTHING;
                            """,
                            (pid, pid, f"Project partition for {pid}"),
                        )
                    if gone:
                        cur.execute("DELETE FROM warehouse.raw_files WHERE file_path = ANY(%s);", (gone,))
                    pg_conn.commit()
            return len(gone)
        except Exception as e:
            logger.warning(f"Could not update projects and deleted files in PostgreSQL: {e}")
            return 0

    def _gone_files(self, rows: List[Tuple[str, str]], seen: Any, offline: List[str]) -> List[str]:
        """
        Catalog entries to remove after a scan, from (path, store) rows: deleted files, and files of stores
        that are no longer configured. Those of an offline store are kept, as its drive may come back.
        """
        configured = {w["id"] for w in self.warehouse_sources}
        # Checked on disk too: a file may have been uploaded since the walk
        return [p for p, store in rows if p not in seen and store not in offline
                and (store not in configured or not os.path.exists(p))]

    def count_ducklake_tables(self) -> int:
        """Number of Silver and Gold tables. list_ducklake_tables() opens every table, so it is slow for this."""
        names = ", ".join(_quote_lit(dl["id"]) for dl in self.ducklake_sources)
        if not names:
            return 0
        sql = f"SELECT count(*) FROM duckdb_tables() WHERE database_name IN ({names});"
        return self._get_conn().execute(sql).fetchone()[0]

    def list_ducklake_tables(self, tier: Optional[str] = None, project_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Queries registered tables directly from attached DuckLake catalogs (Silver & Gold)."""
        conn = self._get_conn()
        sources = [self._get_ducklake_source(tier)] if tier else self.ducklake_sources
        target_proj = _sanitize_ident(project_id, "p") if project_id and project_id not in {"default", "main"} else (
            "main" if project_id in {"default", "main"} else None
        )

        tables: List[Dict[str, Any]] = []
        for dl in sources:
            cid = dl["id"]
            info_map: Dict[Tuple[int, str], Dict[str, Any]] = {}
            try:
                for s_row in conn.execute(
                    f"SELECT schema_name FROM duckdb_schemas() WHERE database_name = {_quote_lit(cid)};"
                ).fetchall():
                    # Retrieve table stats via ducklake_table_info
                    pass
                for r in conn.execute(f"SELECT table_name, schema_id, table_id, table_uuid, file_count, file_size_bytes, delete_file_count, delete_file_size_bytes FROM ducklake_table_info({_quote_lit(cid)});").fetchall():
                    info_map[(r[1], r[0])] = {
                        "table_id": r[2],
                        "table_uuid": str(r[3]),
                        "file_count": r[4],
                        "file_size_bytes": r[5],
                        "delete_file_count": r[6],
                        "delete_file_size_bytes": r[7],
                    }
            except Exception:
                pass

            rows = conn.execute(
                f"""
                SELECT schema_name, table_name, column_count, estimated_size
                FROM duckdb_tables()
                WHERE database_name = {_quote_lit(cid)}
                ORDER BY schema_name, table_name;
                """
            ).fetchall()

            for schema_name, tbl_name, col_count, est_size in rows:
                if target_proj and schema_name != target_proj:
                    continue
                proj = "default" if schema_name == "main" else schema_name
                fq_name = f"{_quote_ident(cid)}.{_quote_ident(schema_name)}.{_quote_ident(tbl_name)}"

                col_info = []
                row_count = est_size or 0
                try:
                    desc_rows = conn.execute(f"DESCRIBE {fq_name};").fetchall()
                    col_info = [{"name": d[0], "type": str(d[1])} for d in desc_rows]
                    cnt_row = conn.execute(f"SELECT count(*) FROM {fq_name};").fetchone()
                    row_count = cnt_row[0] if cnt_row else 0
                except Exception:
                    pass

                # Match file size/count from table_info by table_name
                matched_info = next((v for (sid, tname), v in info_map.items() if tname == tbl_name), {})
                tables.append({
                    "catalog": cid,
                    "tier": dl["tier"],
                    "meta_schema": dl["meta_schema"],
                    "schema_name": schema_name,
                    "project_id": proj,
                    "table_name": tbl_name,
                    "full_name": f"{cid}.{schema_name}.{tbl_name}",
                    "source_path": f"{dl['data_path']}/{schema_name}/{tbl_name}",
                    "format": "ducklake",
                    "row_count": row_count,
                    "column_count": col_count,
                    "file_count": matched_info.get("file_count", 0),
                    "file_size_bytes": matched_info.get("file_size_bytes", 0),
                    "delete_file_count": matched_info.get("delete_file_count", 0),
                    "schema": col_info,
                })
        return tables

    def list_sources(self) -> Dict[str, Any]:
        """Returns configured Bronze warehouse sources (with discovered mounts) and Silver/Gold DuckLake sources."""
        counts: Dict[str, Tuple[int, int]] = {}
        try:
            with self.get_pg_connection() as conn, conn.cursor() as cur:
                cur.execute("SELECT source_id, count(*), COALESCE(sum(file_size_bytes), 0) FROM warehouse.raw_files GROUP BY source_id;")
                counts = {r[0]: (int(r[1]), int(r[2])) for r in cur.fetchall()}
        except Exception as e:
            logger.debug(f"Failed to count files per Warehouse store: {e}")
        wh_out = []
        for wh in self.warehouse_sources:
            online = store_online(wh)
            files, size = counts.get(wh["id"], (0, 0))
            info = {"online": online, "default": wh is self.warehouse_sources[0], "file_count": files, "file_size_bytes": size}
            if online:
                disk = shutil.disk_usage(wh["path"])
                info.update(disk_total_bytes=disk.total, disk_free_bytes=disk.free)
            mounts = []
            wp = Path(wh["path"])
            if online:
                try:
                    for child in sorted(wp.iterdir()):
                        if child.is_dir() and not child.name.startswith("."):
                            mounts.append({
                                "name": child.name,
                                "path": str(child),
                                "resolved_path": str(child.resolve()),
                                "is_symlink": child.is_symlink(),
                            })
                except OSError:
                    pass
            wh_out.append({**wh, **info, "mounts": mounts})

        dl_out = []
        for dl in self.ducklake_sources:
            initialized = self._is_catalog_initialized(dl)
            meta_data_path = None
            if initialized:
                try:
                    meta_data_path = self.get_option("data_path", default=dl["data_path"], tier=dl["id"])
                except Exception:
                    meta_data_path = dl["data_path"]
            dl_out.append({
                **dl,
                "initialized": initialized,
                "catalog_data_path": meta_data_path,
            })

        return {"warehouse_sources": wh_out, "ducklake_sources": dl_out}

    # ==========================================================================
    # Analytical SQL Query Execution
    # ==========================================================================
    def row_limit(self, max_rows: Optional[int] = None) -> int:
        """How many rows a query returns at most: max_query_rows unless asked otherwise."""
        limits = self.config.get("ducklake", {})
        default_rows = int(limits.get("max_query_rows", 5000))
        ceiling = max(default_rows, int(limits.get("max_query_rows_limit", 100_000)))
        return default_rows if max_rows is None else min(max(1, int(max_rows)), ceiling)

    def log_query(self, sql: str, client_ip: str, duration_ms: float, row_count: int):
        """Adds a successful query to the history."""
        try:
            with self.get_pg_connection() as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO warehouse.query_history (query_text, client_ip, execution_time_ms, row_count, status)
                        VALUES (%s, %s, %s, %s, 'success');
                        """,
                        (sql, client_ip, duration_ms, row_count),
                    )
                    pg_conn.commit()
        except Exception as log_err:
            logger.debug(f"Could not record query telemetry in PostgreSQL: {log_err}")

    def execute_query(
        self,
        sql_query: str,
        client_ip: str = "127.0.0.1",
        params: Optional[List[Any]] = None,
        project_id: Optional[str] = None,
        tier: Optional[str] = None,
        max_rows: Optional[int] = None,
        lake_only: bool = False,
    ) -> Dict[str, Any]:
        """
        Executes SQL on DuckDB across DuckLake catalogs and Bronze raw views. With lake_only it gets a connection
        of its own, without the raw views, whose names could stand in for a table's.

        params are bound to the query's ? placeholders, and are never written to the query history.
        With project_id, unqualified table names refer to that project's tables.
        Results are cut at max_rows (max_query_rows unless asked otherwise); `truncated` says if they were.
        """
        start_time = time.time()
        max_rows = self.row_limit(max_rows)

        violation = self._validate_sql_storage_isolation(sql_query)
        if violation:
            return {"status": "error", "error": violation, "execution_time_ms": 0.0}

        conn = self._ensure_root_conn().cursor() if lake_only else self._get_conn()
        home = _quote_ident(self._get_ducklake_source(None)["id"])
        try:
            if project_id:
                schema = self._project_to_schema(project_id)[1]
                conn.execute(f"USE {_quote_ident(self._get_ducklake_source(tier)['id'])}.{_quote_ident(schema)};")
            # DuckLake has no unique keys, so two writers merging the same new row at once would both insert it
            writes = any(s.type not in _READ_STATEMENTS for s in conn.extract_statements(sql_query))
            with self._write_lock if writes else nullcontext():
                rel = conn.execute(sql_query, params) if params else conn.execute(sql_query)
            cols = [desc[0] for desc in rel.description] if rel.description else []
            col_types = [str(desc[1]) for desc in rel.description] if rel.description else []

            raw_rows = rel.fetchmany(max_rows + 1)
            truncated = len(raw_rows) > max_rows
            rows = format_rows(raw_rows[:max_rows])

            duration_ms = round((time.time() - start_time) * 1000, 2)
            row_count = len(rows)

            self.log_query(sql_query, client_ip, duration_ms, row_count)

            return {
                "status": "success",
                "columns": cols,
                "types": col_types,
                "rows": rows,
                "row_count": row_count,
                "truncated": truncated,
                "execution_time_ms": duration_ms,
            }
        except Exception as e:
            duration_ms = round((time.time() - start_time) * 1000, 2)
            err_text = str(e)
            try:
                with self.get_pg_connection() as pg_conn:
                    with pg_conn.cursor() as cur:
                        cur.execute(
                            """
                            INSERT INTO warehouse.query_history (query_text, client_ip, execution_time_ms, status, error_message)
                            VALUES (%s, %s, %s, 'error', %s);
                            """,
                            # The message can quote the values that were sent
                            (sql_query, client_ip, duration_ms, type(e).__name__ if params else err_text),
                        )
                        pg_conn.commit()
            except Exception:
                pass
            return {"status": "error", "error": err_text, "execution_time_ms": duration_ms}
        finally:
            if lake_only:
                conn.close()
            elif project_id:
                try:
                    conn.execute(f"USE {home};")
                except Exception:
                    self._thread_local.conn = None  # never reuse a connection left in a project

    # ==========================================================================
    # SQL-Only Medallion Ingestion & Promotion (Bronze -> Silver -> Gold)
    # ==========================================================================
    def _find_warehouse_file(self, filename: str, store: Optional[str] = None) -> Optional[Path]:
        """Finds a file by its exact path in a store or, for a plain name, anywhere in the Warehouse."""
        stores = [w for w in self._stores(store) if store_online(w)]
        for wh in stores:
            candidate = place_in_store(store_root(wh), filename)
            if candidate and candidate.is_file():
                return candidate
        if "/" not in filename:
            for wh in stores:
                for fpath in (Path(path) for path, _ in self._walk_warehouse_root(wh)):
                    if fpath.name == filename:
                        return fpath
        return None

    def convert_raw_to_parquet(
        self,
        raw_filename: str,
        target_table: Optional[str] = None,
        project_id: Optional[str] = None,
        tier: str = "silver",
        store: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Bronze -> Silver/Gold ingestion: reads a raw file from a Bronze warehouse
        source and loads it into the attached DuckLake catalog strictly via DuckDB SQL.
        """
        source_path = self._find_warehouse_file(raw_filename, store)
        if not source_path:
            return {"status": "error", "error": self.not_found(raw_filename, store)}

        dl = self._get_ducklake_source(tier)
        if not project_id:
            root = store_root(self._store_of(source_path))
            _, project_id, _ = parse_warehouse_rel_path(source_path.relative_to(root), root)

        pid, schema_name = self._project_to_schema(project_id)
        table_name = self.sanitize_table_name(target_table or source_path.stem)
        ext = source_path.suffix.lower()
        escaped_src = _quote_lit(str(source_path.resolve()))

        if ext in {".csv", ".tsv"}:
            read_expr = f"read_csv_auto({escaped_src})"
        elif ext in {".json", ".jsonl"}:
            read_expr = f"read_json_auto({escaped_src})"
        elif ext in {".parquet", ".pq"}:
            read_expr = f"read_parquet({escaped_src})"
        else:
            return {"status": "error", "error": f"Direct conversion for format {ext} not supported. Use pg_import.py."}

        conn = self._get_conn()
        fq_table = f"{_quote_ident(dl['id'])}.{_quote_ident(schema_name)}.{_quote_ident(table_name)}"
        try:
            self._ensure_project_schema(conn, dl["id"], schema_name)
            conn.execute(f"CREATE OR REPLACE TABLE {fq_table} AS SELECT * FROM {read_expr};")
            row_count = conn.execute(f"SELECT count(*) FROM {fq_table};").fetchone()[0]

            try:
                with self.get_pg_connection() as pg_conn:
                    with pg_conn.cursor() as cur:
                        cur.execute(
                            "UPDATE warehouse.raw_files SET status = %s WHERE file_path = %s;",
                            (f"promoted_{dl['tier']}", str(source_path)),
                        )
                        pg_conn.commit()
            except Exception:
                pass

            return {
                "status": "success",
                "catalog": dl["id"],
                "tier": dl["tier"],
                "schema_name": schema_name,
                "project_id": pid,
                "table_name": table_name,
                "full_name": f"{dl['id']}.{schema_name}.{table_name}",
                "row_count": row_count,
                "target_path": f"{dl['data_path']}/{schema_name}/{table_name}",
            }
        except Exception as e:
            return {"status": "error", "error": f"DuckLake ingestion failed: {e}"}

    def promote_to_gold(
        self,
        source_table: str,
        target_table: Optional[str] = None,
        project_id: Optional[str] = None,
        source_tier: str = "silver",
        target_tier: str = "gold",
        sql_select: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Silver -> Gold Medallion promotion executed strictly inside DuckDB SQL."""
        src_dl = self._get_ducklake_source(source_tier)
        dst_dl = self._get_ducklake_source(target_tier)
        pid, schema_name = self._project_to_schema(project_id)
        src_tbl = self.sanitize_table_name(source_table)
        dst_tbl = self.sanitize_table_name(target_table or src_tbl)

        fq_src = f"{_quote_ident(src_dl['id'])}.{_quote_ident(schema_name)}.{_quote_ident(src_tbl)}"
        fq_dst = f"{_quote_ident(dst_dl['id'])}.{_quote_ident(schema_name)}.{_quote_ident(dst_tbl)}"

        conn = self._get_conn()
        try:
            self._ensure_project_schema(conn, dst_dl["id"], schema_name)
            select_stmt = sql_select.strip().rstrip(";") if sql_select else f"SELECT * FROM {fq_src}"
            if sql_select:
                violation = self._validate_sql_storage_isolation(select_stmt)
                if violation:
                    return {"status": "error", "error": violation}
            conn.execute(f"CREATE OR REPLACE TABLE {fq_dst} AS {select_stmt};")
            row_count = conn.execute(f"SELECT count(*) FROM {fq_dst};").fetchone()[0]
            return {
                "status": "success",
                "source": f"{src_dl['id']}.{schema_name}.{src_tbl}",
                "target": f"{dst_dl['id']}.{schema_name}.{dst_tbl}",
                "tier": dst_dl["tier"],
                "project_id": pid,
                "table_name": dst_tbl,
                "row_count": row_count,
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def insert_records(
        self,
        table_name: str,
        records: List[Dict[str, Any]],
        mode: str = "append",
        project_id: Optional[str] = None,
        tier: str = "silver",
    ) -> Dict[str, Any]:
        """
        Inserts or replaces JSON records into a DuckLake table via native DuckDB SQL.
        Small inserts automatically leverage DuckLake's native Data Inlining inside PostgreSQL.
        """
        if not records or not isinstance(records, list):
            return {"status": "error", "error": "Records must be a non-empty list of JSON objects"}

        dl = self._get_ducklake_source(tier)
        pid, schema_name = self._project_to_schema(project_id)
        sanitized_table = self.sanitize_table_name(table_name)
        fq_table = f"{_quote_ident(dl['id'])}.{_quote_ident(schema_name)}.{_quote_ident(sanitized_table)}"

        conn = self._get_conn()
        tmp_view = "_new_records_df"
        try:
            self._ensure_project_schema(conn, dl["id"], schema_name)
            new_df = pd.DataFrame(records)
            conn.register(tmp_view, new_df)

            table_exists = (
                conn.execute(
                    f"""
                    SELECT 1 FROM duckdb_tables()
                    WHERE database_name = {_quote_lit(dl['id'])}
                      AND schema_name = {_quote_lit(schema_name)}
                      AND table_name = {_quote_lit(sanitized_table)};
                    """
                ).fetchone()
                is not None
            )

            if mode == "append" and table_exists:
                conn.execute(f"INSERT INTO {fq_table} BY NAME SELECT * FROM {tmp_view};")
            else:
                conn.execute(f"CREATE OR REPLACE TABLE {fq_table} AS SELECT * FROM {tmp_view};")

            total_rows = conn.execute(f"SELECT count(*) FROM {fq_table};").fetchone()[0]
            snaps = self.get_snapshots(limit=1, tier=dl["id"])
            snap_id = snaps[0]["snapshot_id"] if snaps else None
            inlining_limit = int(self.get_option("data_inlining_row_limit", 10, tier=dl["id"]))

            return {
                "status": "success",
                "catalog": dl["id"],
                "tier": dl["tier"],
                "schema_name": schema_name,
                "table_name": sanitized_table,
                "project_id": pid,
                "mode": mode,
                "inlined": mode == "append" and len(records) <= inlining_limit,
                "rows_inserted": len(records),
                "total_rows": total_rows,
                "snapshot_id": snap_id,
            }
        except Exception as e:
            logger.error(f"Failed to insert records into {fq_table}: {e}")
            return {"status": "error", "error": str(e)}
        finally:
            try:
                conn.unregister(tmp_view)
            except Exception:
                pass

    def ingest_file_to_ducklake(
        self,
        file_storage,
        filename: str,
        table_name: Optional[str] = None,
        mode: str = "replace",
        project_id: Optional[str] = None,
        tier: str = "silver",
    ) -> Dict[str, Any]:
        """Ingests an uploaded dataset file directly into a native DuckLake table via SQL."""
        sec_filename = secure_filename(filename)
        stem = Path(sec_filename).stem
        sanitized_table = self.sanitize_table_name(table_name or stem)
        dl = self._get_ducklake_source(tier)
        pid, schema_name = self._project_to_schema(project_id)

        ext = Path(sec_filename).suffix.lower()
        allowed_exts = {".parquet", ".pq", ".csv", ".tsv", ".json", ".jsonl"}
        if ext not in allowed_exts:
            return {"status": "error", "error": f"Unsupported format '{ext}'. Allowed formats: {sorted(list(allowed_exts))}"}

        temp_fd, temp_path = tempfile.mkstemp(prefix="upload_ducklake_", suffix=ext, dir=str(self.staging_dir))
        os.close(temp_fd)
        try:
            file_storage.save(temp_path)
            escaped_tmp = _quote_lit(str(Path(temp_path).resolve()))
            if ext in {".parquet", ".pq"}:
                read_expr = f"read_parquet({escaped_tmp})"
            elif ext in {".csv", ".tsv"}:
                read_expr = f"read_csv_auto({escaped_tmp})"
            else:
                read_expr = f"read_json_auto({escaped_tmp})"

            conn = self._get_conn()
            self._ensure_project_schema(conn, dl["id"], schema_name)
            fq_table = f"{_quote_ident(dl['id'])}.{_quote_ident(schema_name)}.{_quote_ident(sanitized_table)}"

            table_exists = (
                conn.execute(
                    f"""
                    SELECT 1 FROM duckdb_tables()
                    WHERE database_name = {_quote_lit(dl['id'])}
                      AND schema_name = {_quote_lit(schema_name)}
                      AND table_name = {_quote_lit(sanitized_table)};
                    """
                ).fetchone()
                is not None
            )

            if mode == "append" and table_exists:
                conn.execute(f"INSERT INTO {fq_table} BY NAME SELECT * FROM {read_expr};")
            else:
                conn.execute(f"CREATE OR REPLACE TABLE {fq_table} AS SELECT * FROM {read_expr};")

            total_rows = conn.execute(f"SELECT count(*) FROM {fq_table};").fetchone()[0]
            return {
                "status": "success",
                "catalog": dl["id"],
                "tier": dl["tier"],
                "schema_name": schema_name,
                "table_name": sanitized_table,
                "project_id": pid,
                "mode": mode,
                "source_format": ext.lstrip("."),
                "total_rows": total_rows,
            }
        except Exception as e:
            logger.error(f"Failed to ingest file into DuckLake: {e}")
            return {"status": "error", "error": str(e)}
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    # ==========================================================================
    # Native DuckLake Maintenance Procedures
    # ==========================================================================
    def flush_inlined_data(
        self,
        table_name: Optional[str] = None,
        project_id: Optional[str] = None,
        tier: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Flushes inlined data into Parquet using native CALL ducklake_flush_inlined_data()."""
        sources = [self._get_ducklake_source(tier)] if tier else self.ducklake_sources
        conn = self._get_conn()
        flushed_tables = 0
        flushed_rows = 0
        details = []
        try:
            for dl in sources:
                args = [_quote_lit(dl["id"])]
                if project_id:
                    _, schema_name = self._project_to_schema(project_id)
                    args.append(f"schema_name => {_quote_lit(schema_name)}")
                if table_name:
                    args.append(f"table_name => {_quote_lit(self.sanitize_table_name(table_name))}")
                rows = conn.execute(f"CALL ducklake_flush_inlined_data({', '.join(args)});").fetchall()
                for r in rows:
                    flushed_tables += 1
                    flushed_rows += int(r[2] or 0)
                    details.append({"catalog": dl["id"], "schema": r[0], "table": r[1], "rows_flushed": r[2]})
            return {"status": "success", "flushed_tables": flushed_tables, "flushed_rows": flushed_rows, "details": details}
        except Exception as e:
            logger.error(f"Failed to flush inlined data: {e}")
            return {"status": "error", "error": str(e)}

    def merge_adjacent_files(
        self,
        table_name: Optional[str] = None,
        project_id: Optional[str] = None,
        tier: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compacts small adjacent Parquet files using native CALL ducklake_merge_adjacent_files()."""
        sources = [self._get_ducklake_source(tier)] if tier else self.ducklake_sources
        conn = self._get_conn()
        merged_entries = 0
        try:
            self.flush_inlined_data(table_name=table_name, project_id=project_id, tier=tier)
            for dl in sources:
                args = [_quote_lit(dl["id"])]
                if table_name:
                    args.append(_quote_lit(self.sanitize_table_name(table_name)))
                    if project_id:
                        _, schema_name = self._project_to_schema(project_id)
                        args.append(f"schema => {_quote_lit(schema_name)}")
                rows = conn.execute(f"CALL ducklake_merge_adjacent_files({', '.join(args)});").fetchall()
                merged_entries += len(rows)
            return {"status": "success", "compacted_tables": merged_entries}
        except Exception as e:
            logger.error(f"Failed to compact files: {e}")
            return {"status": "error", "error": str(e)}

    def expire_snapshots(self, older_than_days: Optional[int] = None, tier: Optional[str] = None,
                         dry_run: bool = False) -> Dict[str, Any]:
        """
        Expires old snapshots using native CALL ducklake_expire_snapshots(). The current one always stays.
        With dry_run, only counts those it would expire.
        """
        days = int(older_than_days if older_than_days is not None else self.config.get("ducklake", {}).get("expire_older_than_days", 30))
        sources = [self._get_ducklake_source(tier)] if tier else self.ducklake_sources
        conn = self._get_conn()
        expired = 0
        try:
            for dl in sources:
                rows = conn.execute(
                    f"CALL ducklake_expire_snapshots({_quote_lit(dl['id'])}, older_than => CURRENT_TIMESTAMP - INTERVAL '{days} days', dry_run => {str(dry_run).lower()});"
                ).fetchall()
                expired += len(rows)
            return {"status": "success", "expired_snapshots": expired, "dry_run": dry_run}
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def cleanup_old_files(self, tier: Optional[str] = None, cleanup_all: bool = False) -> Dict[str, Any]:
        """
        Removes unreferenced/expired Parquet files using native CALL ducklake_cleanup_old_files().
        With cleanup_all, the empty folders of dropped tables and projects go too.
        """
        sources = [self._get_ducklake_source(tier)] if tier else self.ducklake_sources
        conn = self._get_conn()
        cleaned = freed = folders = 0
        try:
            for dl in sources:
                call = f"CALL ducklake_cleanup_old_files({_quote_lit(dl['id'])}, cleanup_all => {str(cleanup_all).lower()}"
                for row in conn.execute(f"{call}, dry_run => true);").fetchall():
                    try:
                        freed += os.path.getsize(os.path.join(dl["data_path"], row[0]))
                    except OSError:
                        pass
                cleaned += len(conn.execute(f"{call});").fetchall())
                if cleanup_all and not _is_uri(dl["data_path"]):
                    folders += self._remove_unused_table_folders(conn, dl)
            return {"status": "success", "cleaned_files": cleaned, "freed_bytes": freed, "removed_folders": folders}
        except Exception as e:
            return {"status": "error", "error": str(e)}

    @staticmethod
    def _remove_unused_table_folders(conn: duckdb.DuckDBPyConnection, dl: Dict[str, Any]) -> int:
        """Removes empty <project>/<table> folders that no table uses. rmdir never takes a folder with files in it."""
        root = Path(dl["data_path"])
        # Listed before asking for the tables, so a table created meanwhile can't lose its folder
        folders = [p for pattern in ("*/*", "*") for p in root.glob(pattern) if p.is_dir() and not p.is_symlink()]
        db = _quote_lit(dl["id"])
        used = {root / r[0] for r in conn.execute(f"SELECT schema_name FROM duckdb_schemas() WHERE database_name = {db};").fetchall()}
        used |= {root / r[0] / r[1] for r in conn.execute(
            f"SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = {db};").fetchall()}
        removed = 0
        for folder in folders:
            if folder not in used:
                try:
                    folder.rmdir()
                    removed += 1
                except OSError:
                    pass
        return removed

    # ==========================================================================
    # Bronze Warehouse File Writes & Previews
    # ==========================================================================
    def save_warehouse_file(
        self,
        file_storage,
        filename: str,
        subfolder: str = "",
        overwrite: bool = True,
        project_id: Optional[str] = None,
        warehouse_mount: str = "default",
        store: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Saves a raw Bronze file as <project>/<filename> in a Warehouse store, or in a drive linked or mounted there."""
        sec_filename = secure_filename(filename)
        if not sec_filename:
            return {"status": "error", "error": "Invalid filename"}

        clean_sub = subfolder.strip().strip("/\\")
        self._check_mount(warehouse_mount, self._stores(store, project_id))
        if project_id and project_id != "default":
            clean_proj = self.sanitize_table_name(project_id)
            if not clean_sub and warehouse_mount == "default":
                clean_sub = self.project_folder(clean_proj)
            elif not clean_sub:
                clean_sub = f"{self.sanitize_table_name(warehouse_mount)}/{clean_proj}"
            elif "/" not in clean_sub and clean_sub != clean_proj:
                is_drive = clean_sub == "default" or any(is_mount(store_root(w), clean_sub) for w in self._stores(store, project_id))
                clean_sub = f"{clean_sub}/{clean_proj}" if is_drive else f"{clean_proj}/{clean_sub}"
        elif not clean_sub:
            clean_sub = f"{self.sanitize_table_name(warehouse_mount)}/general"

        safe_path = self.warehouse_write_path(str(Path(clean_sub) / sec_filename), store, project_id)
        if not safe_path:
            return {"status": "error", "error": "Path traversal detected or invalid destination"}

        if safe_path.exists() and not overwrite:
            return {"status": "error", "error": f"File '{sec_filename}' already exists and overwrite is false"}

        os.makedirs(safe_path.parent, exist_ok=True)
        file_storage.save(str(safe_path))
        self._catalog_changes([safe_path])

        wh = self._store_of(safe_path)
        rel = safe_path.relative_to(store_root(wh))
        mount, pid, _ = parse_warehouse_rel_path(rel, store_root(wh))
        return {
            "status": "success",
            "file_name": sec_filename,
            "warehouse_mount": mount,
            "project_id": pid,
            "store": wh["id"],
            "relative_path": str(rel),
            "file_path": str(safe_path),
            "file_size_bytes": safe_path.stat().st_size,
            "format": safe_path.suffix.lower().lstrip("."),
        }

    def write_warehouse_text(self, filename: str, content: str, mode: str = "overwrite", store: Optional[str] = None) -> Dict[str, Any]:
        """Writes or appends raw text / JSON / CSV content into a Warehouse store."""
        safe_path = self.warehouse_write_path(filename, store)
        if not safe_path:
            return {"status": "error", "error": "Path traversal detected or invalid filename"}

        os.makedirs(safe_path.parent, exist_ok=True)
        write_mode = "a" if mode == "append" else "w"
        with open(safe_path, write_mode, encoding="utf-8") as f:
            f.write(content)

        self._catalog_changes([safe_path])
        wh = self._store_of(safe_path)
        rel = safe_path.relative_to(store_root(wh))
        return {
            "status": "success",
            "file_name": safe_path.name,
            "store": wh["id"],
            "relative_path": str(rel),
            "file_path": str(safe_path),
            "bytes_written": len(content.encode("utf-8")),
            "file_size_bytes": safe_path.stat().st_size,
            "mode": mode,
        }

    def get_table_preview(
        self,
        table_name: str,
        limit: int = 50,
        offset: int = 0,
        columns: Optional[List[str]] = None,
        project_id: Optional[str] = None,
        tier: str = "silver",
    ) -> Dict[str, Any]:
        """Fetches schema and preview rows from a DuckLake table via DuckDB SQL."""
        dl = self._get_ducklake_source(tier)
        pid, schema_name = self._project_to_schema(project_id)
        sanitized_table = self.sanitize_table_name(table_name)
        fq_table = f"{_quote_ident(dl['id'])}.{_quote_ident(schema_name)}.{_quote_ident(sanitized_table)}"

        conn = self._get_conn()
        exists = (
            conn.execute(
                f"""
                SELECT 1 FROM duckdb_tables()
                WHERE database_name = {_quote_lit(dl['id'])}
                  AND schema_name = {_quote_lit(schema_name)}
                  AND table_name = {_quote_lit(sanitized_table)};
                """
            ).fetchone()
            is not None
        )
        if not exists:
            return {"status": "error", "error": f"Table '{dl['id']}.{schema_name}.{sanitized_table}' does not exist"}

        limit = min(max(1, limit), 500)
        offset = max(0, offset)
        try:
            col_sql = ", ".join(_quote_ident(c) for c in columns) if columns else "*"
            schema_rows = conn.execute(f"DESCRIBE {fq_table};").fetchall()
            schema_info = [{"name": r[0], "type": str(r[1])} for r in schema_rows]
            total_rows = conn.execute(f"SELECT count(*) FROM {fq_table};").fetchone()[0]

            preview_res = conn.execute(f"SELECT {col_sql} FROM {fq_table} LIMIT {limit} OFFSET {offset};")
            preview_cols = [d[0] for d in preview_res.description]
            preview_types = [str(d[1]) for d in preview_res.description]

            rows = format_rows(preview_res.fetchall())

            return {
                "status": "success",
                "catalog": dl["id"],
                "tier": dl["tier"],
                "schema_name": schema_name,
                "project_id": pid,
                "table_name": sanitized_table,
                "total_rows": total_rows,
                "limit": limit,
                "offset": offset,
                "schema": schema_info,
                "columns": preview_cols,
                "types": preview_types,
                "rows": rows,
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def parquet_rows(self, path: str) -> int:
        """The number of rows in a Parquet file."""
        return self._get_conn().execute(f"SELECT count(*) FROM read_parquet({_quote_lit(path)});").fetchone()[0]

    def export_table_to(self, path: str, table_name: str, project_id: Optional[str] = None, tier: str = "silver") -> Optional[str]:
        """Writes a consistent snapshot of a DuckLake table to a Parquet file. Returns an error, or None."""
        dl = self._get_ducklake_source(tier)
        _, schema_name = self._project_to_schema(project_id)
        sanitized_table = self.sanitize_table_name(table_name)
        fq_table = f"{_quote_ident(dl['id'])}.{_quote_ident(schema_name)}.{_quote_ident(sanitized_table)}"

        conn = self._get_conn()
        exists = (
            conn.execute(
                f"""
                SELECT 1 FROM duckdb_tables()
                WHERE database_name = {_quote_lit(dl['id'])}
                  AND schema_name = {_quote_lit(schema_name)}
                  AND table_name = {_quote_lit(sanitized_table)};
                """
            ).fetchone()
            is not None
        )
        if not exists:
            return f"Table '{dl['id']}.{schema_name}.{sanitized_table}' does not exist"
        try:
            conn.execute(f"COPY (SELECT * FROM {fq_table}) TO {_quote_lit(path)} (FORMAT PARQUET, COMPRESSION ZSTD);")
        except Exception as e:
            return str(e)
        return None

    def export_table_parquet(
        self,
        table_name: str,
        project_id: Optional[str] = None,
        tier: str = "silver",
    ) -> Tuple[Optional[bytes], Optional[str]]:
        """Exports a consistent snapshot of a DuckLake table to Parquet bytes via DuckDB SQL."""
        fd, tmp_path = tempfile.mkstemp(prefix="ducklake_export_", suffix=".parquet", dir=str(self.staging_dir))
        os.close(fd)
        try:
            error = self.export_table_to(tmp_path, table_name, project_id, tier)
            return (None, error) if error else (Path(tmp_path).read_bytes(), None)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def read_warehouse_preview(self, filename: str, max_lines: int = 100, store: Optional[str] = None) -> Dict[str, Any]:
        """Reads a preview or structured view of a raw Bronze warehouse file."""
        safe_path = self._find_warehouse_file(filename, store)
        if not safe_path:
            return {"status": "error", "error": self.not_found(filename, store)}
        return self.preview_file(safe_path, max_lines)

    def preview_file(self, safe_path: Path, max_lines: int = 100) -> Dict[str, Any]:
        ext = safe_path.suffix.lower()
        file_size = safe_path.stat().st_size
        max_lines = min(max(1, max_lines), 1000)

        wh = self._store_of(safe_path)
        rel_str = str(safe_path.relative_to(store_root(wh)))

        text_exts = {
            ".csv", ".tsv", ".json", ".jsonl", ".txt", ".log", ".xml", ".yaml",
            ".yml", ".sql", ".md", ".mbox", ".env", ".conf", ".ini", ".sh",
            ".bash", ".cfg", ".toml", ".properties",
        }
        if ext in text_exts or ext == "":
            try:
                lines = []
                with open(safe_path, "r", encoding="utf-8", errors="replace") as f:
                    for _ in range(max_lines):
                        line = f.readline()
                        if not line:
                            break
                        lines.append(line.rstrip("\r\n"))
                return {
                    "status": "success",
                    "file_name": safe_path.name,
                    "store": wh["id"],
                    "relative_path": rel_str,
                    "file_size_bytes": file_size,
                    "format": ext.lstrip(".") or "text",
                    "is_binary": False,
                    "lines_returned": len(lines),
                    "content_preview": lines,
                }
            except Exception as e:
                return {"status": "error", "error": f"Failed to read text preview: {e}"}

        return {
            "status": "success",
            "file_name": safe_path.name,
            "store": wh["id"],
            "relative_path": rel_str,
            "file_size_bytes": file_size,
            "format": ext.lstrip("."),
            "is_binary": True,
            "message": f"Binary file: download directly via /warehouse/files/{rel_str}",
        }

    def get_warehouse_categories(self) -> List[Dict[str, Any]]:
        """Aggregates Bronze raw files by category (the project's folder)."""
        categories = []
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT
                            COALESCE(category, 'default/general') AS cat_name, source_id,
                            count(*) AS file_count,
                            COALESCE(sum(file_size_bytes), 0) AS total_bytes,
                            array_agg(DISTINCT file_format) FILTER (WHERE file_format IS NOT NULL) AS formats
                        FROM warehouse.raw_files
                        GROUP BY category, source_id
                        ORDER BY cat_name ASC, source_id ASC;
                        """
                    )
                    roots = {w["id"]: w["path"] for w in self.warehouse_sources}
                    for cat_name, store, *r in cur.fetchall():
                        dir_path = "" if cat_name == "default/general" else cat_name
                        categories.append({
                            "category": cat_name,
                            "store": store,
                            "directory": f"{roots.get(store, self.warehouse_dir)}/{dir_path}".rstrip("/"),
                            "relative_directory": dir_path or ".",
                            "file_count": int(r[0] or 0),
                            "total_size_bytes": int(r[1] or 0),
                            "formats": [f for f in (r[2] or []) if f],
                        })
        except Exception as e:
            logger.debug(f"Failed to fetch warehouse categories: {e}")
        return categories

    def search_warehouse_files(
        self,
        query: str = "",
        category: Optional[str] = None,
        format_filter: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
        store: Optional[str] = None,
        projects: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Performs recursive search across all Bronze raw warehouse files, or those of some projects."""
        conditions = []
        params: List[Any] = []
        if projects is not None:
            conditions.append("project_id = ANY(%s)")
            params.append(sorted(projects))

        if query:
            clean_q = f"%{query.strip()}%"
            conditions.append("(file_name ILIKE %s OR relative_path ILIKE %s OR file_path ILIKE %s OR category ILIKE %s OR warehouse_mount ILIKE %s)")
            params.extend([clean_q, clean_q, clean_q, clean_q, clean_q])
        if category and category.lower() != "all":
            conditions.append("category = %s")
            params.append(category.strip())
        if format_filter and format_filter.lower() != "all":
            conditions.append("LOWER(file_format) = %s")
            params.append(format_filter.strip().lstrip(".").lower())

        if store and store.lower() != "all":
            conditions.append("source_id = %s")
            params.append(_sanitize_ident(store, "wh"))

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        limit = min(max(1, limit), 1000)
        offset = max(0, offset)

        files = []
        total_count = 0
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(f"SELECT count(*) FROM warehouse.raw_files {where_clause};", tuple(params))
                    total_count = cur.fetchone()[0]
                    cur.execute(
                        f"""
                        SELECT file_name, relative_path, category, project_id, warehouse_mount,
                               file_format, file_size_bytes, status, schema_info, last_scanned, file_path, source_id
                        FROM warehouse.raw_files
                        {where_clause}
                        ORDER BY category ASC, relative_path ASC, file_name ASC
                        LIMIT %s OFFSET %s;
                        """,
                        tuple(params + [limit, offset]),
                    )
                    for r in cur.fetchall():
                        files.append({
                            "file_name": r[0],
                            "relative_path": r[1] or r[0],
                            "category": r[2] or "default/general",
                            "project_id": r[3] or "default",
                            "warehouse_mount": r[4] or "default",
                            "format": r[5] or "unknown",
                            "file_size_bytes": r[6] or 0,
                            "status": r[7] or "raw",
                            "schema": r[8] if isinstance(r[8], list) else (json.loads(r[8]) if r[8] else []),
                            "last_scanned": r[9].isoformat() if r[9] else None,
                            "file_path": r[10],
                            "store": r[11] or "default",
                        })
        except Exception as e:
            logger.error(f"Failed to search warehouse files: {e}")
            return {"status": "error", "error": str(e), "files": [], "total_count": 0}

        return {
            "status": "success",
            "query": query,
            "category": category,
            "format": format_filter,
            "total_count": total_count,
            "limit": limit,
            "offset": offset,
            "files": files,
        }

    # ==========================================================================
    # Projects and folders, for the viewer and the upload clients
    # ==========================================================================
    def project_folder(self, project_id: str) -> Optional[str]:
        """Where new files of a project go, such as personal, or None for 'default', which has no folder."""
        if project_id == "default":
            return None
        return next(iter(owned_folders(project_id)), project_id)

    def warehouse_projects(self) -> List[Dict[str, Any]]:
        """The projects, with their files: Personal first, the rest by name, and 'default' last."""
        with self.get_pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT p.project_id, p.display_name, p.description, COALESCE(f.n, 0), COALESCE(f.bytes, 0)
                    FROM warehouse.projects p
                    LEFT JOIN (SELECT project_id, count(*) AS n, sum(file_size_bytes) AS bytes
                               FROM warehouse.raw_files GROUP BY project_id) f USING (project_id);
                    """
                )
                rows = cur.fetchall()
        found = {r[0]: r for r in rows}
        found.setdefault(PERSONAL_PROJECT, (PERSONAL_PROJECT, "Personal", "Files that belong to no project", 0, 0))
        projects = [{
            "project_id": pid, "name": "Other files" if pid == "default" else (name or pid), "description": description or "",
            "file_count": int(n), "size_bytes": int(size), "folder": self.project_folder(pid),
        } for pid, name, description, n, size in found.values()]
        return sorted(projects, key=lambda p: (p["project_id"] != PERSONAL_PROJECT, p["project_id"] == "default", p["name"].lower()))

    def browse_warehouse(
        self, project_id: str, path: str = "", query: str = "", kinds: Optional[Iterable[str]] = None,
        limit: int = 200, offset: int = 0,
    ) -> Dict[str, Any]:
        """
        One folder of a project, as its subfolders and files, or with a query or kinds of files the matching
        files anywhere below it. At the top a project's single folder, such as MailBoxData, is opened at once.
        """
        project_id = "default" if project_id == "default" else _sanitize_ident(project_id, "p")
        path = path.strip("/")
        opening = not path and offset == 0
        limit, offset = min(max(1, limit), 500), max(0, offset)
        search = bool(query or kinds)
        columns = "file_name, relative_path, file_format, file_size_bytes, last_scanned, source_id, file_path"
        with self.get_pg_connection() as conn:
            with conn.cursor() as cur:
                for _ in range(8):
                    prefix = f"{path}/" if path else ""
                    where, params = ["project_id = %s"], [project_id]
                    if prefix:
                        where.append("starts_with(relative_path, %s)")
                        params.append(prefix)
                    if search:
                        if query:
                            where.append("strpos(lower(relative_path), %s) > 0")
                            params.append(query.lower())
                        if kinds:
                            where.append("lower(file_format) = ANY(%s)")
                            params.append(sorted(kinds))
                        folders = []
                    else:
                        cur.execute(
                            f"""
                            SELECT split_part(substr(relative_path, %s), '/', 1) AS name, count(*), sum(file_size_bytes)
                            FROM warehouse.raw_files WHERE {' AND '.join(where)} AND strpos(substr(relative_path, %s), '/') > 0
                            GROUP BY 1 ORDER BY 1;
                            """,
                            (len(prefix) + 1, *params, len(prefix) + 1),
                        )
                        folders = [{"name": r[0], "file_count": int(r[1]), "size_bytes": int(r[2] or 0)} for r in cur.fetchall()]
                        where.append("strpos(substr(relative_path, %s), '/') = 0")
                        params.append(len(prefix) + 1)
                    cur.execute(f"SELECT count(*) FROM warehouse.raw_files WHERE {' AND '.join(where)};", params)
                    total = cur.fetchone()[0]
                    if opening and not search and not total and len(folders) == 1 and prefix.count("/") < 2:
                        path = f"{prefix}{folders[0]['name']}"  # the project's only folder: open it
                        continue
                    break
                cur.execute(
                    f"SELECT {columns} FROM warehouse.raw_files WHERE {' AND '.join(where)}"
                    " ORDER BY relative_path, source_id LIMIT %s OFFSET %s;",
                    (*params, limit, offset),
                )
                files = [{
                    "name": r[0], "path": r[1], "format": r[2], "size_bytes": int(r[3] or 0),
                    "modified": r[4].isoformat() if r[4] else None, "store": r[5] or "default", "file_path": r[6],
                } for r in cur.fetchall()]
        return {"project_id": project_id, "path": path, "folders": folders, "files": files, "total_files": total,
                "offset": offset, "limit": limit}

    def viewer_file(self, path: str, store: Optional[str]) -> Optional[Path]:
        """A file by its exact path in a store, never a hidden one such as an unfinished upload."""
        if not path or any(part.startswith(".") for part in path.strip("/").split("/")):
            return None
        for wh in self._stores(store):
            if not store_online(wh):
                continue
            candidate = place_in_store(store_root(wh), path.strip("/"))
            if candidate and candidate.is_file():
                return candidate
        return None

    # ==========================================================================
    # Table & Project Lifecycle (SQL-Only for DuckLake, OS ops only for Bronze)
    # ==========================================================================
    def delete_table(
        self,
        table_name: str,
        project_id: Optional[str] = None,
        tier: str = "silver",
    ) -> Tuple[Dict[str, Any], int]:
        """Drops a DuckLake table via SQL DROP TABLE (never touches Parquet files directly)."""
        dl = self._get_ducklake_source(tier)
        _, schema_name = self._project_to_schema(project_id)
        sanitized = self.sanitize_table_name(table_name)
        fq_table = f"{_quote_ident(dl['id'])}.{_quote_ident(schema_name)}.{_quote_ident(sanitized)}"

        conn = self._get_conn()
        exists = (
            conn.execute(
                f"""
                SELECT 1 FROM duckdb_tables()
                WHERE database_name = {_quote_lit(dl['id'])}
                  AND schema_name = {_quote_lit(schema_name)}
                  AND table_name = {_quote_lit(sanitized)};
                """
            ).fetchone()
            is not None
        )
        if not exists:
            return {"status": "error", "error": f"Table '{dl['id']}.{schema_name}.{sanitized}' does not exist"}, 404

        try:
            conn.execute(f"DROP TABLE IF EXISTS {fq_table};")
            return {"status": "success", "message": f"Table '{dl['id']}.{schema_name}.{sanitized}' dropped"}, 200
        except Exception as e:
            logger.error(f"Failed to drop table {fq_table}: {e}")
            return {"status": "error", "error": str(e)}, 500

    def delete_warehouse_file(self, filename: str, store: Optional[str] = None) -> Tuple[Dict[str, Any], int]:
        """Deletes a raw Bronze file from the Warehouse and removes it from warehouse.raw_files."""
        return self._delete_bronze_file(self._find_warehouse_file(filename, store), filename, store)

    def delete_project_file(
        self, project_id: str, filename: str, mount: str = "default", store: Optional[str] = None
    ) -> Tuple[Dict[str, Any], int]:
        return self._delete_bronze_file(self.find_project_file(project_id, filename, mount, store), filename, store)

    def _delete_bronze_file(
        self, safe_path: Optional[Path], filename: str, store: Optional[str] = None
    ) -> Tuple[Dict[str, Any], int]:
        if not safe_path or not safe_path.is_file():
            return {"status": "error", "error": self.not_found(filename, store)}, 404
        self._check_writable(self._store_of(safe_path))
        try:
            full_str = str(safe_path)
            os.remove(safe_path)
            try:
                with self.get_pg_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute("DELETE FROM warehouse.raw_files WHERE file_path = %s;", (full_str,))
                        conn.commit()
            except Exception:
                pass
            self._forget_data_file(full_str)
            return {"status": "success", "message": f"File '{filename}' deleted"}, 200
        except Exception as e:
            logger.error(f"Failed to delete warehouse file {filename}: {e}")
            return {"status": "error", "error": str(e)}, 500

    @staticmethod
    def _lake_folder(lake: Optional[Path], schema: str) -> Optional[str]:
        return f"{lake}/{schema}" if lake else None

    def list_projects(self) -> List[Dict[str, Any]]:
        """Lists all registered projects combining DuckLake Silver/Gold tables and Bronze files."""
        dl_tables = self.list_ducklake_tables()
        by_proj_tables: Dict[str, List[Dict[str, Any]]] = {}
        for t in dl_tables:
            by_proj_tables.setdefault(t["project_id"], []).append(t)

        projects = []
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT
                            p.project_id,
                            p.display_name,
                            p.description,
                            p.created_at,
                            COALESCE(w.file_count, 0) AS raw_files_count,
                            COALESCE(w.total_warehouse_bytes, 0) AS total_warehouse_bytes
                        FROM warehouse.projects p
                        LEFT JOIN (
                            SELECT project_id, count(*) AS file_count, sum(file_size_bytes) AS total_warehouse_bytes
                            FROM warehouse.raw_files GROUP BY project_id
                        ) w ON p.project_id = w.project_id
                        ORDER BY p.project_id ASC;
                        """
                    )
                    for r in cur.fetchall():
                        pid = r[0]
                        t_list = by_proj_tables.get(pid, [])
                        parquet_b = sum(int(t.get("file_size_bytes") or 0) for t in t_list)
                        total_rows = sum(int(t.get("row_count") or 0) for t in t_list)
                        wh_b = int(r[5] or 0)
                        schema_dir = "main" if pid == "default" else pid
                        projects.append({
                            "project_id": pid,
                            "display_name": r[1] or pid,
                            "description": r[2] or "",
                            "created_at": r[3].isoformat() if r[3] else None,
                            "tables_count": len(t_list),
                            "total_rows": total_rows,
                            "parquet_bytes": parquet_b,
                            "raw_files_count": int(r[4] or 0),
                            "warehouse_bytes": wh_b,
                            "total_bytes": parquet_b + wh_b,
                            "silver_dir": self._lake_folder(self.silver_dir, schema_dir),
                            "gold_dir": self._lake_folder(self.gold_dir, schema_dir),
                            "warehouse_dir": self._shown_project_dir(pid),
                        })
        except Exception as e:
            logger.debug(f"Failed to list projects from PG: {e}")
        return projects

    def create_project(self, project_id: str, display_name: Optional[str] = None, description: Optional[str] = None,
                       lake: bool = True, warehouse: bool = True) -> Dict[str, Any]:
        """
        Registers a project partition and creates its DuckLake schemas in Silver & Gold. Every upload does this,
        so a project that is there already keeps its name and description where none is given.
        Without lake or warehouse that part isn't made yet; the first upload to it does so.
        """
        sanitized_id = self.sanitize_table_name(project_id)
        if not sanitized_id:
            return {"status": "error", "error": "Invalid project_id"}

        pid, schema_name = self._project_to_schema(sanitized_id)
        name = (display_name or "").strip() or None
        display, about = name or pid, description or ""

        conn = self._get_conn()
        for dl in self.ducklake_sources if lake else []:
            self._ensure_project_schema(conn, dl["id"], schema_name)

        if pid != "default" and warehouse:
            stores = self._stores(None, pid)
            store = stores[0]
            if store_online(store) and not store["read_only"] and not any(self._project_dir(w, pid).is_dir() for w in stores):
                self._project_dir(store, pid).mkdir(parents=True, exist_ok=True)

        try:
            with self.get_pg_connection() as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO warehouse.projects AS p (project_id, display_name, description, updated_at)
                        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (project_id) DO UPDATE SET
                            display_name = COALESCE(%s, p.display_name),
                            description = COALESCE(%s, p.description),
                            updated_at = CURRENT_TIMESTAMP
                        RETURNING display_name, description;
                        """,
                        (pid, display, about, name, description),
                    )
                    display, about = cur.fetchone()
                    pg_conn.commit()
        except Exception as e:
            logger.debug(f"PG project insert deferred: {e}")

        return {
            "status": "success",
            "project_id": pid,
            "schema_name": schema_name,
            "display_name": display,
            "description": about,
            "silver_dir": self._lake_folder(self.silver_dir, schema_name),
            "gold_dir": self._lake_folder(self.gold_dir, schema_name),
            "warehouse_dir": self._shown_project_dir(pid),
        }

    def get_project(self, project_id: str, files_limit: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Retrieves project details, Silver/Gold tables, and Bronze raw files (the first files_limit, if given)."""
        pid, schema_name = self._project_to_schema(project_id)
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT project_id, display_name, description, created_at, updated_at
                        FROM warehouse.projects WHERE project_id = %s;
                        """,
                        (pid,),
                    )
                    p_row = cur.fetchone()
                    if not p_row:
                        return None

                    tables = self.list_ducklake_tables(project_id=pid)

                    cur.execute(
                        """
                        SELECT file_name, file_format, file_size_bytes, file_path, last_scanned,
                               relative_path, category, warehouse_mount, source_id
                        FROM warehouse.raw_files WHERE project_id = %s ORDER BY relative_path ASC, file_name ASC
                        LIMIT %s;
                        """,
                        (pid, files_limit),
                    )
                    raw_files = [
                        {
                            "file_name": r[0],
                            "file_format": r[1],
                            "file_size_bytes": r[2],
                            "file_path": r[3],
                            "last_scanned": r[4].isoformat() if r[4] else None,
                            "relative_path": r[5] or r[0],
                            "category": r[6] or "default/general",
                            "warehouse_mount": r[7] or "default",
                            "store": r[8] or "default",
                        }
                        for r in cur.fetchall()
                    ]
                    cur.execute(
                        "SELECT count(*), COALESCE(sum(file_size_bytes), 0) FROM warehouse.raw_files WHERE project_id = %s;",
                        (pid,),
                    )
                    files_count, files_bytes = cur.fetchone()

                    return {
                        "project_id": p_row[0],
                        "schema_name": schema_name,
                        "display_name": p_row[1],
                        "description": p_row[2],
                        "created_at": p_row[3].isoformat() if p_row[3] else None,
                        "updated_at": p_row[4].isoformat() if p_row[4] else None,
                        "tables": tables,
                        "raw_files": raw_files,
                        "folders": sorted(f for f, owner in project_folders().items() if owner == pid),
                        "stats": {
                            "tables_count": len(tables),
                            "raw_files_count": files_count,
                            "total_rows": sum(t.get("row_count") or 0 for t in tables),
                            "total_bytes": sum(t.get("file_size_bytes") or 0 for t in tables)
                            + int(files_bytes),
                        },
                    }
        except Exception as e:
            logger.error(f"Failed to get project {pid}: {e}")
            return None

    def delete_project(self, project_id: str, purge_files: bool = False) -> Tuple[Dict[str, Any], int]:
        """Deletes a project partition; drops DuckLake schemas via SQL if purge_files=True."""
        pid, schema_name = self._project_to_schema(project_id)
        if pid == "default":
            return {"status": "error", "error": "The 'default' project cannot be deleted."}, 400
        owned = [f for f, owner in project_folders().items() if owner == pid]
        if purge_files and owned:
            return {
                "status": "error",
                "error": f"Project '{pid}' owns the Warehouse folder(s) {', '.join(owned)}. "
                         "Remove them from storage.project_folders in server.yaml first.",
            }, 409

        kept = [w["id"] for w in self.warehouse_sources if w["read_only"] or not store_online(w)] if purge_files else []

        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    if kept:
                        cur.execute(
                            "SELECT DISTINCT source_id FROM warehouse.raw_files WHERE project_id = %s AND source_id = ANY(%s);",
                            (pid, kept),
                        )
                        if blocked := [r[0] for r in cur.fetchall()]:
                            return {
                                "status": "error",
                                "error": f"Project '{pid}' has files in Warehouse store(s) that are offline or read-only: "
                                         f"{', '.join(blocked)}. Nothing was deleted.",
                            }, 409
                    cur.execute("DELETE FROM warehouse.projects WHERE project_id = %s;", (pid,))
                    if purge_files:
                        cur.execute("DELETE FROM warehouse.raw_files WHERE project_id = %s;", (pid,))
                    else:
                        cur.execute("UPDATE warehouse.raw_files SET project_id = 'default' WHERE project_id = %s;", (pid,))
                    conn.commit()

            if purge_files:
                duck_conn = self._get_conn()
                for dl in self.ducklake_sources:
                    duck_conn.execute(f"DROP SCHEMA IF EXISTS {_quote_ident(dl['id'])}.{_quote_ident(schema_name)} CASCADE;")
                for store in self.warehouse_sources:
                    if store["id"] not in kept:
                        for folder in (self._project_dir(store, pid), self._old_project_dir(store, pid)):
                            if not is_mount(store_root(store), folder.name) or folder.parent != store_root(store):
                                shutil.rmtree(folder, ignore_errors=True)
                self.scan_and_sync()

            return {"status": "success", "message": f"Project '{pid}' deleted", "purged": purge_files}, 200
        except Exception as e:
            logger.error(f"Failed to delete project {pid}: {e}")
            return {"status": "error", "error": str(e)}, 500
