"""Helper nodes: queries of one server's lake that run on another."""

import os
import shutil
import threading
import time

import duckdb
import pytest
from test_nodes import link, servers, sql  # noqa: F401  (fixture)
from werkzeug.serving import make_server

import helpers

Q = "SELECT count(*), sum(id), min(body), max(sent) FROM silver.mail.letters WHERE id % 3 = 0"


def attach_file_catalog(self, conn, source):
    """The test lakes keep their catalog in a file, which can only be opened twice as a copy."""
    path = source["catalog_uri"].removeprefix("ducklake:")
    copy = f"{self.folder}/test-{time.monotonic_ns()}.db"
    for suffix in ("", ".wal"):
        if os.path.exists(path + suffix):
            shutil.copy(path + suffix, copy + suffix)
    conn.execute(f"ATTACH '{copy}' AS pg")
    return "main"


@pytest.fixture
def pair(servers, monkeypatch):  # noqa: F811
    """The owner of a lake and a helper, both listening."""
    owner, helper, url = servers
    monkeypatch.setattr(helpers.LakeShare, "_attach_catalog", attach_file_catalog)
    http = make_server("127.0.0.1", 0, owner.app, threaded=True)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    owner.CONFIG["server"]["port"] = http.server_port
    owner.CONFIG["ducklake"]["helper_min_mb"] = 0
    owner.ducklake_engine.create_project("mail")
    sql(owner, "CREATE TABLE silver.mail.letters AS SELECT range AS id, 'نص ' || range AS body, TIMESTAMP '2026-01-01' + to_days(range::INT) AS sent FROM range(50000)")
    owner.path, owner.key = link(owner, helper, url, read_only=True)
    yield owner, helper, url
    http.shutdown()
    http.server_close()


def enable(owner, on=True):
    return owner.app.test_client().post(f"{owner.path}/helper", json={"enabled": on})


def ask(owner, query, **body):
    r = owner.app.test_client().post("/ducklake/query", json={"query": query, **body})
    return r.get_json()


def test_queries_run_on_the_helper_with_the_same_answer(pair):
    owner, _, _ = pair
    assert "ran_on" not in ask(owner, Q)  # not before it is switched on
    r = enable(owner)
    assert r.status_code == 200, r.get_json()
    for query, options in ((Q, {}), ("SELECT * FROM letters WHERE id = ? OR body = ?", {"params": [7, "نص 9"], "project_id": "mail"}),
                           ("SELECT * FROM silver.mail.letters ORDER BY id", {"max_rows": 10}),
                           ("WITH x AS (SELECT 1 AS id) SELECT l.* FROM x JOIN mail.letters l USING (id)", {})):
        there, here = ask(owner, query, **options), ask(owner, query, run_on="local", **options)
        assert there.pop("ran_on", None) == "opi5plus", (query, there)
        for answer in (there, here):
            answer.pop("execution_time_ms")
        assert there == here
    assert enable(owner, False).status_code == 200
    assert "ran_on" not in ask(owner, Q)


def test_changes_are_seen(pair):
    owner, _, _ = pair
    enable(owner)
    before = ask(owner, Q)
    for change in ("DELETE FROM silver.mail.letters WHERE id = 3", "UPDATE silver.mail.letters SET id = 6000000 WHERE id = 6",
                   "INSERT INTO silver.mail.letters VALUES (9000000, 'new', NULL)", "ALTER TABLE silver.mail.letters ADD COLUMN extra DATE",
                   "INSERT INTO silver.mail.letters VALUES (9000003, 'new', NULL, '2026-01-02')"):
        sql(owner, change)
        answer = ask(owner, Q)  # makes a new copy of the catalog in the background, and doesn't wait for it
        assert "ran_on" not in answer and (answer["rows"] != before["rows"] or "ALTER" in change)
        before = answer
        for _ in range(200):
            answer = ask(owner, Q)
            if "ran_on" in answer:
                break
            time.sleep(0.05)
        assert answer["ran_on"] == "opi5plus" and answer["rows"] == before["rows"], change


