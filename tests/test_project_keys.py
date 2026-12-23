"""API keys that are limited to some projects: what they can use, and that they can't get out."""

import io
import sys
import tarfile
from pathlib import Path

import pytest

import project_keys
from test_api_keys import _require_keys, server  # noqa: F401  (fixture)
from test_security import load_app  # noqa: F401  (fixture)
from test_viewer import catalogue  # noqa: F401  (fixture)

SECRET = "bs-secret"


@pytest.fixture
def lake(server):  # noqa: F811
    """Projects a, a2 and b, each with table t and a file; and a key for a and a2."""
    engine = server.app.ducklake_engine
    server.root = Path(engine.warehouse_dir)
    for project in ("a", "a2", "b"):
        engine.create_project(project)
        value = SECRET if project == "b" else f"{project}s"
        assert engine.execute_query("CREATE TABLE t (id INTEGER, v VARCHAR, e FLOAT[])", project_id=project)["status"] == "success"
        assert engine.execute_query(f"INSERT INTO t VALUES (1, '{value}', [1, 2])", project_id=project)["status"] == "success"
        (server.root / project).mkdir(exist_ok=True)
        (server.root / project / "note.csv").write_text(f"v\n{value}\n")
    engine.execute_query("CREATE TABLE silver.b.only_b (id INTEGER)")
    engine.execute_query("CREATE TABLE silver.main.shared AS SELECT 1 AS id")
    key = server.make_key("Limited", projects=["a", "a2"])

    def ask(method, path, **kwargs):
        return server(method, path, key=key, **kwargs)

    def sql(query, project="a", **body):
        return ask("POST", "/ducklake/query", json={"query": query, **({"project_id": project} if project else {}), **body})

    def rows_of_b():
        return engine.execute_query("SELECT * FROM t", project_id="b")["rows"]

    ask.sql, ask.server, ask.engine, ask.key, ask.rows_of_b = sql, server, engine, key, rows_of_b
    return ask


@pytest.mark.parametrize("query,rows", [
    ("SELECT v FROM t", [["as"]]),
    ("SELECT x.v, y.v FROM t x JOIN a2.t y USING (id)", [["as", "a2s"]]),
    ("SELECT v FROM silver.a2.t", [["a2s"]]),
    ('SELECT "v" FROM "a"."t" -- b.t', [["as"]]),
    ("WITH b AS (SELECT 'mine' AS v) SELECT v FROM b", [["mine"]]),
    ("SELECT u FROM t, unnest(t.e) AS x(u) ORDER BY u", [[1.0], [2.0]]),
    ("SELECT 'read_text(b.t)' AS v", [["read_text(b.t)"]]),
    ("SELECT count(*) FROM range(3)", [[3]]),
])
def test_own_data_can_be_read(lake, query, rows):
    r = lake.sql(query)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["rows"] == rows


def test_every_kind_of_change_in_its_own_project(lake):
    for query, params in [
        ("CREATE TABLE IF NOT EXISTS n (id INTEGER, v VARCHAR)", None),
        ("INSERT INTO n SELECT id, v FROM t", None),
        ("INSERT INTO n VALUES (?, ?)", [2, "x" * 5000]),
        ("MERGE INTO n USING (SELECT unnest(from_json(?::VARCHAR, '[\"INTEGER\"]')) AS id) s ON n.id = s.id "
         "WHEN MATCHED THEN UPDATE SET v = 'merged' WHEN NOT MATCHED THEN INSERT (id, v) VALUES (s.id, 'new')", ["[2, 3]"]),
        ("UPDATE n SET v = 'one' WHERE id = ?", [1]),
        ("DELETE FROM n WHERE id IN (SELECT unnest(?::INTEGER[]))", [[3]]),
        ("ALTER TABLE n ADD COLUMN extra INTEGER", None),
        ("BEGIN; DELETE FROM n WHERE id = 1; INSERT INTO n (id, v) VALUES (4, 'four'); COMMIT", None),
        ("CREATE TABLE c AS SELECT * FROM n", None),
    ]:
        r = lake.sql(query, params=params) if params else lake.sql(query)
        assert r.status_code == 200, (query, r.get_json())
    assert lake.sql("SELECT id, v, extra FROM c ORDER BY id").get_json()["rows"] == [[2, "merged", None], [4, "four", None]]
    assert lake.sql("DROP TABLE c; DROP TABLE IF EXISTS n").status_code == 200
    assert lake.sql("SELECT * FROM n").status_code == 400


