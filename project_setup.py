"""
What a new project gets besides its folders: a PostgreSQL database with an account of its own, an API key,
and the .env lines its app needs. Used by POST /projects/setup.

Database and account have the project's name, and the account belongs to APP_GROUP. One line in pg_hba.conf
therefore lets every project's app in, each to its own database:

    host    sameuser        +project_apps   10.0.2.0/24             scram-sha-256
"""

import ipaddress
import logging
import secrets
import socket
from datetime import datetime
from typing import Any, Dict, List, Optional

import DuckLake

logger = logging.getLogger("DuckLake-Projects")

APP_GROUP = "project_apps"
RESERVED = {"default", "main", "public", "postgres", APP_GROUP}


class SetupError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _connect(config: Dict[str, Any], dbname: Optional[str] = None):
    """A connection of its own, as CREATE DATABASE can't run in the pool's transactions."""
    if DuckLake.psycopg is None:
        raise SetupError("This server has no PostgreSQL driver (psycopg).", 503)
    options = {"dbname": dbname} if dbname else {}
    try:
        return DuckLake.psycopg.connect(DuckLake.build_pg_conninfo(config), autocommit=True, **options)
    except DuckLake.psycopg.OperationalError as e:
        logger.error(f"PostgreSQL does not answer: {e}")
        raise SetupError("PostgreSQL does not answer. See the server's log.", 503)


def check_name(name: str):
    """The name of a new project, which a PostgreSQL database and account may get too."""
    if name in RESERVED or name.startswith(("pg_", "template")):
        raise SetupError(f"'{name}' is reserved. Choose another project name.")


def check_database(config: Dict[str, Any], name: str, pgvector: bool):
    """Raises SetupError if the database can't be made, before anything is changed."""
    with _connect(config) as conn:
        for kind, query in (("database", "SELECT 1 FROM pg_database WHERE datname = %s"),
                            ("account", "SELECT 1 FROM pg_roles WHERE rolname = %s")):
            if conn.execute(query, (name,)).fetchone():
                raise SetupError(f"PostgreSQL already has the {kind} '{name}'. It was left as it is.", 409)
        if pgvector and not conn.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'").fetchone():
            raise SetupError("pgvector is not installed on the PostgreSQL server.", 409)


def create_database(config: Dict[str, Any], name: str, pgvector: bool) -> str:
    """
    Makes the database and an account that can only use that one. Returns the account's password.
    What was made is removed again if a step fails.
    """
    sql = DuckLake.psycopg.sql
    db = role = sql.Identifier(name)
    password = secrets.token_urlsafe(32)
    undo = []
    with _connect(config) as conn:
        try:
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (APP_GROUP,)).fetchone():
                conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(APP_GROUP)))
            # Hashed here, so that the password itself can't end up in PostgreSQL's log
            hashed = conn.pgconn.encrypt_password(password.encode(), name.encode(), b"scram-sha-256").decode()
            conn.execute(sql.SQL(
                "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD {} IN ROLE {}"
            ).format(role, sql.Literal(hashed), sql.Identifier(APP_GROUP)))
            undo.append(sql.SQL("DROP ROLE {}").format(role))
            conn.execute(sql.SQL("CREATE DATABASE {}").format(db))
            undo.append(sql.SQL("DROP DATABASE {}").format(db))
            conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(db))
            conn.execute(sql.SQL("GRANT CONNECT, TEMPORARY ON DATABASE {} TO {}").format(db, role))
            with _connect(config, name) as own:
                own.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(role))
                if pgvector:
                    own.execute("CREATE EXTENSION IF NOT EXISTS vector")
        except Exception as e:
            for statement in reversed(undo):
                try:
                    conn.execute(statement)
                except DuckLake.psycopg.Error as undo_error:
                    logger.error(f"Could not undo part of the setup of '{name}': {undo_error}")
            if isinstance(e, SetupError):
                raise
            logger.error(f"Could not make the database '{name}': {e}")
            raise SetupError(f"Could not make the PostgreSQL database '{name}'. See the server's log.", 500)
    return password