def test_only_suitable_queries_are_sent(pair):
    owner, _, _ = pair
    enable(owner)
    sql(owner, "CREATE VIEW silver.mail.v AS SELECT * FROM silver.mail.letters")
    owner.lake_share.refresh()
    for query in ("INSERT INTO silver.mail.letters (id) VALUES (1)", "SELECT 1; SELECT 2", "SELECT count(*) FROM silver.mail.v",
                  "SELECT count(*) FROM silver.mail.letters, duckdb_tables()", "SELECT * FROM silver.mail.missing",
                  "EXPLAIN ANALYZE DELETE FROM silver.mail.letters"):
        assert "ran_on" not in ask(owner, query), query
    owner.lake_share.refresh()
    owner.CONFIG["ducklake"]["helper_min_mb"] = 1000
    assert "ran_on" not in ask(owner, Q)
    assert ask(owner, Q, run_on="helper")["ran_on"] == "opi5plus"
    assert ask(owner, Q, run_on="elsewhere")["status"] == "error"


def test_the_owner_answers_if_the_helper_fails(pair, monkeypatch):
    owner, helper, _ = pair
    enable(owner)
    right = ask(owner, Q, run_on="local")["rows"]
    with monkeypatch.context() as broken:
        broken.setattr(helper.helper_runner, "run", lambda *a: 1 / 0)
        answer = ask(owner, Q)
    assert "ran_on" not in answer and answer["rows"] == right
    assert "ran_on" not in ask(owner, Q)  # left alone for a minute
    owner.helper_pool._resting.clear()
    assert "Conversion" in ask(owner, "SELECT body::INT FROM silver.mail.letters")["error"]
    assert not owner.helper_pool._resting  # a wrong query is not the helper's fault


def test_a_node_that_cannot_help_is_not_switched_on(pair, monkeypatch):
    owner, _, _ = pair
    owner.CONFIG["server"]["port"] = 1  # the helper can't reach the lake
    r = enable(owner)
    assert r.status_code == 502 and "could not be reached" in r.get_json()["error"]
    assert not owner.node_store.list()[0]["helper"]


def test_lake_files_are_only_for_helpers(pair):
    owner, _, _ = pair
    enable(owner)
    source = owner.lake_share.source("silver")
    version = owner.lake_share.current()["silver"]["version"]
    name = next(os.path.relpath(os.path.join(d, f), source["data_path"]) for d, _, files in os.walk(source["data_path"]) for f in files)
    client, token = owner.app.test_client(), {"Authorization": f"Bearer {owner.lake_share.token}"}
    key = {"Authorization": f"Bearer {owner.auth_store().create_api_key('app')}"}
    for route in (f"/lake/files/silver/{name}", f"/lake/catalog/silver?version={version}"):
        assert client.get(route, headers=token).status_code == 200
        assert client.get(route).status_code == 403
        assert client.get(route, headers=key).status_code == 403
        assert client.get(route, headers=token, environ_base={"REMOTE_ADDR": "10.0.2.77"}).status_code == 403
    for route in ("/lake/files/silver/../silver_meta.ducklake", "/lake/files/silver/%2e%2e/silver_meta.ducklake", "/lake/files/other/x", "/lake/catalog/silver?version=0"):
        assert client.get(route, headers=token).status_code == 404, route