@pytest.mark.parametrize("query", [
    # Reading
    "SELECT * FROM b.t", "SELECT * FROM silver.b.t", 'SELECT * FROM "b"."t"', "SELECT * FROM/**/b/**/./**/t", "FROM b.t", "TABLE b.t",
    "SELECT * FROM only_b", "SELECT * FROM main.shared", "SELECT * FROM silver.main.shared", "SELECT * FROM shared",
    "SELECT (SELECT max(v) FROM b.t)", "SELECT * FROM t WHERE v IN (SELECT v FROM b.t)", "WITH x AS (SELECT * FROM b.t) SELECT * FROM x",
    "SELECT * FROM t UNION ALL SELECT * FROM b.t", "SELECT * FROM t, LATERAL (SELECT * FROM b.t)", "SELECT 1; SELECT * FROM b.t",
    "DESCRIBE b.t", "SUMMARIZE b.t", "SELECT * FROM query_table('b.t')", "SELECT * FROM query_table(['b.t'])",
    "SELECT * FROM query('SELECT * FROM b.t')", "PIVOT b.t ON v USING count(*)",
    "SELECT * FROM ducklake_table_insertions('silver', 'b', 't', 0, 1)", "SELECT * FROM silver.table_changes('b.t', 0, 1)",
    "SELECT * FROM ducklake_list_files('silver', 't', schema => 'b')", "SELECT * FROM silver.snapshots()",
    "SELECT * FROM ducklake_table_info('silver')", "SELECT * FROM __ducklake_metadata_silver.main.ducklake_table",
    # Files
    "SELECT * FROM read_text('{root}/b/note.csv')", "SELECT * FROM '{root}/b/note.csv'", 'SELECT * FROM "{root}/b/note.csv"',
    "SELECT * FROM read_csv(?)", "SELECT * FROM glob('{root}/*')", "SELECT * FROM t, read_text(t.v)", "SELECT * FROM read_blob('{root}/b/note.csv')",
    "SELECT * FROM sniff_csv('{root}/b/note.csv')", "COPY t TO '{root}/b/out.csv'", "COPY t FROM '{root}/b/note.csv'",
    # Changing
    "INSERT INTO b.t VALUES (2, 'x', NULL)", "INSERT INTO t SELECT * FROM b.t", "UPDATE b.t SET v = 'x'",
    "UPDATE t SET v = (SELECT max(v) FROM b.t)", "UPDATE t SET v = o.v FROM b.t o WHERE o.id = t.id", "DELETE FROM b.t",
    "DELETE FROM t USING b.t o WHERE o.id = t.id", "MERGE INTO b.t USING t s ON true WHEN MATCHED THEN DELETE",
    "MERGE INTO t USING b.t s ON t.id = s.id WHEN MATCHED THEN UPDATE SET v = s.v",
    "CREATE TABLE b.n (id INTEGER)", "CREATE TABLE IF NOT EXISTS b.n (id INTEGER)", "CREATE TABLE main.n (id INTEGER)",
    "CREATE TABLE silver.main.n (id INTEGER)", "CREATE TABLE n AS SELECT * FROM b.t", "CREATE OR REPLACE TABLE b.t (id INTEGER)",
    "CREATE TABLE memory.a.n (id INTEGER)", "CREATE TEMP TABLE t (id INTEGER)", "CREATE TABLE temp.main.n (id INTEGER)",
    "DROP TABLE b.t", "DROP TABLE IF EXISTS b.t", "DROP TABLE IF EXISTS silver.b.t", 'DROP TABLE IF EXISTS "b" . "t"', "DROP SCHEMA b CASCADE",
    "DROP TABLE IF EXISTS /* a. */ b.t", "DROP SCHEMA IF EXISTS b CASCADE", "DROP TABLE IF EXISTS main.shared", "DROP VIEW IF EXISTS b.t",
    "ALTER TABLE b.t ADD COLUMN z INTEGER", "ALTER TABLE IF EXISTS b.t ADD COLUMN z INTEGER", "ALTER TABLE IF EXISTS b.t RENAME TO gone",
    "COMMENT ON TABLE b.t IS 'x'", "SELECT 1; DROP TABLE IF EXISTS b.t",
    # Getting out some other way
    "USE silver.b", "USE silver.b; SELECT * FROM t", "SET search_path = 'b'", "SET schema = 'silver.b'", "ATTACH ':memory:' AS x", "DETACH silver",
    "CREATE VIEW w AS SELECT * FROM b.t", "CREATE VIEW w AS SELECT 1", "CREATE MACRO m() AS TABLE SELECT * FROM b.t", "CREATE SCHEMA silver.c",
    "PREPARE p AS SELECT * FROM b.t", "EXECUTE p", "EXPLAIN ANALYZE DELETE FROM b.t", "EXPLAIN SELECT * FROM b.t", "PRAGMA table_info('b.t')",
    "CALL ducklake_flush_inlined_data('silver')", "CALL silver.set_option('data_inlining_row_limit', 1)", "LOAD postgres", "CHECKPOINT",
    "SELECT * FROM duckdb_settings()", "SELECT * FROM duckdb_secrets()", "SELECT * FROM duckdb_functions()",
    "SELECT v FROM t WHERE EXISTS (SELECT 1 FROM duckdb_tables() WHERE schema_name = 'b')",
    "INSERT INTO t (v) SELECT table_name FROM duckdb_tables()", "", "not sql",
])
def test_nothing_else_can_be_reached(lake, query):
    before = lake.rows_of_b()
    tables = lake.engine.execute_query("SELECT schema_name, table_name, column_count FROM duckdb_tables() ORDER BY ALL")["rows"]
    path = str(lake.server.root / "b" / "note.csv")
    query = query.replace("{root}", str(lake.server.root))
    r = lake.sql(query, params=[path]) if "?" in query else lake.sql(query)
    assert r.status_code == 400, r.get_json()
    assert SECRET not in r.text and "only_b" not in r.text.replace(query, "").replace("only_b does not exist", "")
    assert lake.rows_of_b() == before == [[1, SECRET, [1.0, 2.0]]]
    assert lake.engine.execute_query("SELECT schema_name, table_name, column_count FROM duckdb_tables() ORDER BY ALL")["rows"] == tables
    assert lake.sql("SELECT v FROM t").get_json()["rows"] == [["as"]]  # and nothing stays behind


