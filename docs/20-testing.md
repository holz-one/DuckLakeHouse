# Running the tests

GitHub runs the linter and tests on every pull request and on every push to `main`. The tests use temporary folders, so they need no AI model, and the few that need PostgreSQL are skipped unless `TEST_POSTGRES` names a server for them. To run them yourself on a development machine (Python 3.11 or newer):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/ruff check .
.venv/bin/pytest -q
```