def drop_new_database(config: Dict[str, Any], name: str):
    """Only for a database that this request has just made, when a later step failed."""
    sql = DuckLake.psycopg.sql
    with _connect(config) as conn:
        conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
        conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


def _app_networks(config: Dict[str, Any]) -> List[Any]:
    """The networks of postgres.allowed_cidrs beyond this machine."""
    found = []
    for cidr in (config.get("postgres") or {}).get("allowed_cidrs") or []:
        try:
            network = ipaddress.ip_network(str(cidr), strict=False)
        except ValueError:
            continue
        if not network.is_loopback:
            found.append(network)
    return found


def _address_in(network) -> Optional[str]:
    """This machine's address in a network, or None. Connecting a UDP socket sends nothing."""
    family = socket.AF_INET6 if network.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.connect((str(next(iter(network.hosts()))), 9))
            address = s.getsockname()[0]
        return address if ipaddress.ip_address(address) in network else None
    except (OSError, ValueError, StopIteration):
        return None


def postgres_host(config: Dict[str, Any]) -> str:
    """The address where apps reach PostgreSQL. A host name may lead to Wi-Fi, where the port is closed."""
    pg = config.get("postgres") or {}
    if chosen := str(pg.get("apps_host") or "").strip():
        return chosen
    host = str(pg.get("host") or "").strip()
    if host and not host.startswith("/") and host not in {"localhost", "127.0.0.1", "::1"}:
        return host
    if str(pg.get("network_mode") or "").strip().lower() != "local":
        for network in _app_networks(config):
            if address := _address_in(network):
                return address
    return "127.0.0.1"


def access_notes(config: Dict[str, Any], host: str) -> List[str]:
    """What still keeps the app from its database, if anything."""
    pg = config.get("postgres") or {}
    notes = []
    if host == "127.0.0.1":
        notes.append("Only apps on the server itself reach PostgreSQL at 127.0.0.1. "
                     "Set postgres.apps_host in server.yaml if others can reach it at another address.")
    if str(pg.get("network_mode") or "").strip().lower() == "mtls":
        notes.append("This PostgreSQL also asks for a client certificate from the Local CA.")
    try:
        with _connect(config) as conn:
            allowed = conn.execute(
                "SELECT 1 FROM pg_hba_file_rules WHERE error IS NULL AND (%s = ANY(user_name)"
                " OR ('all' = ANY(user_name) AND type <> 'local' AND auth_method <> 'reject'"
                " AND address NOT IN ('127.0.0.1', '::1')))",
                (f"+{APP_GROUP}",)).fetchone()
    except (SetupError, DuckLake.psycopg.Error) as e:
        logger.warning(f"Could not read pg_hba.conf's rules: {e}")
        return notes + ["Could not check whether pg_hba.conf lets the app in."]
    if not allowed:
        networks = [str(n) for n in _app_networks(config)] if host != "127.0.0.1" else ["127.0.0.1/32"]
        line = f"host    sameuser        +{APP_GROUP}   {(networks or ['10.0.2.0/24'])[0]}             scram-sha-256"
        notes.append("pg_hba.conf doesn't let project accounts in yet. Add this line once, for all projects, "
                     f"and reload PostgreSQL: {line}")
    return notes


def env_block(project_id: str, base_url: str, api_key: Optional[str] = None,
              postgres: Optional[Dict[str, Any]] = None, lake: bool = True) -> str:
    """The lines for the app's .env file."""
    now = datetime.now().astimezone()
    lines = [f"# {now:%A, %B} {now.day}, {now:%Y at %I:%M %p %Z}: project {project_id} on DuckLakeHouse"]
    values: Dict[str, Any] = {}
    if lake:
        values.update(DUCKLAKE_BASE_URL=base_url.rstrip("/"), DUCKLAKE_PROJECT=project_id)
        if api_key:
            values["DUCKLAKE_API_KEY"] = api_key
    if postgres:
        values.update(PG_HOST=postgres["host"], PG_PORT=postgres["port"], PG_DB=postgres["database"],
                      PG_USER=postgres["user"], PG_PASSWORD=postgres["password"])
    return "\n".join(lines + [f'{name}="{value}"' for name, value in values.items()]) + "\n"