@pytest.mark.parametrize("query", [
    "SELECT schema_name, table_name FROM duckdb_tables()", "SELECT * FROM information_schema.tables", "SHOW ALL TABLES", "SHOW TABLES",
    "SELECT * FROM duckdb_columns()", "SELECT * FROM duckdb_schemas()", "SELECT * FROM pg_catalog.pg_tables", "SELECT * FROM sqlite_master",
])
def test_only_its_own_tables_are_listed(lake, query):
    r = lake.sql(query)
    assert r.status_code == 200, r.get_json()
    values = {v for row in r.get_json()["rows"] for v in row if isinstance(v, str)}
    assert not values & {"only_b", "shared", "b", "ducklake_silver"}


def test_the_questions_of_the_apps(lake):
    """As BasedKnowledge and MailData ask them, without a project too."""
    r = lake.sql("SELECT table_name FROM duckdb_tables() WHERE database_name = 'silver' AND schema_name = ?", project=None, params=["a2"])
    assert r.get_json()["rows"] == [["t"]]
    r = lake.sql("SELECT column_name, data_type FROM duckdb_columns() WHERE database_name = 'silver' AND schema_name = 'a' AND table_name = 't' "
                 "ORDER BY column_index")
    assert r.get_json()["rows"] == [["id", "INTEGER"], ["v", "VARCHAR"], ["e", "FLOAT[]"]]
    assert r.get_json()["truncated"] is False


