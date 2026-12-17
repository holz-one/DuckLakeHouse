"""One lake, one server: ownership.py"""

import os
import time

import duckdb
import pytest

import DuckLake
import ownership


def test_which_hosts_are_remote():
    assert [ownership.is_remote(h) for h in ("", "/var/run/postgresql", "localhost", "127.0.0.1", "::1")] == [False] * 5
    assert ownership.is_remote("10.0.2.1") and ownership.is_remote("rv2.lab")


def test_waiting_ends_with_an_error(monkeypatch):
    class Fake:
        class Error(Exception):
            pass

        tries = 0

        @classmethod
        def connect(cls, *args, **kwargs):
            cls.tries += 1
            raise cls.Error("refused")

    monkeypatch.setattr(DuckLake, "psycopg", Fake)
    monkeypatch.setattr(ownership.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="10.0.2.1 is not available: refused"):
        ownership.wait_for_postgres({"postgres": {"host": "10.0.2.1"}}, seconds=0.05)
    assert Fake.tries > 1
    Fake.tries = 0
    ownership.wait_for_postgres({"postgres": {"host": "127.0.0.1"}})
    assert Fake.tries == 0


@pytest.fixture
def machines(tmp_path, monkeypatch):
    """Two servers with one new database, and a lake in it whose files the first one has."""
    psycopg = pytest.importorskip("psycopg")
    info = os.environ.get("TEST_POSTGRES")
    if not info:
        pytest.skip("TEST_POSTGRES is not set")
    monkeypatch.setattr(DuckLake, "psycopg", psycopg)
    pg = dict(part.split("=", 1) for part in info.split())
    name = f"owner_{time.time_ns()}"
    with psycopg.connect(info, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
        conn.execute("SELECT 1")

    def config(machine):
        data = tmp_path / machine
        return {
            "server": {"port": 1},
            "postgres": {**pg, "dbname": name, "port": int(pg["port"])},
            "storage": {
                "db_cache_dir": str(data / "database"), "warehouse_dir": str(data / "Warehouse"),
                "ducklake_silver_dir": str(tmp_path / "silver"), "ducklake_gold_dir": str(tmp_path / "gold"),
            },
        }

    a, b = config("a"), config("b")
    schema = DuckLake.normalize_storage_config(a)[1][0]["meta_schema"]
    with duckdb.connect() as conn:
        conn.execute("INSTALL ducklake; INSTALL postgres; LOAD ducklake; LOAD postgres")
        uri = f"ducklake:postgres:{DuckLake.build_pg_conninfo(a)}"
        with psycopg.connect(DuckLake.build_pg_conninfo(a), autocommit=True) as admin:
            admin.execute(f"CREATE SCHEMA {schema}")
        conn.execute(f"ATTACH '{uri}' AS silver (DATA_PATH '{tmp_path}/silver/', META_SCHEMA '{schema}')")
        conn.execute("CREATE SCHEMA silver.books; CREATE TABLE silver.books.t AS SELECT range AS id FROM range(5000)")
        conn.execute("ALTER TABLE silver.books.t RENAME TO verses; DELETE FROM silver.books.verses WHERE id < 100")
    yield a, b, tmp_path / "silver"
    DuckLake.close_pg_pool()
    with psycopg.connect(info, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {name} WITH (FORCE)")


def test_moving_a_lake(machines):
    a, b, silver = machines
    away = silver.with_name("away")

    silver.rename(away)  # a machine without the files can't claim an old lake
    with pytest.raises(ownership.NotOwner, match="None of the"):
        ownership.claim(b)
    away.rename(silver)

    ownership.claim(a)
    ownership.claim(a)  # and again at the next start
    with pytest.raises(ownership.NotOwner, match="belongs to the server"):
        ownership.claim(b)
    with pytest.raises(ownership.NotOwner, match="ownership.py release"):
        ownership.take(b)
    with pytest.raises(ownership.NotOwner, match="does not own"):
        ownership.release(b)

    ownership.release(a)
    for config in (a, b):  # no one gets it just by starting
        with pytest.raises(ownership.NotOwner, match="was released"):
            ownership.claim(config)

    file = max(silver.rglob("*.parquet"), key=lambda p: p.stat().st_size)
    content = file.read_bytes()
    file.write_bytes(content[:-1])  # a copy that is not complete
    with pytest.raises(ownership.NotOwner, match="1 of "):
        ownership.take(b)
    file.write_bytes(content)
    assert "owns the lake now" in ownership.take(b)
    ownership.claim(b)
    with pytest.raises(ownership.NotOwner, match="belongs to the server"):
        ownership.claim(a)
    assert "(this server)" in ownership.status(b) and "(this server)" not in ownership.status(a)

    ownership.take(a, force=True)  # back, if b broke
    ownership.claim(a)


def test_a_server_without_an_id_does_not_start(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(DuckLake, "psycopg", object())
    with pytest.raises(ownership.NotOwner, match="db_cache_dir"):
        ownership.claim({"storage": {"db_cache_dir": str(tmp_path / "file" / "database")}})
