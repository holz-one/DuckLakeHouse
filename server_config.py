"""Settings and access checks shared by the lake server (app.py) and the Warehouse file server (warehouse_server.py)."""

import ipaddress
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from flask import request

import auth
from CertManager import default_cert_config

logger = logging.getLogger("DuckLake-AI")

SESSION_COOKIE = "ducklake_admin"

BASE_DIR = Path(__file__).resolve().parent

def load_dotenv_file(filepath: Optional[Path] = None):
    """Loads key-value pairs from .env into os.environ without overriding existing env."""
    if filepath is None:
        filepath = BASE_DIR / ".env"
    if not filepath.exists():
        return
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k and k not in os.environ:
                    os.environ[k] = v
        logger.info(f"Loaded environment variables from {filepath}")
    except Exception as e:
        logger.warning(f"Failed to read .env file at {filepath}: {e}")

def load_server_config(filepath: Optional[Path] = None) -> Dict[str, Any]:
    """Loads server.yaml and merges environment variable overrides."""
    if filepath is None:
        env_cfg = os.getenv("SERVER_CONFIG")
        filepath = Path(env_cfg) if env_cfg else (BASE_DIR / "server.yaml")
    
    cfg: Dict[str, Any] = {
        "server": {
            "host": "0.0.0.0",
            "port": 5000,
            # The Warehouse file server (warehouse_server.py), and its address if clients need another
            # one than this server's name with that port, such as https://warehouse.lab.example.com
            "warehouse_port": 5001,
            "warehouse_url": "",
            # The console's address, for the link on the file server's page, such as https://ducklake.lab.example.com
            "console_url": "",
            "debug": False,
            "cors_enabled": True,
            # Browser origins allowed to call the API cross-site. Empty = same-origin only.
            # Use ["*"] to restore the old allow-everything behaviour.
            "cors_origins": [],
        },
        "postgres": {
            "host": "",
            "port": 5432,
            "dbname": "",  # empty = same as user
            "user": "",    # empty = the account running this server
            "password": "",
            "network_mode": "trusted_network",
            "allowed_cidrs": ["127.0.0.1/32", "::1/128", "10.0.2.0/24"],
            "apps_host": "",  # empty = this server's address in allowed_cidrs
            "sslmode": "prefer",
            "sslrootcert": "",
            "sslcert": "",
            "sslkey": "",
            "pgbouncer_pool_mode": "session",
            "connect_timeout": 10,
            "min_connections": 1,
            "max_connections": 5,
        },
        "storage": {
            "ducklake_silver_dir": "/srv/DuckLakeSilver",
            "ducklake_gold_dir": "/srv/DuckLakeGold",
            "warehouse_dir": "/srv/Warehouse",
            "models_dir": "models",
            "db_cache_dir": "/cluster/database",
            "max_upload_size_mb": 250,
        },
        "ducklake": {
            # False: this server only has a Warehouse; another one has the lake
            "enabled": True,
            "memory_limit": "1GB",
            "threads": 4,
            "max_query_rows": 5000,
            # Queries of lake tables of at least this size go to a helper node, if one is set up
            "helper_min_mb": 20,
            "auto_scan_on_startup": True,
            "auto_create_views": True,
            # Limit DuckDB file access to the lakes, warehouse mounts and upload staging dir.
            "sandbox": True,
        },
        "ai": {
            "enabled": True,
            # "auto" picks by machine type; or a list from: rv2, rkllm, huggingface, ollama
            "backends": "auto",
            "ollama_url": "",
            "default_context_length": 2048,
            "default_max_tokens": 256,
            "default_temperature": 0.7,
            "repetition_penalty": 1.1,
            # Only for rkllm so far:
            "thinking": False,           # whether models that can switch it think, if the request doesn't say
            "max_queue": 3,              # requests that wait or run before others get a 429. Keep it below the server's threads
            "idle_unload_seconds": 900,  # frees the memory of a model nobody used for this long; 0 = never
            "rkllm_library": "/usr/lib/librkllmrt.so",
            "rknn_library": "/usr/lib/librknnrt.so",  # for images
        },
        "security": {
            "allow_remote_ai": False,
            "ai_allowed_cidrs": ["10.0.2.0/24", "127.0.0.1/32", "::1/128"],
            "trust_forwarded_for": True,
            # X-Forwarded-For / X-Real-IP are only honoured when the direct peer is one of these
            # (e.g. Caddy on the same host). Requests from anywhere else use the socket address.
            "trusted_proxies": ["127.0.0.1/32", "::1/128"],
            # Networks allowed to change config, certificates and services.
            "admin_cidrs": ["10.0.2.0/24", "127.0.0.1/32", "::1/128"],
        },
        # Admin sign-in. Takes effect once an admin is enrolled with `python auth.py add <email>`.
        "auth": {
            "enabled": True,
            "session_idle_minutes": 30,
            "session_max_hours": 12,
            # Refuse data requests that have neither an application API key nor an admin session.
            "require_api_key": False,
        },
        "certificates": default_cert_config(),
    }

    if filepath.exists():
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f)
                if isinstance(loaded, dict):
                    for section, values in loaded.items():
                        if isinstance(values, dict) and section in cfg:
                            cfg[section].update(values)
                        else:
                            cfg[section] = values
            logger.info(f"Loaded configuration from {filepath}")
        except Exception as e:
            logger.error(f"Error parsing {filepath}, falling back to defaults: {e}")

    # Environment variable overrides
    if os.getenv("SERVER_HOST"):
        cfg["server"]["host"] = os.getenv("SERVER_HOST")
    if os.getenv("SERVER_PORT"):
        cfg["server"]["port"] = int(os.getenv("SERVER_PORT"))
    if os.getenv("PG_HOST"):
        cfg["postgres"]["host"] = os.getenv("PG_HOST")
    if os.getenv("PG_PORT"):
        cfg["postgres"]["port"] = int(os.getenv("PG_PORT"))
    if os.getenv("PG_DBNAME"):
        cfg["postgres"]["dbname"] = os.getenv("PG_DBNAME")
    if os.getenv("PG_USER"):
        cfg["postgres"]["user"] = os.getenv("PG_USER")
    if os.getenv("PG_PASSWORD") is not None:
        cfg["postgres"]["password"] = os.getenv("PG_PASSWORD")
    if os.getenv("PG_NETWORK_MODE"):
        cfg["postgres"]["network_mode"] = os.getenv("PG_NETWORK_MODE")
    if os.getenv("PG_SSLMODE"):
        cfg["postgres"]["sslmode"] = os.getenv("PG_SSLMODE")
    if os.getenv("PG_SSLROOTCERT"):
        cfg["postgres"]["sslrootcert"] = os.getenv("PG_SSLROOTCERT")
    if os.getenv("PG_SSLCERT"):
        cfg["postgres"]["sslcert"] = os.getenv("PG_SSLCERT")
    if os.getenv("PG_SSLKEY"):
        cfg["postgres"]["sslkey"] = os.getenv("PG_SSLKEY")
    if os.getenv("DUCKLAKE_MEMORY_LIMIT"):
        cfg["ducklake"]["memory_limit"] = os.getenv("DUCKLAKE_MEMORY_LIMIT")
    if os.getenv("DUCKLAKE_THREADS"):
        cfg["ducklake"]["threads"] = int(os.getenv("DUCKLAKE_THREADS"))

    cfg["storage"]["models_dir"] = str(BASE_DIR / cfg["storage"]["models_dir"])  # absolute paths are kept as they are

    # Backwards compatibility if legacy storage.ducklake_dir is specified in older server.yaml
    if "ducklake_dir" in cfg["storage"] and not cfg["storage"].get("ducklake_silver_dir"):
        cfg["storage"]["ducklake_silver_dir"] = cfg["storage"]["ducklake_dir"]

    # Cleanup legacy typo symlink /srv/Wearhouse if detected (valid symlinks inside /srv/Warehouse are preserved)
    if os.path.islink("/srv/Wearhouse"):
        try:
            os.unlink("/srv/Wearhouse")
        except Exception:
            pass

    return cfg