def test_changes_made_elsewhere_are_noticed(lake):
    assert lake.sql("SELECT v FROM t").status_code == 200
    lake.engine.execute_query("ALTER TABLE t ADD COLUMN later INTEGER", project_id="a")
    assert lake.sql("SELECT later FROM t").get_json()["rows"] == [[None]]
    lake.engine.execute_query("CREATE TABLE fresh AS SELECT 7 AS n", project_id="a")
    assert lake.sql("SELECT n FROM fresh").get_json()["rows"] == [[7]]


def test_a_view_of_an_admin_can_be_used(lake):
    """An admin may share something of another project on purpose."""
    lake.engine.execute_query("CREATE VIEW silver.a.counted AS SELECT count(*) AS n FROM silver.b.t")
    assert lake.sql("SELECT n FROM counted").get_json()["rows"] == [[1]]
    assert lake.sql("SELECT v FROM counted").status_code == 400


def test_a_warehouse_file_cannot_stand_in_for_a_table(lake):
    lake.engine._raw_views = {"t": (f"read_csv_auto('{lake.server.root}/b/note.csv')", 1)}
    assert lake.sql("SELECT v FROM t").get_json()["rows"] == [["as"]]


def test_tables_over_rest(lake):
    records = [{"id": 5}]
    assert lake("PUT", "/projects/a/tables/r", json=records).status_code == 200
    assert lake("GET", "/ducklake/tables/r?project_id=a").status_code == 200
    assert lake("GET", "/ducklake/tables/r/download?project_id=A").status_code == 200
    assert lake("DELETE", "/ducklake/tables/r?project_id=a").status_code == 200
    assert lake("POST", "/projects/a/flush", json={}).status_code == 200
    for method, path, body in [
        ("PUT", "/projects/b/tables/t", records), ("PATCH", "/projects/B/tables/t", records), ("GET", "/ducklake/tables/t?project_id=b", None),
        ("GET", "/ducklake/tables/t", None), ("GET", "/ducklake/tables/shared?project_id=default", None), ("PUT", "/ducklake/tables/t", {"project_id": "b", "records": records}),
        ("GET", "/ducklake/tables/t?project_id=a&project_id=b", None), ("GET", "/ducklake/tables/t/download?project_id=b", None),
        ("DELETE", "/ducklake/tables/t?project_id=b", None), ("POST", "/projects/b/flush", {}), ("POST", "/projects/b/compact", {}),
        ("POST", "/ducklake/insert", {"project_id": "b", "table_name": "t", "records": records}),
        ("POST", "/ducklake/insert", {"table_name": "t", "records": records}),
        ("POST", "/ducklake/insert?project_id=a", {"project_id": "b", "table_name": "t", "records": records}),
        ("GET", "/projects/b", None), ("DELETE", "/projects/a", None), ("DELETE", "/projects/b", None), ("POST", "/projects", {"project_id": "b"}),
        ("POST", "/projects", {"project_id": "new"}), ("POST", "/ducklake/query", {"query": "SELECT 1", "project_id": "b"}),
        ("GET", "/ducklake/catalog?project_id=b", None),
    ]:
        r = lake(method, path, **({"json": body} if body is not None else {}))
        assert r.status_code == 403 and r.get_json()["type"] == "project_key", (method, path, r.get_json())
    assert lake.rows_of_b() == [[1, SECRET, [1.0, 2.0]]]
    r = lake("POST", "/ducklake/upload", data={"project_id": "b", "table_name": "t", "file": (io.BytesIO(b"id\n1\n"), "t.csv")})
    assert r.status_code == 403
    listed = lake("GET", "/ducklake/catalog?files=false").get_json()["tables"]
    assert {t["project_id"] for t in listed} == {"a", "a2"}
    assert lake("POST", "/projects", json={"project_id": "a", "display_name": "A"}).status_code == 200


