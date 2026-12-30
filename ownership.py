"""
Which server owns the lake in a PostgreSQL database.

Two servers with the same database would damage each other's records: each scan removes the entries of
Warehouse files it can't find, and maintenance deletes lake files. So the first server to start claims the
database, and others refuse to start with it.

Moving the lake to another machine, with the lake server stopped on both:
    old machine:  python ownership.py release
                  copy the lake folders to the same paths on the new machine
    new machine:  python ownership.py take      (checks first that every lake file is there)
"""

import argparse
import ipaddress
import logging
import os
import socket
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import DuckLake

logger = logging.getLogger("DuckLake")

POSTGRES_WAIT_SECONDS = 80  # less than gunicorn's --timeout, which would stop the start halfway


class NotOwner(RuntimeError):
    """This server must not use the lake."""


def server_id(config: Dict[str, Any], create: bool = True) -> Optional[str]:
    """This server's own id, kept next to its other local data."""
    path = Path(config["storage"]["db_cache_dir"]) / "server_id"
    if not path.exists():
        if not create:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(path, "x", encoding="utf-8") as f:
                f.write(uuid.uuid4().hex)
        except FileExistsError:
            pass
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise RuntimeError(f"{path} is empty")
    return value


def is_remote(host: str) -> bool:
    host = host.strip()
    if not host or host.startswith("/") or host.lower() == "localhost":
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def wait_for_postgres(config: Dict[str, Any], seconds: float = POSTGRES_WAIT_SECONDS):
    """
    Waits for a PostgreSQL server on another machine, which may start more slowly than this one after a
    power cut. Raises when it stays away, so that systemd tries again. A local one is started by systemd first.
    """
    if DuckLake.psycopg is None or not is_remote(str(config["postgres"].get("host") or "")):
        return
    info = DuckLake.build_pg_conninfo(config)
    end, told = time.monotonic() + seconds, False
    while True:
        try:
            DuckLake.psycopg.connect(info, connect_timeout=5).close()
            return
        except DuckLake.psycopg.Error as e:
            if time.monotonic() > end:
                raise RuntimeError(f"PostgreSQL on {config['postgres']['host']} is not available: {e}") from e
            if not told:
                logger.warning(f"Waiting for PostgreSQL on {config['postgres']['host']}: {e}")
                told = True
        time.sleep(2)


def _prepare(cur):
    cur.execute("CREATE SCHEMA IF NOT EXISTS warehouse;")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS warehouse.lake_owner (
            only_row BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (only_row),
            server_id TEXT,  -- NULL after a release, until a server takes it
            hostname TEXT NOT NULL,
            changed_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)


def owner(cur) -> Optional[Tuple]:
    """(server id, host name, since), or None if no server has claimed the database yet."""
    cur.execute("SELECT server_id, hostname, changed_at FROM warehouse.lake_owner;")
    return cur.fetchone()


def _lake_files(cur, schema: str) -> List[Tuple[str, int]]:
    """Path and size of every file the catalog in this schema needs."""
    cur.execute("SELECT to_regclass(%s)::text;", (f'"{schema}".ducklake_data_file',))
    if cur.fetchone()[0] is None:
        return []
    q = DuckLake._quote_ident(schema)
    cur.execute(f"SELECT value FROM {q}.ducklake_metadata WHERE key = 'data_path' AND scope IS NULL;")
    row = cur.fetchone()
    root = row[0] if row else ""
    files = []
    for table in ("ducklake_data_file", "ducklake_delete_file"):
        # Tables and schemas can have rows for several versions; the path is the same in all of them
        cur.execute(f"""
            SELECT f.path, f.path_is_relative, f.file_size_bytes, t.path, t.path_is_relative, s.path, s.path_is_relative
            FROM {q}.{table} f
            JOIN (SELECT DISTINCT ON (table_id) * FROM {q}.ducklake_table ORDER BY table_id, begin_snapshot DESC) t USING (table_id)
            JOIN (SELECT DISTINCT ON (schema_id) * FROM {q}.ducklake_schema ORDER BY schema_id, begin_snapshot DESC) s
                ON s.schema_id = t.schema_id;
        """)
        for path, relative, size, t_path, t_relative, s_path, s_relative in cur.fetchall():
            if relative:
                path = (t_path or "") + path
                if t_relative:
                    path = (s_path or "") + path
                    if s_relative:
                        path = root + path
            files.append((path, size))
    return files


def missing_files(cur, config: Dict[str, Any]) -> Tuple[List[str], int]:
    """Local lake files that are gone or have another size than the catalog says, and how many it has."""
    missing, total = [], 0
    for source in DuckLake.normalize_storage_config(config)[1]:
        if source.get("catalog_uri"):  # has a catalog of its own, outside this database
            continue
        for path, size in _lake_files(cur, source["meta_schema"]):
            if DuckLake._is_uri(path):
                continue
            total += 1
            if not os.path.isfile(path) or os.path.getsize(path) != size:
                missing.append(path)
    return missing, total


