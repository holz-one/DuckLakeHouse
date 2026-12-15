import io
import json
import subprocess
import sys

import ducklakehouse
from ducklakehouse import DuckLakeClient
from ducklakehouse.config import config_path


def test_client_is_importable_from_package_root():
    assert DuckLakeClient.__module__ == "ducklakehouse.client"


def test_client_query_posts_sql(monkeypatch):
    seen = {}

    class FakeResponse(io.BytesIO):
        status = 200
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["body"] = json.loads(req.data.decode())
        return FakeResponse(json.dumps({"status": "success", "columns": ["a"], "rows": [[1]]}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    res = DuckLakeClient("http://lake.test:5000").query("SELECT 1 AS a")
    assert seen["url"] == "http://lake.test:5000/ducklake/query"
    assert "SELECT 1" in json.dumps(seen["body"])
    assert res.rows == [[1]]


def test_config_path_resolution(monkeypatch, tmp_path):
    monkeypatch.delenv("DUCKLAKEHOUSE_CONFIG", raising=False)
    monkeypatch.setenv("DUCKLAKEHOUSE_HOME", str(tmp_path))
    assert config_path() == (tmp_path / "server.yaml").resolve()
    monkeypatch.setenv("DUCKLAKEHOUSE_CONFIG", str(tmp_path / "x.yaml"))
    assert config_path() == (tmp_path / "x.yaml").resolve()


def test_cli_version():
    out = subprocess.run([sys.executable, "-m", "ducklakehouse.cli", "--version"], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ducklakehouse.__version__