def _tar(name):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        info = tarfile.TarInfo(name)
        info.size = 3
        tar.addfile(info, io.BytesIO(b"new"))
    return out.getvalue()


def test_files(lake):
    root = lake.server.root
    assert b"as" in lake("GET", "/warehouse/files/a/note.csv").data
    assert b"as" in lake("GET", "/projects/a/files/note.csv").data
    assert lake("PUT", "/projects/a/files/x/y.txt", data=b"hello").status_code == 200
    assert lake("PUT", "/warehouse/files/a/z.txt", data=b"hello").status_code == 201
    assert lake("POST", "/warehouse/write", json={"filename": "a2/w.txt", "content": "x"}).status_code == 200
    assert lake("POST", "/projects/a/files", data=_tar("t/n.txt")).status_code == 200
    assert lake("DELETE", "/projects/a/files/x/y.txt").status_code == 200
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    for method, path, kwargs in [
        ("GET", "/warehouse/files/b/note.csv", {}), ("GET", "/warehouse/files/b/note.csv?preview=true", {}), ("GET", "/warehouse/files/a/../b/note.csv", {}),
        ("GET", "/warehouse/files/a/%2e%2e/b/note.csv", {}), ("DELETE", "/warehouse/files/b/note.csv", {}), ("PUT", "/warehouse/files/b/note.csv", {"data": b"x"}),
        ("PUT", "/warehouse/files/b/new.txt", {"data": b"x"}), ("PUT", "/warehouse/files/loose.txt", {"data": b"x"}), ("GET", "/projects/b/files/note.csv", {}),
        ("PUT", "/projects/b/files/note.csv", {"data": b"x"}), ("DELETE", "/projects/b/files/note.csv", {}), ("POST", "/projects/b/files", {"data": _tar("n.txt")}),
        ("GET", "/projects/a/files/../../b/note.csv", {}), ("POST", "/warehouse/write", {"json": {"filename": "b/note.csv", "content": "x"}}),
        ("POST", "/warehouse/write", {"json": {"filename": "a/../b/note.csv", "content": "x"}}), ("GET", "/warehouse/view?path=b/note.csv", {}),
        ("POST", "/warehouse/links", {"json": {"path": "b/note.csv"}}), ("POST", "/warehouse/uploads", {"json": {"path": "b/up.txt", "size": 1}}),
        ("POST", "/warehouse/uploads", {"json": {"path": "a/../b/up.txt", "size": 1}}), ("GET", "/warehouse/browse?project=b", {}),
        ("GET", "/warehouse/browse", {}),
        ("POST", "/warehouse/upload", {"data": {"project_id": "a", "destination_path": "b/sub", "file": (io.BytesIO(b"x"), "n.txt")}}),
        ("POST", "/warehouse/upload", {"data": {"file": (io.BytesIO(b"x"), "n.txt")}}),
    ]:
        r = lake(method, path, **kwargs)
        assert r.status_code in (400, 403, 404), (method, path, r.status_code, r.text)
        assert SECRET not in r.text
    # An archive can't put files elsewhere either
    lake("POST", "/projects/a/files", data=_tar("../b/evil.txt"))
    # A folder of another project that has the name of this one in it
    (root / "b" / "a").mkdir()
    (root / "b" / "a" / "inner.txt").write_text(SECRET)
    assert lake("GET", "/projects/a/files/inner.txt?mount=b").status_code == 404
    assert lake("DELETE", "/projects/a/files/inner.txt?mount=b").status_code == 403
    (root / "b" / "a" / "inner.txt").unlink()
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def test_uploads_in_parts(lake):
    unlimited = lake.server.make_key("All")
    foreign = lake.server("POST", "/warehouse/uploads", key=unlimited, json={"path": "b/up.txt", "size": 0}).get_json()
    for method, path in (("POST", f"/warehouse/uploads/{foreign['id']}/finish"), ("DELETE", f"/warehouse/uploads/{foreign['id']}?store=default")):
        assert lake(method, path, **({"json": {"store": "default"}} if method == "POST" else {})).status_code == 403
    own = lake("POST", "/warehouse/uploads", json={"path": "a/up.txt", "size": 0}).get_json()
    assert lake("POST", f"/warehouse/uploads/{own['id']}/finish", json={"store": "default"}).status_code == 201
    assert (lake.server.root / "a" / "up.txt").exists() and not (lake.server.root / "b" / "up.txt").exists()