def test_a_helper_gives_access_to_nothing_else(pair):
    owner, helper, _ = pair
    enable(owner)
    ask(owner, Q)
    client, url = helper.app.test_client(), f"http://127.0.0.1:{owner.CONFIG['server']['port']}"
    body = {"owner": url, "token": owner.lake_share.token, "lake": "silver", "schema": "main", "max_rows": 10,
            "lakes": {s: c["version"] for s, c in owner.lake_share.current().items()}}

    def send(query, key=owner.key, **changes):
        return client.post("/helper/query", json={**body, "query": query, **changes}, headers={"X-API-Key": key} if key else {})

    assert send("SELECT 1").get_json()["rows"] == [[1]]
    cache = helper.CONFIG["storage"]["db_cache_dir"]
    for query in (f"SELECT * FROM read_blob('{cache}/auth.sqlite3')", f"SELECT * FROM glob('{cache}/*')", "SELECT * FROM read_text('http://127.0.0.1:1/')",
                  "SELECT * FROM postgres_query('x', 'y')", "CREATE TABLE silver.main.x (i INT)", "SELECT 1; SELECT 2", "SET memory_limit='9GB'",
                  f"COPY (SELECT 1) TO '{cache}/x.csv'", "SELECT * FROM ducklake_expire_snapshots('silver', older_than => now())"):
        assert send(query).status_code == 422, query
    assert owner.lake_share.token not in send("SELECT * FROM duckdb_secrets()").text
    assert send("SELECT 1", key=None).status_code == 401
    assert send("SELECT 1", owner="http://10.0.2.77:5000").status_code == 403  # not where the request comes from
    assert send("SELECT 1", lakes={"../x": "1"}).status_code == 400


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES"), reason="TEST_POSTGRES is not set")
def test_copy_of_a_postgres_catalog(tmp_path):
    """Small changes, which PostgreSQL holds in other types, and deletions, which it holds in tables of their own."""
    info = os.environ["TEST_POSTGRES"]
    schema = f"lake_{time.time_ns()}"
    conn = duckdb.connect()
    conn.execute("INSTALL ducklake; INSTALL postgres; LOAD ducklake; LOAD postgres; SET TimeZone = 'Asia/Riyadh'")
    conn.execute(f"ATTACH '{info}' AS admin (TYPE postgres)")
    conn.execute(f"CALL postgres_execute('admin', 'CREATE SCHEMA {schema}')")
    uri = f"ducklake:postgres:{info}"
    conn.execute(f"ATTACH '{uri}' AS silver (DATA_PATH '{tmp_path}/data/', META_SCHEMA '{schema}')")
    conn.execute("CALL silver.set_option('data_inlining_row_limit', 10)")
    values = """true AS b, 1::TINYINT AS t, 5::HUGEINT AS h, 200::UTINYINT AS ut, 18000000000000000000::UBIGINT AS ub, 'nan'::DOUBLE AS d, 1.25::DECIMAL(10, 2) AS de,
        'نص ''q'' \\x41' AS v, '' AS empty, 'a\\x00b'::BLOB AS bl, DATE '2026-01-02' AS da, DATE 'infinity' AS di, TIME '10:11:12.5' AS ti, TIMESTAMP '2026-01-02 03:04:05.678901' AS ts,
        TIMESTAMPTZ '2026-01-02 03:04:05+02' AS tz, TIMESTAMP_NS '2026-01-02 03:04:05.123456789' AS tn, INTERVAL '1 month 2 days' AS iv,
        '6f9619ff-8b86-d011-b42d-00c04fc964ff'::UUID AS u, [1, NULL] AS l, ['it''s', 'نص, x', '[a]', NULL, ''] AS ls,
        {'a': 1, 'b': 'x, y', 'c': [DATE '2026-01-01']} AS st, MAP {'k': 1, 'j,=': 2} AS m, '{"a": [1]}'::JSON AS js"""
    conn.execute(f"CREATE TABLE silver.small AS SELECT {values} LIMIT 0")
    conn.execute(f"INSERT INTO silver.small SELECT {values}")
    conn.execute("INSERT INTO silver.small (t) VALUES (NULL)")
    conn.execute("CREATE TABLE silver.large AS SELECT range AS id FROM range(1000)")
    conn.execute("DELETE FROM silver.large WHERE id IN (5, 6)")
    conn.execute("CREATE TABLE silver.gone AS SELECT 1 AS x; DROP TABLE silver.gone")

    class Engine:
        staging_dir, config = tmp_path, {}
        ducklake_sources = [{"id": "silver", "catalog_uri": uri, "meta_schema": schema, "data_path": f"{tmp_path}/data"}]

        def _get_conn(self):
            return conn

    copy = helpers.LakeShare(Engine()).refresh()["silver"]
    with duckdb.connect() as reader:
        reader.execute("LOAD ducklake; SET TimeZone = 'Asia/Riyadh'")
        reader.execute(f"ATTACH 'ducklake:{copy['path']}' AS silver (DATA_PATH '{tmp_path}/data/', OVERRIDE_DATA_PATH true, READ_ONLY)")
        for query in ("SELECT * FROM silver.small ORDER BY t NULLS LAST", "SELECT count(*), sum(id) FROM silver.large"):
            assert repr(reader.execute(query).fetchall()) == repr(conn.execute(query).fetchall())
        assert reader.execute("SELECT count(*) FROM silver.large").fetchone() == (998,)
    assert copy["sizes"][("main", "large")] > 0
    conn.execute("DETACH silver")
    conn.execute(f"CALL postgres_execute('admin', 'DROP SCHEMA {schema} CASCADE')")
