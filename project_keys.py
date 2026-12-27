"""
API keys that are limited to some projects.

Such a key can use only the endpoints in check_request, and only for its projects: a new endpoint is refused
until it is added there. SQL is checked by QueryGuard, with an empty copy of the lake that has only the
tables of the key's projects. DuckDB plans every statement on that copy first, so a table of another project
doesn't exist, however the statement names it. A key without this limit is not affected by anything here.
"""

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

import duckdb

from DuckLake import _quote_ident, _quote_lit, _sanitize_ident, format_rows

logger = logging.getLogger("ducklake.project_keys")

# ------------------------------------------------------------------------------------------------- endpoints
# The project is in the address
_PROJECT_ENDPOINTS = {"project_upload", "project_table_endpoint", "project_file_endpoint", "project_files_archive",
                      "project_flush", "project_compact"}
# The project is in the request, and must be given
_PARAMETER_ENDPOINTS = {"ducklake_table_resource", "ducklake_table_download", "ducklake_upload", "ducklake_insert", "warehouse_upload"}
# These leave out other projects themselves, with g.projects
_FILTERING_ENDPOINTS = {
    "projects_collection", "ducklake_catalog", "ducklake_query", "medallion_sources",
    "warehouse_projects", "warehouse_browse", "warehouse_view", "warehouse_link", "warehouse_files_list",
    "warehouse_file_resource", "warehouse_write", "upload_start", "upload_finish", "upload_cancel",
}
# Nothing of any project is in these
_NEUTRAL_ENDPOINTS = {"get_status", "list_models", "chat_completions", "text_completions", "openai_embeddings", "detailed_models_endpoint",
                      "ollama_chat", "ollama_generate", "ollama_embed", "ollama_embeddings", "ollama_tags", "ollama_ps", "ollama_show",
                      "ollama_version", "ollama_pull"}


def clean_projects(value: Any) -> Optional[List[str]]:
    """The project IDs of a key as they are stored: a list, or None for a key without limits."""
    if value is None:
        return None
    if not isinstance(value, list) or not value or len(value) > 50:
        raise ValueError("'projects' must be a list of project IDs, or null for all projects")
    for project in value:
        if not isinstance(project, str) or _sanitize_ident(project, "p") != project or project in ("default", "main"):
            raise ValueError(f"'{project}' is not a project ID. 'default' is shared, so a key can't be limited to it")
    return sorted(set(value))


def allowed(projects: Optional[FrozenSet[str]], project_id: Any) -> bool:
    return projects is None or (isinstance(project_id, str) and bool(project_id.strip()) and _sanitize_ident(project_id, "p") in projects)


def check_request(projects: FrozenSet[str], request) -> Optional[str]:
    """Why a limited key can't make this request, or None. What an endpoint does with g.projects comes on top."""
    endpoint, view_args = request.endpoint, request.view_args or {}
    wrong = f"This API key only has access to the project{'s' if len(projects) > 1 else ''} {', '.join(sorted(projects))}."
    if endpoint == "project_item":
        if request.method == "DELETE":
            return "This API key is limited to some projects, and can't delete projects."
        return None if allowed(projects, view_args.get("project_id")) else wrong
    if endpoint in _PROJECT_ENDPOINTS:
        return None if allowed(projects, view_args.get("project_id")) else wrong
    if endpoint in _PARAMETER_ENDPOINTS:
        # Every place where the endpoint may look for it, so that they can't disagree
        given = request.args.getlist("project_id")
        if endpoint in ("ducklake_upload", "warehouse_upload"):
            given += request.form.getlist("project_id")
            if request.form.get("destination_path"):
                return "This API key is limited to some projects. Use /projects/<project_id>/files/<path> for a folder of your choice."
        if endpoint == "ducklake_insert":
            body = request.get_json(silent=True)
            if isinstance(body, dict) and body.get("project_id"):
                given.append(body["project_id"])
        if not given:
            return f"{wrong} Say which with project_id."
        return None if all(allowed(projects, p) for p in given) else wrong
    if endpoint in _FILTERING_ENDPOINTS | _NEUTRAL_ENDPOINTS:
        return None
    return "This API key is limited to some projects, and this request concerns the whole server."


# ------------------------------------------------------------------------------------------------------- SQL
class NotAllowed(Exception):
    pass


_S = duckdb.StatementType
_PLANNED = {_S.SELECT, _S.INSERT, _S.UPDATE, _S.DELETE, _S.MERGE_INTO}
_TRANSACTION = _S.TRANSACTION
_NAME = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'
_TARGET = rf"(?P<target>{_NAME}(?:\s*\.\s*{_NAME}){{0,2}})"
_START = r"\s*(?:(?:--[^\n]*(?:\n|$)|/\*.*?\*/)\s*)*"
# The planner is silent about a missing table with IF EXISTS, so what is changed is read from the statement itself
_CHANGES = {
    _S.CREATE: re.compile(rf"{_START}CREATE\s+(?:OR\s+REPLACE\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{_TARGET}(?=[\s(])", re.I | re.S),
    _S.ALTER: re.compile(rf"{_START}ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?{_TARGET}\s", re.I | re.S),
    _S.DROP: re.compile(rf"{_START}DROP\s+(?:TABLE|VIEW)\s+(?:IF\s+EXISTS\s+)?{_TARGET}\s*(?:CASCADE|RESTRICT)?\s*;?\s*\Z", re.I | re.S),
}
# What describes the lake is answered from the copy, which only knows the key's projects
_ABOUT_TABLES = {"DUCKDB_TABLES", "DUCKDB_COLUMNS", "DUCKDB_SCHEMAS", "DUCKDB_VIEWS", "DUCKDB_DATABASES", "DUCKDB_CONSTRAINTS",
                 "DUCKDB_INDEXES", "PRAGMA_TABLE_INFO", "PRAGMA_SHOW"}
