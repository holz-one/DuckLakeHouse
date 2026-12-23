"""Setting up a project with a PostgreSQL database, an API key and the lines for the app's .env file."""

import io
import os
import time

import pytest
from dotenv import dotenv_values

import DuckLake
import project_setup
from test_api_keys import _require_keys, server  # noqa: F401  (fixture)
from test_auth import EMAIL
from test_security import OUTSIDE_IP, load_app  # noqa: F401  (fixture)

URL = "/projects/setup"


def env_of(answer):
    return dotenv_values(stream=io.StringIO(answer.get_json()["env"]))


def test_key_and_env_lines(server):  # noqa: F811
    r = server("POST", URL, json={"project_id": "My App", "description": "Notes", "api_key": True})
    assert r.status_code == 201, r.get_json()
    assert r.headers["Cache-Control"] == "no-store"
    env = env_of(r)
    assert set(env) == {"DUCKLAKE_BASE_URL", "DUCKLAKE_PROJECT", "DUCKLAKE_API_KEY"}
    assert env["DUCKLAKE_PROJECT"] == "my_app" and env["DUCKLAKE_BASE_URL"] == "http://localhost"
    assert r.get_json()["env"].startswith("# ")
    assert server("GET", "/projects", key=env["DUCKLAKE_API_KEY"]).status_code == 200
    # The key is only for this project
    assert [k["projects"] for k in server("GET", "/api-keys").get_json()["keys"]] == [["my_app"]]
    assert server("GET", "/projects/other", key=env["DUCKLAKE_API_KEY"]).get_json()["type"] == "project_key"


def test_console_url_is_used(load_app):  # noqa: F811
    client = load_app(server={"console_url": "https://ducklake.example.com/"}).app.test_client()
    r = client.post(URL, json={"project_id": "a"}, environ_base={"REMOTE_ADDR": "10.0.2.50"})
    assert env_of(r) == {"DUCKLAKE_BASE_URL": "https://ducklake.example.com", "DUCKLAKE_PROJECT": "a"}


def test_second_key_is_refused(server):  # noqa: F811
    assert server("POST", URL, json={"project_id": "a", "api_key": True}).status_code == 201
    assert server("POST", URL, json={"project_id": "A", "api_key": True}).status_code == 409
    assert server("POST", URL, json={"project_id": "a"}).status_code == 201  # without one it is only updated


def test_warehouse_only(server):  # noqa: F811
    r = server("POST", URL, json={"project_id": "films", "ducklake": False, "api_key": True})
    key = env_of(r)["DUCKLAKE_API_KEY"]
    assert server("POST", "/ducklake/query", key=key, json={"sql": "SELECT 1"}).get_json()["type"] == "warehouse_only_key"
    assert [k["warehouse_only"] for k in server("GET", "/api-keys").get_json()["keys"]] == [True]


def test_only_admins(server):  # noqa: F811
    key = server.make_key()
    body = {"project_id": "a", "api_key": True}
    assert server("POST", URL, key=key, json=body).get_json()["type"] == "admin_only"
    assert server("POST", URL, ip=OUTSIDE_IP, json=body).status_code == 403
    codes = _require_keys(server)
    assert server("POST", URL, json=body).get_json()["type"] == "admin_login_required"
    assert server("POST", "/auth/login", json={"email": EMAIL, "code": codes[0]}).status_code == 200
    assert server("POST", URL, json=body, headers={"Origin": "https://evil.example"}).status_code == 403
    assert server("POST", URL, json=body).status_code == 201


@pytest.mark.parametrize("body", [
    None, [], {}, {"project_id": " "}, {"project_id": 5}, {"project_id": "default"}, {"project_id": "postgres"},
    {"project_id": "project_apps"}, {"project_id": "pg_x"}, {"project_id": "template1"},
    {"project_id": "a", "api_key": "yes"}, {"project_id": "a", "postgres": "yes"},
    {"project_id": "a", "postgres": {"superuser": True}}, {"project_id": "a", "postgres": {"pgvector": 1}},
    {"project_id": "a", "ducklake": False, "warehouse": False, "api_key": True}, {"project_id": "a", "description": 1},
])
def test_bad_requests(server, body):  # noqa: F811
    assert server("POST", URL, json=body).status_code == 400
    assert server("GET", "/api-keys").get_json()["keys"] == []


def test_without_postgres_nothing_is_made(server):  # noqa: F811
    r = server("POST", URL, json={"project_id": "a", "postgres": True, "api_key": True})
    assert r.status_code == 503
    assert server("GET", "/api-keys").get_json()["keys"] == []


def test_a_project_may_be_called_setup(server):  # noqa: F811
    assert server("POST", "/projects", json={"project_id": "setup"}).status_code == 200
    assert server("GET", URL).status_code in (200, 404)  # the project's page, not "method not allowed"


@pytest.mark.parametrize("pg,expected", [
    ({"apps_host": "10.9.9.9", "host": "db"}, "10.9.9.9"),
    ({"host": "10.0.2.7"}, "10.0.2.7"),
    ({"host": "/run/postgresql", "network_mode": "local", "allowed_cidrs": ["10.0.2.0/24"]}, "127.0.0.1"),
    ({"allowed_cidrs": ["127.0.0.1/32", "::1/128"]}, "127.0.0.1"),
    ({"allowed_cidrs": ["203.0.113.0/24", "nonsense"]}, "127.0.0.1"),  # a network this machine isn't in
])
def test_postgres_host(pg, expected):
    assert project_setup.postgres_host({"postgres": pg}) == expected