def claim(config: Dict[str, Any]):
    """Makes this server the owner if the database has none. Raises NotOwner if it belongs to another one."""
    if DuckLake.psycopg is None:
        return
    try:
        me = server_id(config)
    except OSError as e:
        raise NotOwner(f"This server can't keep its id in storage.db_cache_dir: {e}") from e
    with DuckLake.get_pg_connection(config) as conn:
        with conn.cursor() as cur:
            _prepare(cur)
            row = owner(cur)
            if row is None:
                # A lake from before there were owners. Without its files this is the wrong machine, or a drive is missing.
                missing, total = missing_files(cur, config)
                if total and len(missing) == total:
                    raise NotOwner(f"None of the {total} files of this lake are on this machine. Is the drive mounted, "
                                   "and is this the right PostgreSQL database?")
                cur.execute("INSERT INTO warehouse.lake_owner (server_id, hostname) VALUES (%s, %s) ON CONFLICT DO NOTHING;",
                            (me, socket.gethostname()))
                row = owner(cur)
        conn.commit()
    if row[0] is None:
        raise NotOwner(f"The lake was released by {row[1]}. To use it on this machine, run: python ownership.py take")
    if row[0] != me:
        raise NotOwner(f"The lake in this PostgreSQL database belongs to the server {row[1]}. Use another database "
                       "(postgres.dbname), or move the lake here as described in docs/13-two-machines.md.")


def release(config: Dict[str, Any]) -> str:
    me = server_id(config, create=False)
    try:
        socket.create_connection(("127.0.0.1", int(config["server"]["port"])), timeout=2).close()
        raise NotOwner("The lake server is still running here. Stop it first: sudo systemctl stop ducklakehouse")
    except OSError:
        pass
    with DuckLake.get_pg_connection(config) as conn:
        with conn.cursor() as cur:
            _prepare(cur)
            cur.execute("UPDATE warehouse.lake_owner SET server_id = NULL, hostname = %s, changed_at = now() WHERE server_id = %s;",
                        (socket.gethostname(), me))
            done = cur.rowcount
        conn.commit()
    if not done:
        raise NotOwner("This server does not own the lake.")
    return "Released. Copy the lake folders to the new machine, then run there: python ownership.py take"


def take(config: Dict[str, Any], force: bool = False) -> str:
    """force: also from a server that did not release it, because it is broken or gone."""
    me = server_id(config)
    with DuckLake.get_pg_connection(config) as conn:
        with conn.cursor() as cur:
            _prepare(cur)
            cur.execute("LOCK TABLE warehouse.lake_owner IN EXCLUSIVE MODE;")
            row = owner(cur)
            if row and row[0] == me:
                return "This server already owns the lake."
            if row and row[0] and not force:
                raise NotOwner(f"The lake belongs to {row[1]}. Stop its lake server and run there: python ownership.py release\n"
                               "Only if that machine is broken: python ownership.py take --force")
            if row is None and not force:
                raise NotOwner("No server has claimed this lake yet. Start the current version of DuckLakeHouse once on the "
                               "machine that has it, then release it there.")
            missing, total = missing_files(cur, config)
            if missing:
                raise NotOwner(f"{len(missing)} of {total} lake files are missing here or not complete, such as {missing[0]}")
            cur.execute("""
                INSERT INTO warehouse.lake_owner (server_id, hostname) VALUES (%s, %s)
                ON CONFLICT (only_row) DO UPDATE SET server_id = EXCLUDED.server_id, hostname = EXCLUDED.hostname, changed_at = now();
            """, (me, socket.gethostname()))
        conn.commit()
    return f"This server owns the lake now. All {total} lake files are here."


def status(config: Dict[str, Any]) -> str:
    with DuckLake.get_pg_connection(config) as conn:
        with conn.cursor() as cur:
            _prepare(cur)
            row = owner(cur)
            missing, total = missing_files(cur, config)
        conn.commit()
    if row is None:
        text = "No server has claimed this lake yet."
    elif row[0] is None:
        text = f"Released by {row[1]} on {row[2]:%Y-%m-%d %H:%M}."
    else:
        here = " (this server)" if row[0] == server_id(config, create=False) else ""
        text = f"Owned by {row[1]}{here} since {row[2]:%Y-%m-%d %H:%M}."
    return f"{text}\nLake files on this machine: {total - len(missing)} of {total}"


def main() -> int:
    import server_config

    parser = argparse.ArgumentParser(description="Shows or changes which server owns the lake.")
    parser.add_argument("action", choices=["status", "release", "take"])
    parser.add_argument("--force", action="store_true", help="take it from a server that is broken or gone")
    args = parser.parse_args()
    server_config.load_dotenv_file()
    config = server_config.load_server_config()
    try:
        print(take(config, args.force) if args.action == "take" else release(config) if args.action == "release" else status(config))
        return 0
    except NotOwner as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        DuckLake.close_pg_pool()


if __name__ == "__main__":
    sys.exit(main())