_HARMLESS = {"SEQ_SCAN", "UNNEST", "RANGE", "GENERATE_SERIES", "REPEAT", "REPEAT_ROW", "JSON_EACH", "JSON_TREE"}
_LONG = 1000
_ANSWER_SECONDS = 10


def _split(target: str) -> List[str]:
    return [p[1:-1].replace('""', '"') if p.startswith('"') else p for p in re.findall(_NAME, target)]


def _shorter(value: Any) -> Any:
    """A parameter for planning, which only needs its type: a batch of embeddings can be many megabytes."""
    if isinstance(value, str) and len(value) > _LONG:
        return ""
    if isinstance(value, list) and len(value) > 1 and all(isinstance(v, str) for v in value):
        return [_shorter(value[0])]
    return value


def _nodes(plan: Any) -> List[Dict[str, Any]]:
    found, todo = [], [plan]
    while todo:
        node = todo.pop()
        if isinstance(node, list):
            todo.extend(node)
        else:
            found.append(node)
            todo.extend(node.get("children") or [])
    return found


class _Copy:
    """An empty lake with the tables of some projects. It can't reach files, the real lake or PostgreSQL."""

    def __init__(self, sources: List[str], projects: FrozenSet[str], columns: List[Tuple], views: set):
        self.lock = threading.Lock()
        self.conn = conn = duckdb.connect(config={"threads": 1, "memory_limit": "256MB"})
        self.functions = {r[0].upper() for r in conn.execute(
            "SELECT DISTINCT function_name FROM duckdb_functions() WHERE function_type IN ('table', 'table_macro', 'pragma')").fetchall()}
        for source in sources:
            conn.execute(f"ATTACH ':memory:' AS {_quote_ident(source)};")
            for project in sorted(projects):
                conn.execute(f"CREATE SCHEMA {_quote_ident(source)}.{_quote_ident(project)};")
        tables: Dict[Tuple[str, str, str], List[Tuple[str, str]]] = {}
        for source, schema, table, column, kind in columns:
            tables.setdefault((source, schema, table), []).append((_quote_ident(column), kind))
        for name, parts in tables.items():
            fq = ".".join(_quote_ident(p) for p in name)
            try:
                if name in views:
                    conn.execute(f"CREATE VIEW {fq} AS SELECT {', '.join(f'CAST(NULL AS {kind}) AS {c}' for c, kind in parts)} WHERE false;")
                else:
                    conn.execute(f"CREATE TABLE {fq} ({', '.join(f'{c} {kind}' for c, kind in parts)});")
            except duckdb.Error as e:  # limited keys can't use it then
                logger.warning(f"{'.'.join(name)} can't be used with limited API keys: {e}")
        # Without the optimizer, the plan shows everything that the statement names
        conn.execute("PRAGMA disable_optimizer; SET python_enable_replacements = false; "
                     "SET enable_external_access = false; SET lock_configuration = true;")