# ------------------------------------------------------------------------------------------------ with PostgreSQL
@pytest.fixture
def pg_server(request, monkeypatch):
    """A server whose metadata database is TEST_POSTGRES, and the name of a project to make there."""
    psycopg = pytest.importorskip("psycopg")
    info = os.environ.get("TEST_POSTGRES")
    if not info:
        pytest.skip("TEST_POSTGRES is not set")
    pg = dict(part.split("=", 1) for part in info.split())
    # Settings from the environment, as from a .env file, would win over the test's
    for option, value in {"HOST": pg["host"], "PORT": pg["port"], "USER": pg["user"], "PASSWORD": pg.get("password", ""),
                          "DBNAME": pg["dbname"], "SSLMODE": "prefer", "NETWORK_MODE": "trusted_network"}.items():
        monkeypatch.setenv(f"PG_{option}", value)
    for option in ("SSLCERT", "SSLKEY", "SSLROOTCERT"):
        monkeypatch.delenv(f"PG_{option}", raising=False)
    call = request.getfixturevalue("server")
    monkeypatch.setattr(DuckLake, "psycopg", psycopg)
    call.name, call.info, call.pg = f"setup_{time.time_ns()}", info, pg
    call.app.CONFIG["postgres"]["apps_host"] = pg["host"]
    yield call
    DuckLake.close_pg_pool()
    with psycopg.connect(info, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {call.name} WITH (FORCE)")
        conn.execute(f"DROP ROLE IF EXISTS {call.name}")


def in_postgres(call):
    with DuckLake.psycopg.connect(call.info) as conn:
        return conn.execute("SELECT (SELECT count(*) FROM pg_database WHERE datname = %s), "
                            "(SELECT count(*) FROM pg_roles WHERE rolname = %s)", (call.name, call.name)).fetchone()


def test_database_and_account(pg_server):
    r = pg_server("POST", URL, json={"project_id": pg_server.name, "postgres": {"pgvector": True}, "api_key": True})
    assert r.status_code == 201, r.get_json()
    env = env_of(r)
    assert env["PG_DB"] == env["PG_USER"] == pg_server.name and env["PG_HOST"] == pg_server.pg["host"]
    psycopg = DuckLake.psycopg
    login = dict(host=env["PG_HOST"], port=env["PG_PORT"], user=env["PG_USER"], password=env["PG_PASSWORD"])
    with psycopg.connect(**login, dbname=env["PG_DB"], autocommit=True) as conn:
        conn.execute("CREATE TABLE notes (id int, embedding vector(3))")
        conn.execute("INSERT INTO notes VALUES (1, '[1,2,3]')")
        conn.execute("CREATE INDEX ON notes USING hnsw (embedding vector_cosine_ops)")
        assert conn.execute("SELECT id FROM notes ORDER BY embedding <=> '[1,2,3]'").fetchone() == (1,)
        assert conn.execute("SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, pg_has_role(rolname, 'project_apps', 'member')"
                            " FROM pg_roles WHERE rolname = current_user").fetchone() == (False, False, False, False, True)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("CREATE DATABASE other")
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(**{**login, "password": "wrong"}, dbname=env["PG_DB"])


def test_projects_cannot_open_each_others_database(pg_server):
    first = env_of(pg_server("POST", URL, json={"project_id": pg_server.name, "postgres": True}))
    other = f"{pg_server.name}_b"
    psycopg = DuckLake.psycopg
    try:
        assert pg_server("POST", URL, json={"project_id": other, "postgres": {"pgvector": False}}).status_code == 201
        with pytest.raises(psycopg.OperationalError, match="permission denied|no pg_hba.conf entry"):
            psycopg.connect(host=first["PG_HOST"], port=first["PG_PORT"], user=first["PG_USER"],
                            password=first["PG_PASSWORD"], dbname=other)
    finally:
        project_setup.drop_new_database(pg_server.app.CONFIG, other)


def test_an_existing_database_is_left_alone(pg_server):
    env = env_of(pg_server("POST", URL, json={"project_id": pg_server.name, "postgres": True}))
    r = pg_server("POST", URL, json={"project_id": pg_server.name, "postgres": True, "api_key": True})
    assert r.status_code == 409
    assert pg_server("GET", "/api-keys").get_json()["keys"] == []
    DuckLake.psycopg.connect(host=env["PG_HOST"], port=env["PG_PORT"], user=env["PG_USER"],
                             password=env["PG_PASSWORD"], dbname=env["PG_DB"]).close()


def test_a_failure_removes_what_was_made(pg_server, monkeypatch):
    def fail(*args, **kwargs):
        raise project_setup.SetupError("disk is full", 500)
    monkeypatch.setattr(pg_server.app.ducklake_engine, "create_project", fail)
    r = pg_server("POST", URL, json={"project_id": pg_server.name, "postgres": True, "api_key": True})
    assert r.status_code == 500 and in_postgres(pg_server) == (0, 0)
    assert pg_server("GET", "/api-keys").get_json()["keys"] == []


def test_a_failure_inside_postgres_removes_the_account(pg_server, monkeypatch):
    connect = project_setup._connect

    def broken(config, dbname=None):
        if dbname:
            raise project_setup.SetupError("PostgreSQL does not answer", 503)
        return connect(config)
    monkeypatch.setattr(project_setup, "_connect", broken)
    assert pg_server("POST", URL, json={"project_id": pg_server.name, "postgres": True}).status_code == 503
    assert in_postgres(pg_server) == (0, 0)
