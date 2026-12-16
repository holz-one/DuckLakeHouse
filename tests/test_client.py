"""Python client tests (no server needed)."""

import io
import json

from ducklake_client import DuckLakeClient


def test_client_query_posts_sql(monkeypatch):
    seen = {}

    class FakeResponse(io.BytesIO):
        status = 200
        headers = {"Content-Type": "application/json"}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["redirected"] = req.headers
        seen["body"] = json.loads(req.data.decode())
        return FakeResponse(json.dumps({"status": "success", "columns": ["a"], "rows": [[1]]}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    res = DuckLakeClient("http://lake.test:5000", api_key="dlh_test").query("SELECT 1 AS a")
    assert seen["url"] == "http://lake.test:5000/ducklake/query"
    assert seen["body"]["query"] == "SELECT 1 AS a"
    assert res.rows == [[1]]
    assert seen["auth"] == "Bearer dlh_test"
    assert "Authorization" not in seen["redirected"]  # never follows a redirect to another server