class QueryGuard:
    """Checks the SQL of limited keys, and answers their questions about tables and columns."""

    KEPT = 8  # copies, each for one set of projects

    def __init__(self, engine):
        self.engine = engine
        self._copies: "OrderedDict[FrozenSet[str], Tuple[Any, _Copy]]" = OrderedDict()
        self._lock = threading.Lock()

    def _version(self, conn) -> Tuple:
        """Changes with every change to the lake's schemas and tables, but not with their rows."""
        found = []
        for source in self.engine.ducklake_sources:
            in_postgres = not source.get("catalog_uri") or str(source["catalog_uri"]).startswith("ducklake:postgres:")
            meta = f"{_quote_ident('__ducklake_metadata_' + source['id'])}.{_quote_ident(source['meta_schema'] if in_postgres else 'main')}"
            found.append((source["id"], conn.execute(f"SELECT max(schema_version) FROM {meta}.ducklake_snapshot").fetchone()[0]))
        return tuple(found)

    def _copy(self, projects: FrozenSet[str]) -> _Copy:
        conn = self.engine._ensure_root_conn().cursor()
        try:
            version = self._version(conn)
            with self._lock:
                kept = self._copies.get(projects)
                if kept and kept[0] == version:
                    self._copies.move_to_end(projects)
                    return kept[1]
            sources = [s["id"] for s in self.engine.ducklake_sources]
            where = (f"WHERE database_name IN ({', '.join(map(_quote_lit, sources))}) "
                     f"AND schema_name IN ({', '.join(map(_quote_lit, sorted(projects)))})")
            columns = conn.execute(f"SELECT database_name, schema_name, table_name, column_name, data_type FROM duckdb_columns() {where} "
                                   "ORDER BY database_name, schema_name, table_name, column_index").fetchall()
            views = set(conn.execute(f"SELECT database_name, schema_name, view_name FROM duckdb_views() {where}").fetchall())
        finally:
            conn.close()
        copy = _Copy(sources, projects, columns, views)
        with self._lock:
            self._copies[projects] = (version, copy)
            self._copies.move_to_end(projects)
            while len(self._copies) > self.KEPT:
                self._copies.popitem(last=False)
        return copy

    def _check_target(self, statement, home: str, projects: FrozenSet[str], sources: List[str]):
        found = _CHANGES[statement.type].match(statement.query)
        if not found:
            raise NotAllowed("With a key limited to some projects, only tables can be created, altered or dropped, one in each statement, "
                             "without comments inside it")
        parts = [p.lower() for p in _split(found["target"])]
        schema = parts[-2] if len(parts) > 1 else home
        if schema not in projects or (len(parts) == 3 and parts[0] not in sources):
            raise NotAllowed(f"This API key can't change {'.'.join(parts)}")

    def _plan(self, conn, copy: _Copy, statement, params) -> set:
        """Plans a statement on the copy. Returns the table functions in it."""
        values = [_shorter(p) for p in params] if params and statement.named_parameters else None
        rows = conn.execute(f"EXPLAIN (FORMAT json) {statement.query}", values).fetchall()
        functions, names = set(), set()
        for node in _nodes(json.loads(rows[-1][1])):
            name = str(node.get("name") or "").strip().upper()
            names.add(name)
            if name == "INOUT_FUNCTION":  # one that is called for each row
                functions.add(str((node.get("extra_info") or {}).get("Name") or "?").upper())
            elif name in copy.functions:
                functions.add(name)
        if refused := functions - _HARMLESS - _ABOUT_TABLES:
            raise NotAllowed(f"This API key can't use {', '.join(sorted(f.lower() + '()' for f in refused))}")
        return functions | ({"CREATE_TABLE_AS"} if any("CREATE_TABLE_AS" in n for n in names) else set())

    def check(self, sql: str, params: Optional[List[Any]], projects: FrozenSet[str], project_id: Optional[str],
              tier: Optional[str], max_rows: int) -> Optional[Dict[str, Any]]:
        """
        Raises NotAllowed for SQL that goes beyond the key's projects. Returns the answer to a query about
        tables and columns, or None for one that the lake may run now.
        """
        home = self.engine._project_to_schema(project_id)[1]
        source = self.engine._get_ducklake_source(tier)["id"]
        sources = [s["id"] for s in self.engine.ducklake_sources]
        try:
            statements = duckdb.extract_statements(sql)
        except duckdb.Error as e:
            raise NotAllowed(str(e))
        copy = self._copy(projects)
        with copy.lock:
            conn = copy.conn.cursor()
            timer = threading.Timer(_ANSWER_SECONDS, conn.interrupt)
            timer.daemon = True
            timer.start()
            try:
                conn.execute(f"USE {_quote_ident(source)}.{_quote_ident(home)};")
                conn.execute("BEGIN;")
                for i, statement in enumerate(statements):
                    if statement.type == _TRANSACTION:
                        continue
                    if statement.type in _CHANGES:
                        self._check_target(statement, home, projects, sources)
                    elif statement.type not in _PLANNED:
                        raise NotAllowed(f"With a key limited to some projects, {statement.type.name} statements can't be used")
                    used = self._plan(conn, copy, statement, params)
                    if about := used & _ABOUT_TABLES:
                        if len(statements) > 1 or statement.type != _S.SELECT or "SEQ_SCAN" in used:
                            raise NotAllowed("With a key limited to some projects, ask about tables and columns in a query of its own")
                        logger.debug(f"Answered from the copy: {about}")
                        return self._answer(conn, sql, params, max_rows)
                    if statement.type in _CHANGES and i + 1 < len(statements):
                        if "CREATE_TABLE_AS" in used:
                            raise NotAllowed("With a key limited to some projects, CREATE TABLE ... AS must come last or alone")
                        conn.execute(statement.query)  # for the statements after it. The copy forgets it again
                return None
            except duckdb.Error as e:
                raise NotAllowed(str(e))
            finally:
                timer.cancel()
                try:
                    conn.execute("ROLLBACK;")
                except duckdb.Error:
                    pass
                conn.close()

    @staticmethod
    def _answer(conn, sql: str, params, max_rows: int) -> Dict[str, Any]:
        started = time.time()
        result = conn.execute(sql, params) if params else conn.execute(sql)
        columns, types = [d[0] for d in result.description], [str(d[1]) for d in result.description]
        rows = result.fetchmany(max_rows + 1)
        return {
            "status": "success", "columns": columns, "types": types, "rows": format_rows(rows[:max_rows]),
            "row_count": min(len(rows), max_rows), "truncated": len(rows) > max_rows,
            "execution_time_ms": round((time.time() - started) * 1000, 2),
        }
