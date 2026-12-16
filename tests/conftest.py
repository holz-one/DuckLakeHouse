import pytest

import DuckLake


@pytest.fixture(autouse=True)
def no_postgres(monkeypatch):
    """Keeps tests off any real PostgreSQL server, and from waiting on connection timeouts."""
    monkeypatch.setattr(DuckLake, "psycopg", None)
