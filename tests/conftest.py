import logging
import os
import sys

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))


@pytest.fixture(scope="session")
def server_app(tmp_path_factory):
    """Import the Flask app against a throwaway config (no PostgreSQL needed)."""
    base = tmp_path_factory.mktemp("dlh")
    cfg = {
        "postgres": {"host": str(base / "no-pg-socket"), "connect_timeout": 1},
        "storage": {
            "ducklake_dir": str(base / "lake"),
            "warehouse_dir": str(base / "warehouse"),
            "db_cache_dir": str(base / "cache"),
            "models_dir": str(base / "models"),
        },
        "ducklake": {"auto_scan_on_startup": False},
        "warehouse": {
            "stores": [
                {"name": "fast", "path": str(base / "nvme" / "Warehouse"), "default": True},
                {"name": "bulk", "path": str(base / "hdd1" / "Warehouse")},
                {"name": "archive", "path": str(base / "hdd2" / "Warehouse"), "read_only": True},
            ],
            "project_stores": {"maildata": "bulk"},
        },
    }
    (base / "hdd2" / "Warehouse").mkdir(parents=True)
    (base / "hdd2" / "Warehouse" / "old.csv").write_text("a\n1\n")
    path = base / "server.yaml"
    path.write_text(yaml.safe_dump(cfg))
    os.environ["DUCKLAKEHOUSE_CONFIG"] = str(path)
    logging.disable(logging.CRITICAL)
    from ducklakehouse.server import app as app_module

    return app_module