def test_file_server(lake, monkeypatch):
    sys.modules.pop("warehouse_server", None)
    import warehouse_server
    client = warehouse_server.app.test_client()
    try:
        def get(path, key):
            return client.get(f"/warehouse/files/{path}", headers={"Authorization": f"Bearer {key}"}, environ_base={"REMOTE_ADDR": "10.0.2.50"})
        assert get("a/note.csv", lake.key).status_code == 200
        assert get("b/note.csv", lake.key).status_code == get("a/../b/note.csv", lake.key).status_code == 404
        assert get("b/note.csv", lake.server.make_key("All")).status_code == 200
    finally:
        sys.modules.pop("warehouse_server", None)


def test_every_endpoint_is_refused_unless_listed(lake):
    """A new endpoint must not be open to limited keys by accident."""
    app = lake.server.app
    listed = (project_keys._PROJECT_ENDPOINTS | project_keys._PARAMETER_ENDPOINTS | project_keys._FILTERING_ENDPOINTS
              | project_keys._NEUTRAL_ENDPOINTS | {"project_item"})
    assert listed <= set(app.app.view_functions)
    assert not listed & (app.PUBLIC_ENDPOINTS | app.ADMIN_ENDPOINTS)
    for method, path in [("GET", "/manifest"), ("GET", "/ducklake/queries"), ("GET", "/ducklake/snapshots"), ("POST", "/ducklake/sync"),
                         ("GET", "/ducklake/options"), ("POST", "/ducklake/promote"), ("POST", "/ducklake/convert"), ("POST", "/ducklake/expire"),
                         ("POST", "/ducklake/flush"), ("POST", "/ducklake/cleanup"), ("GET", "/warehouse/categories"), ("GET", "/config"),
                         ("GET", "/api-keys"), ("POST", "/helper/query"), ("GET", "/nodes")]:
        r = lake(method, path, **({"json": {}} if method == "POST" else {}))
        assert r.status_code == 403, (method, path, r.status_code)


def test_keys_without_a_limit_are_unchanged(lake):
    key = lake.server.make_key("DroidApp", warehouse_only=True)
    assert SECRET.encode() in lake.server("GET", "/warehouse/files/b/note.csv", key=key).data
    key = lake.server.make_key("Everything")
    r = lake.server("POST", "/ducklake/query", key=key, json={"query": "SELECT v FROM silver.b.t"})
    assert r.get_json()["rows"] == [[SECRET]]


