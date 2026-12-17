"""What an app relies on when it uses /ducklake/query as its database."""

import threading

import duckdb
import pytest
from test_security import load_app  # noqa: F401  (fixture)


@pytest.fixture
def query(load_app):  # noqa: F811
    app = load_app(ducklake={"max_query_rows": 10, "max_query_rows_limit": 50})

    def _query(sql, status=200, **body):
        r = app.app.test_client().post("/ducklake/query", json={"query": sql, **body})
        assert r.status_code == status, r.get_json()
        return r.get_json()

    _query.engine, _query.http = app.ducklake_engine, app.app.test_client()
    _query("CREATE SCHEMA silver.app_db")
    return _query


def test_values_are_bound_not_parsed(query):
    nasty = "x'; DROP TABLE t; --"
    query("CREATE TABLE t (id VARCHAR, tags VARCHAR[])", project_id="app_db")
    query("INSERT INTO t VALUES (?, ?)", params=[nasty, ["a", "b"]], project_id="app_db")
    assert query("SELECT * FROM t WHERE id = ?", params=[nasty], project_id="app_db")["rows"] == [[nasty, ["a", "b"]]]
    assert query("SELECT 1", params="x", status=400)["error"]


def test_project_only_applies_to_its_own_query(query):
    query("CREATE TABLE t AS SELECT 1 AS n", project_id="app_db")
    assert "error" in query("SELECT * FROM t", status=400)
    query("SELECT * FROM missing", project_id="app_db", status=400)
    assert "error" in query("SELECT * FROM t", status=400)
    assert query("SELECT n FROM silver.app_db.t")["rows"] == [[1]]


def test_cut_results_are_reported(query):
    assert query("FROM range(10)")["truncated"] is False
    cut = query("FROM range(11)")
    assert cut["truncated"] is True and cut["row_count"] == 10
    assert query("FROM range(40)", max_rows=40)["truncated"] is False
    assert query("FROM range(60)", max_rows=1000)["row_count"] == 50
    query("SELECT 1", max_rows=0, status=400)


def test_merging_the_same_new_row_at_once_inserts_it_once(query):
    query("CREATE TABLE t (id VARCHAR, n INTEGER)", project_id="app_db")
    merge = ("MERGE INTO t USING (SELECT ? AS id, ? AS n) s ON t.id = s.id "
             "WHEN MATCHED THEN UPDATE SET n = s.n WHEN NOT MATCHED THEN INSERT VALUES (s.id, s.n)")
    results = []
    threads = [threading.Thread(target=lambda n=n: results.append(
        query.engine.execute_query(merge, params=["same", n], project_id="app_db")["status"])) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == ["success"] * 8
    assert query("SELECT count(*) FROM t", project_id="app_db")["rows"] == [[1]]


def test_history_never_holds_values(query, monkeypatch):
    logged = []

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, _sql, args=None): logged.append(args)

    class Conn(Cursor):
        def cursor(self): return Cursor()
        def commit(self): pass

    monkeypatch.setattr(query.engine, "get_pg_connection", lambda: Conn())
    query("SELECT ?", params=["private"])
    query("SELECT ?::INTEGER", params=["private"], status=400)
    assert len(logged) == 2 and "private" not in str(logged)


@pytest.mark.parametrize("path", ["/projects/app_db/tables/t", "/ducklake/tables/t?project_id=app_db"])
def test_tables_take_files_and_records(query, path, tmp_path):
    http = query.http
    file = tmp_path / "t.parquet"
    duckdb.sql(f"COPY (SELECT 1 AS n, 'a' AS s) TO '{file}' (FORMAT parquet)")
    raw = {"data": file.read_bytes(), "content_type": "application/octet-stream"}
    assert http.put(path, **raw).status_code in (200, 201)
    assert http.patch(path, **raw).status_code == 200
    assert http.patch(path, json=[{"n": 2, "s": "b"}]).status_code == 200
    assert http.patch(path, data="n,s\n3,c\n", content_type="text/csv").status_code == 200
    assert query("SELECT n FROM t ORDER BY n", project_id="app_db")["rows"] == [[1], [1], [2], [3]]
    assert http.patch(path, data=b"", content_type="text/csv").status_code == 400
    assert http.patch(path, json=[]).status_code == 400


def test_status_counts_tables_without_opening_them(query, monkeypatch):
    def count():
        return query.http.get("/status").get_json()["storage"]["parquet_tables_count"]

    before = count()
    query("CREATE SCHEMA gold.app_db")
    query("CREATE TABLE silver.app_db.a (n INTEGER)")
    query("CREATE TABLE gold.app_db.b (n INTEGER)")
    assert len(query.engine.list_ducklake_tables()) == before + 2

    monkeypatch.setattr(query.engine, "list_ducklake_tables", lambda *a, **k: pytest.fail("opens every table"))
    assert count() == before + 2