def ip_in_cidrs(client_ip: str, cidrs: List[str]) -> bool:
    """True if client_ip falls inside any of the given CIDR networks."""
    try:
        ip = ipaddress.ip_address(str(client_ip).strip())
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        for cidr in cidrs or []:
            if ip in ipaddress.ip_network(str(cidr).strip(), strict=False):
                return True
    except ValueError:
        pass
    return False


def client_ip(config: Dict[str, Any]) -> str:
    """
    Returns the real client IP.

    Forwarding headers are only trusted when the TCP peer is a configured trusted proxy;
    otherwise any client could claim an allowed address by sending X-Forwarded-For.
    With a trusted peer, the X-Forwarded-For chain is walked from the right and the first
    address that is not itself a trusted proxy is used.
    """
    peer = request.remote_addr or "127.0.0.1"
    sec = config["security"]
    trusted = sec.get("trusted_proxies", ["127.0.0.1/32", "::1/128"])
    if not sec.get("trust_forwarded_for", True) or not ip_in_cidrs(peer, trusted):
        return peer
    x_forwarded = request.headers.get("X-Forwarded-For")
    if x_forwarded:
        hops = [h.strip() for h in x_forwarded.split(",") if h.strip()]
        for hop in reversed(hops):
            if not ip_in_cidrs(hop, trusted):
                return hop
        if hops:
            return hops[0]
    x_real_ip = request.headers.get("X-Real-IP")
    if x_real_ip:
        return x_real_ip.strip()
    return peer


def is_https(config: Dict[str, Any]) -> bool:
    """True if the browser's connection is HTTPS, directly or through a trusted proxy."""
    if request.is_secure:
        return True
    trusted = config["security"].get("trusted_proxies", ["127.0.0.1/32", "::1/128"])
    return (
        ip_in_cidrs(request.remote_addr or "", trusted)
        and request.headers.get("X-Forwarded-Proto", "").split(",")[-1].strip().lower() == "https"
    )


def presented_api_key() -> Optional[str]:
    """The DuckLakeHouse API key sent with this request, if any. Other bearer tokens are ignored."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    key = token.strip() if scheme.lower() == "bearer" else request.headers.get("X-API-Key", "").strip()
    return key if key.startswith(auth.API_KEY_PREFIX) else None


def auth_store(config: Dict[str, Any]) -> auth.AuthStore:
    cfg = config.get("auth", {})
    return auth.AuthStore(
        Path(config["storage"]["db_cache_dir"]) / "auth.sqlite3",
        idle_minutes=cfg.get("session_idle_minutes", 30),
        max_hours=cfg.get("session_max_hours", 12),
    )