def test_limits_can_be_changed_and_lifted(lake):
    server = lake.server  # noqa: F811
    key = next(k for k in server("GET", "/api-keys").get_json()["keys"] if k["app_name"] == "Limited")
    assert key["projects"] == ["a", "a2"]
    path = f"/api-keys/{key['id']}"
    assert server("PATCH", path, json={"projects": ["b"]}).status_code == 200
    assert lake.sql("SELECT v FROM t", project="b").get_json()["rows"] == [[SECRET]]
    assert lake.sql("SELECT v FROM t").status_code == 403
    assert server("PATCH", path, json={"projects": None}).status_code == 200
    assert lake.sql("SELECT v FROM silver.a.t").status_code == 200
    for wrong in ([], ["default"], ["main"], ["No Such"], "a", [1], ["a'b"]):
        assert server("PATCH", path, json={"projects": wrong}).status_code == 400
        assert server("POST", "/api-keys", json={"app_name": "x", "projects": wrong}).status_code == 400
    assert server("PATCH", path, json={}).status_code == 400
    assert server("PATCH", "/api-keys/999", json={"projects": ["a"]}).status_code == 404
    assert lake("PATCH", path, json={"projects": None}).get_json()["type"] == "admin_only"
    _require_keys(server)
    assert server("PATCH", path, json={"projects": ["a"]}).status_code == 401


def test_a_damaged_limit_gives_no_access(lake):
    store = lake.server.app.auth_store()
    with store._db() as db:
        db.execute("UPDATE api_keys SET projects = 'broken' WHERE app_name = 'Limited'")
    assert lake.sql("SELECT 1", project=None).status_code == 403
    assert lake("GET", "/projects/a").status_code == 403


def test_keys_of_an_older_database_keep_all_projects(tmp_path):
    import sqlite3

    import auth
    path = tmp_path / "auth.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE api_keys (id INTEGER PRIMARY KEY AUTOINCREMENT, app_name TEXT NOT NULL UNIQUE COLLATE NOCASE, "
                   "key_hash TEXT NOT NULL UNIQUE, key_hint TEXT NOT NULL, can_pull_certs INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, "
                   "last_used_at REAL, last_used_ip TEXT)")
        db.execute("INSERT INTO api_keys (app_name, key_hash, key_hint, created_at) VALUES ('Old', ?, 'x', 1)", (auth._hash("dlh_old"),))
    store = auth.AuthStore(path)
    assert store.check_api_key("dlh_old", "10.0.2.5")["projects"] is None
    assert store.list_api_keys()[0]["projects"] is None


def test_lists_with_postgres(catalogue):  # noqa: F811
    """What comes from the list of files in PostgreSQL. The other project's files must not even be counted."""
    client = catalogue.app.test_client()
    for project in ("personal", "films"):
        catalogue.ducklake_engine.create_project(project)
    key = catalogue.auth_store().create_api_key("Limited", projects=["personal"])

    def get(path):
        r = client.get(path, headers={"Authorization": f"Bearer {key}"}, environ_base={"REMOTE_ADDR": "10.0.2.50"})
        return r.status_code, r.get_json(), r.text

    everything = client.get("/warehouse/files", environ_base={"REMOTE_ADDR": "10.0.2.50"}).get_json()
    assert any(f["project_id"] == "films" for f in everything["files"])
    for path in ("/warehouse/files", "/warehouse/files?q=x", "/warehouse/files?q=photos&limit=5", "/ducklake/catalog", "/projects",
                 "/warehouse/projects", "/projects/personal", "/warehouse/browse?project=personal"):
        code, answer, text = get(path)
        assert code == 200 and "films" not in text and "MailBoxData" not in text and "maildata" not in text, (path, text)
    assert get("/warehouse/files")[1]["total_count"] == 4
    assert get("/warehouse/files?q=mkv")[1]["total_count"] == 0
    assert {f["project_id"] for f in get("/ducklake/catalog")[1]["raw_files"]} == {"personal"}
    assert [p["project_id"] for p in get("/projects")[1]["projects"]] == ["personal"]
    assert get("/projects/films")[0] == get("/warehouse/browse?project=films")[0] == 403
    assert "films" not in get("/warehouse/sources")[2]
