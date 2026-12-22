# Running the tests

GitHub runs the linter and tests on every pull request and on every push to `main`. The tests use temporary folders, so they need no AI model, and the few that need PostgreSQL are skipped unless `TEST_POSTGRES` names a server for them. To run them yourself on a development machine (Python 3.11 or newer):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/ruff check .
.venv/bin/pytest -q
```

With Docker, the PostgreSQL tests can use a server that is thrown away afterwards:

```bash
docker run -d --rm --name dlh-test-pg -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 pgvector/pgvector:0.6.0-pg16
TEST_POSTGRES="host=127.0.0.1 port=55432 user=postgres password=test dbname=postgres" .venv/bin/pytest -q
docker stop dlh-test-pg
```

Don't point `TEST_POSTGRES` at the real server: the tests create and delete databases and accounts.
