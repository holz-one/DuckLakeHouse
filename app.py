#!/usr/bin/env python3
"""
app.py - DuckLakeHouse Analytical Server & Local AI Inference Engine
====================================================================
Features:
  - DuckLake Architecture (via DuckLake.py module):
      * DuckDB in-memory / attached analytical query engine.
      * PostgreSQL as central metadata catalog (dataset schemas, table registry,
        warehouse inventory, model registry, chat logs, query history).
      * Native DuckLake Silver & Gold Parquet lakes hosted in /srv/DuckLakeSilver & /srv/DuckLakeGold.
      * Raw Bronze data files hosted in /srv/Warehouse (CSV, TSV, JSON, SQLite, Excel, etc.).
  - AI Inference (via aisrv.py module):
      * ONNX Runtime GenAI local LLM inference engine.
      * OpenAI-compatible /v1/models, /v1/chat/completions, /v1/completions (streaming & standard) and /v1/embeddings.
      * Ollama-compatible /api/chat, /api/generate, /api/embed, /api/tags and others (ollama_api.py).
  - Network Security:
      * AI inference endpoints gated strictly to 10.0.2.0/24 (br0 wired network).
      * DuckLake analytical services and console accessible to all clients.
  - Configuration:
      * server.yaml for all deployment parameters.
      * .env for credentials and secrets.
"""

import argparse
import base64
import io
import json
import logging
import os
import platform
import secrets
import select
import shutil
import socket
import struct
import subprocess
import tempfile
import time
from functools import wraps
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

import duckdb
from flask import Flask, Response, jsonify, redirect, render_template, request, g, send_file, stream_with_context
import yaml

# Import dedicated DuckLake, Local AI, and Certificate Manager modules
from DuckLake import (
    NO_LAKE,
    DuckLakeEngine,
    StoreError,
    _sanitize_ident as sanitize_ident,
    close_pg_pool,
    create_store_dir,
    get_pg_connection,
    init_postgres_metadata,
    normalize_storage_config,
    pg_database_name,
    pg_user_name,
    store_root,
    validate_storage_sources,
)
from ai_backends import BadRequest, QueueFull
from aisrv import AIEngine
from CertManager import CertManager, default_cert_config, init_cert_tables
import auth
import file_links
import helpers
import machines
import model_downloads
import nodes
import ollama_api
import ownership
import project_keys
import project_setup
import server_config
import totp_qr
import uploads
import viewer
from server_config import BASE_DIR, SESSION_COOKIE, ip_in_cidrs, load_dotenv_file, load_server_config, presented_api_key

# ==============================================================================
# Logging Configuration
# ==============================================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("DuckLake-AI")

# ==============================================================================
# Configuration & Environment Management
# ==============================================================================
# Load .env first
load_dotenv_file()

def save_server_config(updates: Dict[str, Any], filepath: Optional[Path] = None) -> Dict[str, Any]:
    """Updates server.yaml file and reloads in-memory CONFIG."""
    global CONFIG
    if filepath is None:
        filepath = Path(os.getenv("SERVER_CONFIG") or BASE_DIR / "server.yaml")

    current = {}
    if filepath.exists():
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                current = yaml.safe_load(f) or {}
        except Exception as e:
            logger.error(f"Failed to read existing config: {e}")

    for section, values in updates.items():
        if isinstance(values, dict) and section in current and isinstance(current[section], dict):
            current[section].update(values)
        else:
            current[section] = values

    # The Warehouse file server reads this file too, and must never see half of it
    target = Path(os.path.realpath(filepath))
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.dump(current, f, default_flow_style=False, sort_keys=False)
        if target.exists():
            shutil.copymode(target, tmp)
        os.replace(tmp, target)
    except BaseException:
        os.remove(tmp)
        raise

    CONFIG = load_server_config(filepath)
    return CONFIG

CONFIG = load_server_config()

# Ensure Medallion directories exist (gracefully skip if running unprivileged outside /srv)
_wh_srcs, _dl_srcs = normalize_storage_config(CONFIG)
validate_storage_sources(_wh_srcs, _dl_srcs)
for _wh in _wh_srcs:
    try:
        create_store_dir(_wh)
    except OSError as _e:
        logger.warning(f"Cannot create Bronze warehouse dir {_wh['path']}: {_e}")
for _dl in _dl_srcs:
    if not _dl["data_path"].startswith("s3://"):
        try:
            os.makedirs(_dl["data_path"], exist_ok=True)
        except PermissionError:
            logger.warning(f"Cannot create DuckLake dir {_dl['data_path']} (permission denied)")
try:
    os.makedirs(CONFIG["storage"]["db_cache_dir"], exist_ok=True)
except PermissionError:
    logger.warning(f"Cannot create db_cache_dir {CONFIG['storage']['db_cache_dir']} (permission denied)")

# Security & Network Access Control
# ==============================================================================
def get_client_ip() -> str:
    return server_config.client_ip(CONFIG)

def is_https_request() -> bool:
    return server_config.is_https(CONFIG)

def auth_store() -> auth.AuthStore:
    return server_config.auth_store(CONFIG)

def is_ip_allowed_for_ai(client_ip: str) -> bool:
    """
    Checks if client IP is permitted for AI features.
    If security.allow_remote_ai is True, all clients are permitted.
    Otherwise checks security.ai_allowed_cidrs (default 10.0.2.0/24 + loopback).
    DuckLake features are accessible cluster-wide.
    """
    if CONFIG["security"].get("allow_remote_ai", False):
        return True
    allowed_cidrs = CONFIG["security"].get("ai_allowed_cidrs", ["10.0.2.0/24", "127.0.0.1/32", "::1/128"])
    return ip_in_cidrs(client_ip, allowed_cidrs)

def require_ai_network(f):
    """Decorator to enforce that AI features are only accessible from allowed networks unless allow_remote_ai is enabled."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        client_ip = get_client_ip()
        if not is_ip_allowed_for_ai(client_ip):
            allowed_cidrs = CONFIG["security"].get("ai_allowed_cidrs", ["10.0.2.0/24"])
            logger.warning(f"Forbidden AI access attempt from {client_ip}. Required networks: {allowed_cidrs}")
            return jsonify({
                "error": {
                    "message": f"Access denied: Remote AI is disabled and client IP is outside allowed networks ({allowed_cidrs}). Enable 'Allow Remote AI' in Settings to permit remote access.",
                    "type": "network_access_denied",
                    "client_ip": client_ip,
                    "allowed_networks": allowed_cidrs,
                    "allow_remote_ai": False
                }
            }), 403
        return f(*args, **kwargs)
    return decorated_function


# ==============================================================================
# Instantiate Engines & Initialize Metadata Catalog
# ==============================================================================
ownership.wait_for_postgres(CONFIG)
try:
    ownership.claim(CONFIG)
    init_postgres_metadata(CONFIG)
    init_cert_tables(lambda: get_pg_connection(CONFIG))
except ownership.NotOwner:
    raise  # two servers would damage the records of one lake
except Exception as _e:
    if ownership.is_remote(str(CONFIG["postgres"].get("host") or "")):
        raise  # it answered a moment ago; without an answer about the owner, try again
    logger.warning(f"Deferred PostgreSQL initialization: {_e}")

ducklake_engine = DuckLakeEngine(CONFIG)
ai_engine = AIEngine(CONFIG, get_pg_conn_fn=get_pg_connection)
cert_manager = CertManager(CONFIG, get_pg_conn_fn=get_pg_connection)
try:
    ai_engine.sync_models()
except Exception as _e:
    logger.warning(f"Deferred AI models sync: {_e}")
# Service Management (Adminer & AI Chat Memory Toggles)
# ==============================================================================
def get_service_status(service_name: str) -> Dict[str, Any]:
    """Checks status and memory usage of background services (systemctl for Adminer, in-memory for AI/Remote AI)."""
    if service_name == "remote_ai":
        enabled = bool(CONFIG["security"].get("allow_remote_ai", False))
        return {
            "service": "remote_ai",
            "status": "enabled" if enabled else "restricted",
            "is_active": enabled,
            "allow_remote_ai": enabled,
            "allowed_cidrs": CONFIG["security"].get("ai_allowed_cidrs", [])
        }

    if service_name == "ai":
        enabled = CONFIG["ai"].get("enabled", True)
        loaded_names = ai_engine.get_loaded_models()
        return {
            "service": "ai",
            "status": "active" if enabled else "stopped",
            "is_active": enabled,
            "memory_mb": 0.0,
            "loaded_models": loaded_names,
            "loaded_models_count": len(loaded_names),
            "backends": ai_engine.backend_status(),
            "available": ai_engine.is_available
        }

    try:
        res = subprocess.run(
            ["systemctl", "is-active", service_name],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        is_active = res.stdout.strip() == "active"
        
        mem_mb = 0.0
        if is_active:
            mem_res = subprocess.run(
                ["systemctl", "show", service_name, "--property=MemoryCurrent"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            for line in mem_res.stdout.splitlines():
                if line.startswith("MemoryCurrent="):
                    val = line.split("=")[1].strip()
                    if val.isdigit() and 0 < int(val) < 18446744073709551615:
                        mem_mb = round(int(val) / (1024 * 1024), 1)

        return {
            "service": service_name,
            "status": "running" if is_active else "stopped",
            "is_active": is_active,
            "memory_mb": mem_mb,
            "port": 8080 if service_name == "adminer" else None
        }
    except Exception as e:
        return {"service": service_name, "status": "unknown", "error": str(e)}

def set_service_state(service_name: str, action: str) -> Tuple[Dict[str, Any], int]:
    """Starts, stops, or restarts a service (systemctl for Adminer, engine/policy toggle for AI & Remote AI)."""
    valid_actions = {"start", "stop", "restart", "toggle", "enable", "disable", "on", "off"}
    if action not in valid_actions:
        return {"status": "error", "error": f"Invalid action '{action}'. Valid: {list(valid_actions)}"}, 400

    if service_name == "remote_ai":
        curr_active = bool(CONFIG["security"].get("allow_remote_ai", False))
        if action == "toggle":
            new_state = not curr_active
        elif action in {"start", "restart", "enable", "on"}:
            new_state = True
        else:
            new_state = False

        CONFIG["security"]["allow_remote_ai"] = new_state
        logger.info(f"Remote AI access {'ENABLED (all IPs allowed)' if new_state else 'DISABLED (CIDR restricted)'}.")

        try:
            save_server_config({"security": {"allow_remote_ai": new_state}})
        except Exception as e:
            logger.warning(f"Failed to persist allow_remote_ai to server.yaml: {e}")

        return {
            "status": "success",
            "action_executed": "enable" if new_state else "disable",
            "service_status": get_service_status("remote_ai")
        }, 200

    if service_name == "ai":
        curr_active = CONFIG["ai"].get("enabled", True)
        if action == "toggle":
            new_state = not curr_active
        elif action in {"start", "restart", "enable", "on"}:
            new_state = True
        else:
            new_state = False

        CONFIG["ai"]["enabled"] = new_state
        unloaded_count = 0
        if not new_state:
            unloaded_count = ai_engine.unload_all()
            logger.info(f"AI service disabled: unloaded {unloaded_count} model(s) from RAM.")
        else:
            logger.info("AI service enabled.")

        try:
            save_server_config({"ai": {"enabled": new_state}})
        except Exception as e:
            logger.warning(f"Failed to persist AI state to server.yaml: {e}")

        return {
            "status": "success",
            "action_executed": "start" if new_state else "stop",
            "models_unloaded": unloaded_count,
            "service_status": get_service_status("ai")
        }, 200

    if action == "toggle":
        curr = get_service_status(service_name)
        action = "stop" if curr.get("is_active") else "start"

    try:
        res = subprocess.run(
            ["sudo", "systemctl", action, service_name],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        if res.returncode != 0:
            return {"status": "error", "error": f"systemctl {action} failed: {res.stderr.strip()}"}, 500

        time.sleep(0.5)
        new_status = get_service_status(service_name)
        return {
            "status": "success",
            "action_executed": action,
            "service_status": new_status
        }, 200
    except Exception as e:
        return {"status": "error", "error": str(e)}, 500

# ==============================================================================
# Flask Application & Endpoints
# ==============================================================================
app = Flask(__name__)


@app.errorhandler(StoreError)
def warehouse_store_error(error):
    return jsonify({"status": "error", "error": str(error)}), error.status


def own_file(path: Optional[Path]) -> Optional[Path]:
    """The path, or None if the request's API key is limited to other projects than the file's."""
    return path if path is None or g.projects is None or ducklake_engine.project_of(path) in g.projects else None


def check_own_file(path: Optional[Path]):
    """Raises an error if the request's API key has no access to the project of this file."""
    if path and not own_file(path):
        raise StoreError(uploads.NOT_YOURS, 403)


def shown_sources() -> Dict[str, Any]:
    """The stores and lakes. A key limited to some projects doesn't get the names of all folders."""
    sources = ducklake_engine.list_sources()
    if g.projects is not None:
        for store in sources["warehouse_sources"]:
            store["mounts"] = []
    return sources


def lake_dir(path: Optional[Path]) -> Optional[str]:
    return str(path) if path else None


def requested_store():
    """The Warehouse store named by the request (?store= or a form field), or None to let the server choose."""
    return (request.args.get("store") or request.form.get("store") or "").strip() or None

_secret_key = os.getenv("SECRET_KEY", "")
if not _secret_key or _secret_key == "generate_random_secret_here":
    logger.warning("SECRET_KEY is not set; using a random per-process key. Set SECRET_KEY in .env.")
    _secret_key = secrets.token_hex(32)
app.secret_key = _secret_key
app.config["MAX_CONTENT_LENGTH"] = CONFIG["storage"].get("max_upload_size_mb", 250) * 1024 * 1024

@app.after_request
def apply_cors_and_headers(response):
    origin = request.headers.get("Origin")
    allowed_origins = CONFIG["server"].get("cors_origins", []) or []
    if CONFIG["server"].get("cors_enabled", True) and origin and allowed_origins:
        if "*" in allowed_origins:
            response.headers["Access-Control-Allow-Origin"] = "*"
        elif origin in allowed_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.vary.add("Origin")
        else:
            response.vary.add("Origin")
            return response
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-API-Key, X-Requested-With"
    return response

# Endpoints that change server configuration, certificates or system services. Once an admin
# is enrolled these require sign-in; until then they are limited to
# security.admin_cidrs.
ADMIN_ENDPOINTS = {
    "adminer_service_control", "ai_service_control", "remote_ai_control",
    "server_config_endpoint", "ducklake_options",
    "certs_config_endpoint", "certs_generate_endpoint", "certs_apply_caddy_endpoint",
    "certs_create_token_endpoint", "certs_revoke_token_endpoint",
    "local_ca_init_endpoint", "local_ca_certs_collection", "local_ca_cert_revoke",
    "local_ca_cert_delete", "local_ca_cert_install_token",
    "api_keys_collection", "api_key_item", "project_setup_endpoint",
    "nodes_collection", "node_item", "node_helper", "node_status", "node_tables", "node_copy",
    "node_warehouse", "node_warehouse_files", "node_warehouse_preview", "node_warehouse_link",
    "machines_collection", "machine_item", "machine_status", "machines_push",
    *model_downloads.ENDPOINTS,
}

# These show another server's data with the key stored here, so even reading is for admins
ADMIN_READ_ENDPOINTS = {"node_status", "node_tables", "node_warehouse", "node_warehouse_files", "node_warehouse_preview",
                        "machines_collection", "machine_status",
                        *model_downloads.READ_ENDPOINTS}

# GET requests that do work, which a read-only key may not start
CHANGING_GET_ENDPOINTS = {"ducklake_sync"}
# POST requests that change nothing
READING_POST_ENDPOINTS = {"warehouse_link", "helper_query"}

# What needs a lake on this server
LAKE_ENDPOINTS = {
    "ducklake_query", "ducklake_convert", "ducklake_promote", "ducklake_flush", "project_flush", "ducklake_compact",
    "project_compact", "ducklake_expire", "ducklake_cleanup", "ducklake_snapshots", "ducklake_options",
    "ducklake_table_resource", "ducklake_table_download", "ducklake_upload", "ducklake_insert", "project_table_endpoint",
    "node_copy", "node_helper",
}

# All that a Warehouse-only key may use
WAREHOUSE_ENDPOINTS = {
    "medallion_sources",
    "get_status", "warehouse_categories_list", "warehouse_files_list", "warehouse_file_resource", "warehouse_link",
    "warehouse_upload", "warehouse_write", "project_file_endpoint", "project_files_archive",
    "upload_start", "upload_finish", "upload_cancel",
    "warehouse_projects", "warehouse_browse", "warehouse_view",
}

# Open even when API keys are required: the sign-in page, and certificate endpoints that
# serve public files or check their own one-time token.
PUBLIC_ENDPOINTS = {
    "static", "index", "auth_status", "auth_login", "auth_email_code", "auth_logout",
    "certs_public_download", "certs_download_bundle_endpoint", "certs_bearer_pull_endpoint",
    "local_ca_cert_download", "local_ca_install_script",
    "lake_catalog_copy", "lake_file",  # check the key that helpers get with a query
    "upload_part",  # checks the signature in its address
    "upload_page", "upload_manifest", "upload_worker", "upload_shared", "download_upload_client", "download_android_app",
    "viewer_page",  # only the page: what it shows needs a key or a session
}


def login_required_for_admin() -> bool:
    return bool(CONFIG.get("auth", {}).get("enabled", True)) and auth_store().has_admins()

def _deny(error_type: str, message: str, code: int):
    return jsonify({"status": "error", "error": message, "type": error_type}), code

def check_login_transport():
    """Rejects sign-in traffic that is cross-site, or readable by others on an untrusted network."""
    origin = request.headers.get("Origin")
    if origin and urlsplit(origin).netloc.lower() != request.host.lower():
        return _deny("cross_site_denied", "Cross-site admin requests are not allowed.", 403)
    if not is_https_request() and not ip_in_cidrs(get_client_ip(), CONFIG["security"].get("admin_cidrs", [])):
        return _deny("admin_https_required", "Use the server's https:// address to make admin changes from this network.", 403)
    return None

@app.before_request
def enforce_admin_access():
    if request.endpoint not in ADMIN_ENDPOINTS or request.method == "OPTIONS":
        return None
    if request.method in ("GET", "HEAD") and request.endpoint not in ADMIN_READ_ENDPOINTS:
        return None
    client_ip = get_client_ip()
    if login_required_for_admin():
        denied = check_login_transport()
        if denied:
            return denied
        email = auth_store().session_email(request.cookies.get(SESSION_COOKIE))
        if not email:
            return _deny("admin_login_required", "Sign in as an administrator to make this change.", 401)
        logger.info(f"Admin request {request.method} {request.path} by {email} from {client_ip}")
        return None

    admin_cidrs = CONFIG["security"].get("admin_cidrs", ["10.0.2.0/24", "127.0.0.1/32", "::1/128"])
    if ip_in_cidrs(client_ip, admin_cidrs):
        return None
    logger.warning(f"Forbidden admin request {request.method} {request.path} from {client_ip}")
    return _deny("admin_network_denied", f"Access denied: administrative changes are only allowed from {admin_cidrs}.", 403)

@app.before_request
def enforce_api_key():
    """Checks application API keys, and requires one (or an admin session) when configured to."""
    g.api_client = g.projects = None  # projects: what the key is limited to, or None
    if request.method == "OPTIONS" or request.endpoint is None:
        return None
    key = presented_api_key()
    if key:
        client_ip = get_client_ip()
        if not is_https_request() and not ip_in_cidrs(client_ip, CONFIG["security"].get("admin_cidrs", [])):
            return _deny("https_required", "Use the server's https:// address to send an API key from this network.", 403)
        g.api_client = auth_store().check_api_key(key, client_ip)
        if not g.api_client:
            logger.warning(f"Rejected unknown API key from {client_ip}")
            return _deny("invalid_api_key", "This API key is not valid here. It may have been revoked, or be limited to another network.", 401)
        if request.endpoint not in PUBLIC_ENDPOINTS and (
            request.endpoint in ADMIN_ENDPOINTS or request.endpoint.startswith(("certs_", "local_ca_"))
        ):
            return _deny("admin_only", "API keys cannot be used for server administration.", 403)
        if g.api_client["warehouse_only"] and request.endpoint not in WAREHOUSE_ENDPOINTS | PUBLIC_ENDPOINTS:
            return _deny("warehouse_only_key", "This API key is only for Warehouse files.", 403)
        if g.api_client["read_only"] and request.endpoint not in READING_POST_ENDPOINTS and (
            request.method not in ("GET", "HEAD") or request.endpoint in CHANGING_GET_ENDPOINTS
        ):
            return _deny("read_only_key", "This API key is read-only: it can view and download data, but not change it or run SQL.", 403)
        g.projects = g.api_client["projects"]
        if g.projects is not None and request.endpoint not in PUBLIC_ENDPOINTS:
            refused = project_keys.check_request(g.projects, request)
            if refused:
                return _deny("project_key", refused, 403)
        return None

    if not CONFIG.get("auth", {}).get("require_api_key", False) or request.endpoint in PUBLIC_ENDPOINTS:
        return None
    if auth_store().session_email(request.cookies.get(SESSION_COOKIE)):
        return None if request.method in ("GET", "HEAD") else check_login_transport()
    return _deny("api_key_required", "Send an API key (Authorization: Bearer dlh_...) or sign in as an administrator.", 401)

@app.before_request
def require_lake():
    """After the access checks, so that it tells strangers nothing."""
    if request.method != "OPTIONS" and not ducklake_engine.ducklake_sources and (
        request.endpoint in LAKE_ENDPOINTS
        or request.endpoint == "project_upload" and request.form.get("target", "lake").lower() != "warehouse"
    ):
        return _deny("no_lake", NO_LAKE, 409)
    return None

# ------------------------------------------------------------------------------
# Application API Keys
# ------------------------------------------------------------------------------
@app.route("/api-keys", methods=["GET", "POST"])
def api_keys_collection():
    """Lists application API keys (never the keys themselves), or creates one."""
    if request.method == "GET":
        return jsonify({
            "status": "success",
            "keys": auth_store().list_api_keys(),
            "required": bool(CONFIG.get("auth", {}).get("require_api_key", False)),
        })
    body = request.get_json(silent=True) or {}
    try:
        key = auth_store().create_api_key(body.get("app_name"), body.get("can_pull_certs") is True,
                                          body.get("read_only") is True, body.get("network"),
                                          body.get("warehouse_only") is True, project_keys.clean_projects(body.get("projects")))
    except ValueError as e:
        return jsonify({"status": "error", "error": str(e)}), 400
    logger.info(f"API key created for '{body['app_name']}' from {get_client_ip()}")
    # For the camera of a phone. What follows # is never sent to a server.
    page = f"{'https' if is_https_request() else 'http'}://{request.host}/upload#key={key}"
    try:
        qr = ["".join(str(int(bool(c))) for c in row) for row in totp_qr._pure_python_qr_matrix(page)]
    except ValueError:  # a very long host name
        qr = None
    response = jsonify({"status": "success", "app_name": body["app_name"].strip(), "api_key": key, "upload_qr": qr})
    response.headers["Cache-Control"] = "no-store"
    return response, 201

@app.route("/api-keys/<int:key_id>", methods=["PATCH", "DELETE"])
def api_key_item(key_id):
    """Revokes an application API key (DELETE), or changes its `projects` (PATCH; null = all). Both work immediately."""
    if request.method == "PATCH":
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"projects"}:
            return jsonify({"status": "error", "error": "Send {\"projects\": [...]}, or null for all projects"}), 400
        try:
            projects = project_keys.clean_projects(body["projects"])
        except ValueError as e:
            return jsonify({"status": "error", "error": str(e)}), 400
        if not auth_store().limit_api_key(key_id, projects):
            return jsonify({"status": "error", "error": "API key not found"}), 404
        logger.info(f"API key {key_id} now has access to {', '.join(projects) if projects else 'all projects'}, set from {get_client_ip()}")
        return jsonify({"status": "success", "projects": projects})
    if not auth_store().revoke_api_key(key_id):
        return jsonify({"status": "error", "error": "API key not found"}), 404
    logger.info(f"API key {key_id} revoked from {get_client_ip()}")
    return jsonify({"status": "success"})

# ------------------------------------------------------------------------------
# Linked Servers (Nodes)
# ------------------------------------------------------------------------------
node_store = nodes.NodeStore(Path(CONFIG["storage"]["db_cache_dir"]) / "nodes.sqlite3")
table_copier = nodes.TableCopier(ducklake_engine, node_store)

lake_share = helpers.LakeShare(ducklake_engine)
helper_pool = helpers.HelperPool(ducklake_engine, node_store, lake_share, lambda: CONFIG["server"].get("port", 5000))
helper_runner = helpers.HelperRunner(ducklake_engine)
query_guard = project_keys.QueryGuard(ducklake_engine)

@app.errorhandler(nodes.NodeError)
def node_error(error):
    return jsonify({"status": "error", "error": str(error), "exists": getattr(error, "exists", False)}), error.status

@app.route("/nodes", methods=["GET", "POST"])
def nodes_collection():
    """Lists the linked servers (never their keys) and the current or last copy, or links one."""
    if request.method == "GET":
        return jsonify({"status": "success", "nodes": node_store.list(), "copy": table_copier.status})
    body = request.get_json(silent=True) or {}
    node = nodes.Node(body.get("url"), body.get("api_key"))
    info = node.status()  # only servers that answer, and accept the key, are added
    node_id = node_store.add(body.get("name"), node.url, node.api_key)
    logger.info(f"Node {node_id} linked from {get_client_ip()}")
    return jsonify({"status": "success", "id": node_id, "node": info}), 201

@app.route("/nodes/<int:node_id>", methods=["DELETE"])
def node_item(node_id):
    """Removes the link to a server. Nothing changes on that server."""
    if not node_store.remove(node_id):
        raise nodes.NodeError("Node not found", 404)
    logger.info(f"Node {node_id} removed from {get_client_ip()}")
    return jsonify({"status": "success"})

@app.route("/nodes/<int:node_id>/helper", methods=["POST"])
def node_helper(node_id):
    """Starts or stops sending heavy queries to a node. Starting first runs a small query on it."""
    wanted = (request.get_json(silent=True) or {}).get("enabled") is True
    node_store.connect(node_id)
    if wanted:
        helper_pool.check(node_id)
    node_store.set_helper(node_id, wanted)
    logger.info(f"Node {node_id} {'helps' if wanted else 'no longer helps'} with queries, set from {get_client_ip()}")
    return jsonify({"status": "success", "helper": wanted})

# ------------------------------------------------------------------------------
# Machines, reached over SSH
# ------------------------------------------------------------------------------
lab = machines.Machines(Path(CONFIG["storage"]["db_cache_dir"]))

@app.errorhandler(machines.MachineError)
def machine_error(error):
    return jsonify({"status": "error", "error": str(error)}), error.status

def _needs_enrolled_admin():
    """SSH reaches other machines as root, so here being on the right network is not enough."""
    if not login_required_for_admin():
        raise machines.MachineError("Create an admin first, on the server: python auth.py add you@example.com", 403)

@app.route("/machines", methods=["GET", "POST"])
def machines_collection():
    """
    Lists the machines and shared files. POST {name, address, role, needed} answers with the fingerprint of
    the machine's SSH key; sent again with that `fingerprint`, it adds the machine.
    """
    if request.method == "GET":
        return jsonify({"status": "success", "machines": [{k: v for k, v in m.items() if k != "host_key"} for m in lab.list()],
                        "files": lab.files(), "can_change": login_required_for_admin()})
    _needs_enrolled_admin()
    body = request.get_json(silent=True) or {}
    seen = []

    def confirm(found):
        seen.append(found)
        return found == body.get("fingerprint")

    try:
        m = lab.add(body.get("name"), body.get("address"), body.get("role"), body.get("needed") is True, confirm)
    except machines.MachineError as e:
        if seen and not body.get("fingerprint"):
            return jsonify({"status": "success", "added": False, "fingerprint": seen[0]})
        raise e
    logger.info(f"Machine {m['name']} ({m['user']}@{m['host']}) added from {get_client_ip()}")
    return jsonify({"status": "success", "added": True, "id": m["id"], "key_command": "" if m["this"] else lab.key_command(m["host"])}), 201

@app.route("/machines/<int:machine_id>", methods=["DELETE"])
def machine_item(machine_id):
    """Forgets a machine, and takes this server's SSH key off it if it answers."""
    _needs_enrolled_admin()
    key_removed = lab.remove(machine_id)
    logger.info(f"Machine {machine_id} removed from {get_client_ip()}")
    return jsonify({"status": "success", "key_removed": key_removed})

@app.route("/machines/<int:machine_id>/status", methods=["GET"])
def machine_status(machine_id):
    """How a machine is doing, and which shared files differ there."""
    m = lab.get(machine_id)
    try:
        info = lab.status(m)
    except machines.MachineError as e:
        return jsonify({"status": "error", "error": str(e), "key_command": "" if m["this"] else lab.key_command(m["host"])}), e.status
    try:
        info["changes"] = [{"path": c["path"], "diff": c["diff"], "reload": c["reload"]} for c in lab.compare(m, lab.list())] if info["sudo"] else None
    except machines.MachineError as e:
        info["changes"], info["files_error"] = None, str(e)
    return jsonify({"status": "success", "machine": info})

@app.route("/machines/push", methods=["POST"])
def machines_push():
    """Sends the /etc/hosts entries and shared files to the machines. Which files are shared is only set in a terminal."""
    _needs_enrolled_admin()
    everyone = lab.list()
    results = lab.each(everyone, lambda m: lab.send(m, lab.compare(m, everyone)))
    logger.info(f"Shared files sent to {len(everyone)} machines from {get_client_ip()}")
    return jsonify({"status": "success", "machines": [
        {"name": m["name"], "error": str(r)} if isinstance(r, machines.MachineError) else {"name": m["name"], "changed": r} for m, r in results]})

@app.route("/helper/query", methods=["POST"])
def helper_query():
    """Runs a query on the lake of the server that asks. Nothing of this server's own data can be reached."""
    if not g.api_client:
        return _deny("api_key_required", "Helpers only work for servers that have an API key.", 401)
    body = request.get_json(silent=True) or {}
    return jsonify(helper_runner.run(helper_runner.check_owner(body.get("owner"), get_client_ip()), body))

def _lake_reader_denied():
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer" and lake_share.may_read(token.strip(), request.remote_addr or ""):
        return None
    return _deny("lake_key_required", "Only helper nodes can read lake files.", 403)

@app.route("/lake/catalog/<source>", methods=["GET"])
def lake_catalog_copy(source):
    """The copy of a lake's catalog, for helper nodes."""
    path = None
    denied = _lake_reader_denied()
    if not denied:
        path = lake_share.copy_path(source, request.args.get("version", ""))
    return denied or (send_file(path, mimetype="application/octet-stream") if path else _deny("not_found", "The lake has changed", 404))

@app.route("/lake/files/<source>/<path:name>", methods=["GET"])
def lake_file(source, name):
    """A Parquet file of the lake, whole or in part, for helper nodes."""
    path = None
    denied = _lake_reader_denied()
    if not denied:
        path = lake_share.file_path(source, name)
    return denied or (send_file(path, mimetype="application/octet-stream", conditional=True) if path else _deny("not_found", "File not found", 404))

@app.route("/nodes/<int:node_id>/status", methods=["GET"])
def node_status(node_id):
    """Whether a linked server answers, with its free space and number of tables."""
    return jsonify({"status": "success", "node": node_store.connect(node_id).status()})

@app.route("/nodes/<int:node_id>/tables", methods=["GET"])
def node_tables(node_id):
    """The Silver and Gold tables of a linked server."""
    return jsonify({"status": "success", "tables": node_store.connect(node_id).tables()})

@app.route("/nodes/<int:node_id>/warehouse", methods=["GET"])
def node_warehouse(node_id):
    """The Warehouse stores and categories of a linked server."""
    return jsonify({"status": "success", **node_store.connect(node_id).warehouse()})

@app.route("/nodes/<int:node_id>/warehouse/files", methods=["GET"])
def node_warehouse_files(node_id):
    """Searches the Warehouse files of a linked server: `q`, `store`, `category`, `format`, `limit` and `offset`."""
    return jsonify({"status": "success", **node_store.connect(node_id).warehouse_files(request.args)})

@app.route("/nodes/<int:node_id>/warehouse/preview", methods=["GET"])
def node_warehouse_preview(node_id):
    """The first lines of a Warehouse file on a linked server."""
    return jsonify(node_store.connect(node_id).warehouse_preview(request.args.get("path", ""), request.args.get("store")))

@app.route("/nodes/<int:node_id>/warehouse/links", methods=["POST"])
def node_warehouse_link(node_id):
    """A temporary link to a file on a linked server. The file comes straight from that server, not through this one."""
    body = request.get_json(silent=True) or {}
    link = node_store.connect(node_id).warehouse_link(
        {k: body[k] for k in ("path", "store", "hours", "download") if k in body}, https=is_https_request())
    return jsonify({"status": "success", **link})

@app.route("/nodes/<int:node_id>/copy", methods=["POST"])
def node_copy(node_id):
    """
    Starts copying a table in the background. `direction` is from_node or to_node. An existing table is
    only replaced with `replace`; otherwise the answer is 409 with `exists`.
    """
    body = request.get_json(silent=True) or {}
    table_copier.start(node_id, body.get("direction"), body.get("project"), body.get("table"),
                       body.get("tier") or "silver", body.get("replace") is True)
    return jsonify({"status": "success", "copy": table_copier.status}), 202

# ------------------------------------------------------------------------------
# Admin Sign-In
# ------------------------------------------------------------------------------
def _login_response(token: Optional[str]):
    if not token:
        logger.warning(f"Failed admin sign-in from {get_client_ip()}")
        return _deny("login_failed", "That code was not accepted. It may be wrong, expired or already used, "
                     "or sign-in may be paused after repeated failures.", 401)
    response = jsonify({"status": "success"})
    response.set_cookie(
        SESSION_COOKIE, token, httponly=True, samesite="Strict", secure=is_https_request(),
        max_age=int(CONFIG.get("auth", {}).get("session_max_hours", 12)) * 3600,
    )
    return response

@app.route("/auth/status", methods=["GET"])
def auth_status():
    """Whether admin sign-in is in use, and who is signed in."""
    required = login_required_for_admin()
    return jsonify({
        "status": "success",
        "login_required": required,
        "email": auth_store().session_email(request.cookies.get(SESSION_COOKIE)) if required else None,
        "email_codes_available": auth.smtp_settings() is not None,
    })

@app.route("/auth/login", methods=["POST"])
def auth_login():
    """Signs in with an authenticator or recovery code, or an emailed code plus its challenge."""
    denied = check_login_transport()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    if body.get("challenge"):
        return _login_response(auth_store().login_with_email_code(body["challenge"], body.get("code")))
    return _login_response(auth_store().login_with_code(body.get("email"), body.get("code")))

@app.route("/auth/email-code", methods=["POST"])
def auth_email_code():
    """Emails a sign-in code. The response is the same whether or not the address is an admin."""
    denied = check_login_transport()
    if denied:
        return denied
    if not auth.smtp_settings():
        return _deny("email_not_configured", "Email codes are not configured on this server.", 400)
    email = auth.normalize_email((request.get_json(silent=True) or {}).get("email"))
    challenge, code = auth_store().create_email_code(email)
    if code:
        auth.send_login_code(email, code)
    return jsonify({"status": "success", "challenge": challenge})

@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    auth_store().logout(request.cookies.get(SESSION_COOKIE))
    response = jsonify({"status": "success"})
    response.delete_cookie(SESSION_COOKIE, samesite="Strict")
    return response

# ------------------------------------------------------------------------------
# 1. Web Console & Status
# ------------------------------------------------------------------------------
@app.route("/", methods=["GET"])
def index():
    """Serves the unified DuckLake Analytics & AI Web Console."""
    client_ip = get_client_ip()
    ai_allowed = is_ip_allowed_for_ai(client_ip)
    return render_template(
        "index.html",
        client_ip=client_ip,
        ai_allowed=ai_allowed,
        allowed_cidrs=CONFIG["security"]["ai_allowed_cidrs"],
        pg_dbname=pg_database_name(CONFIG),
        pg_user=pg_user_name(CONFIG),
        models_dir=CONFIG["storage"]["models_dir"],
    )

@app.route("/status", methods=["GET"])
def get_status():
    """System health check, storage statistics, and network authorization status."""
    client_ip = get_client_ip()
    ai_allowed = is_ip_allowed_for_ai(client_ip)

    # Disk usage
    lake_stat = shutil.disk_usage(str(ducklake_engine.silver_dir or ducklake_engine.warehouse_dir))

    # PostgreSQL health & counts
    pg_ok = False
    project_count = 0
    table_count = 0
    raw_count = 0
    model_count = 0
    try:
        with get_pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM warehouse.projects;")
                project_count = cur.fetchone()[0]
                cur.execute("SELECT count(*) FROM warehouse.raw_files;")
                raw_count = cur.fetchone()[0]
                cur.execute("SELECT count(*) FROM ai.models;")
                model_count = cur.fetchone()[0]
                pg_ok = True
    except Exception as e:
        logger.debug(f"Status check PG error: {e}")

    try:
        table_count = ducklake_engine.count_ducklake_tables()
    except Exception:
        pass

    return jsonify({
        "status": "online",
        "service": "DuckLakeHouse",
        "architecture": platform.machine(),
        "duckdb_version": duckdb.__version__,
        "ai_available": ai_engine.is_available,
        "postgres_connected": pg_ok,
        "postgres_network_mode": CONFIG["postgres"].get("network_mode", "trusted_network"),
        "postgres_sslmode": CONFIG["postgres"].get("sslmode", "prefer"),
        "client": {
            "ip": client_ip,
            "ai_inference_allowed": ai_allowed,
            "allow_remote_ai": bool(CONFIG["security"].get("allow_remote_ai", False)),
            "required_ai_network": CONFIG["security"]["ai_allowed_cidrs"],
            "api_key": {"read_only": g.api_client["read_only"],
                        "projects": None if g.projects is None else sorted(g.projects)} if g.api_client else None,
        },
        "storage": {
            "max_upload_size_mb": CONFIG["storage"].get("max_upload_size_mb", 250),
            "ducklake_dir": lake_dir(ducklake_engine.silver_dir),
            "ducklake_silver_dir": lake_dir(ducklake_engine.silver_dir),
            "ducklake_gold_dir": lake_dir(ducklake_engine.gold_dir),
            "lake": bool(ducklake_engine.ducklake_sources),
            "warehouse_dir": str(ducklake_engine.warehouse_dir),
            "projects_count": project_count,
            "parquet_tables_count": table_count,
            "raw_warehouse_files_count": raw_count,
            "registered_models_count": model_count,
            "disk_free_gb": round(lake_stat.free / (1024 ** 3), 2),
            "disk_total_gb": round(lake_stat.total / (1024 ** 3), 2),
        },
        "warehouse_server": {"online": file_server_online(), "port": CONFIG["server"].get("warehouse_port")},
        "services": {
            "adminer": get_service_status("adminer"),
            "ai": get_service_status("ai"),
            "remote_ai": get_service_status("remote_ai")
        }
    })

@app.route("/services/adminer", methods=["GET", "POST"])
def adminer_service_control():
    """Controls Adminer service (toggle running state to save memory)."""
    if request.method == "GET":
        return jsonify(get_service_status("adminer"))
    elif request.method == "POST":
        body = request.get_json(silent=True) or {}
        action = body.get("action", "toggle").lower()
        res, code = set_service_state("adminer", action)
        return jsonify(res), code

@app.route("/services/ai", methods=["GET", "POST"])
def ai_service_control():
    """Controls AI inference service (toggle/start/stop to unload ONNX models and save memory)."""
    if request.method == "GET":
        return jsonify(get_service_status("ai"))
    elif request.method == "POST":
        body = request.get_json(silent=True) or {}
        action = body.get("action", "toggle").lower()
        res, code = set_service_state("ai", action)
        return jsonify(res), code

@app.route("/services/remote-ai", methods=["GET", "POST"])
def remote_ai_control():
    """Controls whether AI inference endpoints allow remote client IPs outside ai_allowed_cidrs."""
    if request.method == "GET":
        return jsonify(get_service_status("remote_ai"))
    elif request.method == "POST":
        body = request.get_json(silent=True) or {}
        action = body.get("action", "toggle").lower()
        res, code = set_service_state("remote_ai", action)
        return jsonify(res), code

# ------------------------------------------------------------------------------
# Configuration Settings API
# ------------------------------------------------------------------------------
@app.route("/config", methods=["GET", "PATCH"])
def server_config_endpoint():
    """Retrieves or dynamically updates server configuration parameters."""
    global CONFIG
    if request.method == "GET":
        sanitized = json.loads(json.dumps(CONFIG))
        if "postgres" in sanitized and "password" in sanitized["postgres"]:
            sanitized["postgres"]["password"] = "******" if sanitized["postgres"]["password"] else ""
        return jsonify({"status": "success", "config": sanitized})

    elif request.method == "PATCH":
        body = request.get_json(silent=True) or {}
        if not body or not isinstance(body, dict):
            return jsonify({"status": "error", "error": "JSON body must be an object of sections to update"}), 400

        if "postgres" in body and isinstance(body["postgres"], dict) and "password" in body["postgres"]:
            del body["postgres"]["password"]

        if isinstance(body.get("auth"), dict) and body["auth"].get("require_api_key") and not login_required_for_admin():
            return jsonify({"status": "error", "error": "Enroll an admin first (python auth.py add you@example.com). "
                            "Otherwise requiring API keys would lock you out of this console."}), 409

        try:
            candidate_cfg = json.loads(json.dumps(CONFIG))
            for section, values in body.items():
                if isinstance(values, dict) and section in candidate_cfg and isinstance(candidate_cfg[section], dict):
                    candidate_cfg[section].update(values)
                else:
                    candidate_cfg[section] = values
            wh_srcs, dl_srcs = normalize_storage_config(candidate_cfg)
            if bool(dl_srcs) != bool(ducklake_engine.ducklake_sources):
                return jsonify({"status": "error", "error": "Change ducklake.enabled in server.yaml, and restart the server."}), 409
            validate_storage_sources(wh_srcs, dl_srcs)

            CONFIG = save_server_config(body)
            close_pg_pool()
            # Reapply engine pragmas
            ducklake_engine.config = CONFIG
            ducklake_engine._apply_pragmas()
            cert_manager.config = CONFIG
            ai_engine.config = CONFIG

            sanitized = json.loads(json.dumps(CONFIG))
            if "postgres" in sanitized and "password" in sanitized["postgres"]:
                sanitized["postgres"]["password"] = "******" if sanitized["postgres"]["password"] else ""

            return jsonify({
                "status": "success",
                "message": "Configuration updated and applied successfully.",
                "config": sanitized
            })
        except Exception as e:
            logger.error(f"Failed to update configuration: {e}")
            return jsonify({"status": "error", "error": str(e)}), 500

# ------------------------------------------------------------------------------
# Certificates, Domains & Secure SSL Key Distribution API
# ------------------------------------------------------------------------------
@app.route("/certs/status", methods=["GET"])
def certs_status_endpoint():
    """Returns TLS certificate info, configured lab services, active tokens, and audit logs."""
    return jsonify(cert_manager.get_status())

@app.route("/certs/config", methods=["POST"])
def certs_config_endpoint():
    """Saves certificates configuration (domains, services, allowed CIDRs) and updates Caddy."""
    global CONFIG
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"status": "error", "error": "JSON object required"}), 400

    curr_certs = dict(CONFIG.get("certificates") or default_cert_config())
    curr_certs.update(body)
    ok, err = cert_manager._validate_cert_config(curr_certs)
    if not ok:
        return jsonify({"status": "error", "error": err}), 400

    CONFIG = save_server_config({"certificates": curr_certs})
    cert_manager.config = CONFIG

    apply_res, apply_code = cert_manager.apply_caddy_config()
    if apply_code != 200:
        return jsonify({
            "status": "warning",
            "message": "Configuration saved to server.yaml, but Caddy reload reported an issue.",
            "caddy_error": apply_res.get("error"),
            "cert_status": cert_manager.get_status(),
        }), 200

    return jsonify({
        "status": "success",
        "message": "Certificate domains/services saved and applied to Caddy.",
        "cert_status": cert_manager.get_status(),
    })

@app.route("/certs/check-dns", methods=["POST", "GET"])
def certs_check_dns_endpoint():
    """Checks public _acme-challenge CNAME delegation readiness."""
    return jsonify(cert_manager.check_dns_delegation())

@app.route("/certs/generate", methods=["POST"])
def certs_generate_endpoint():
    """Issues or renews TLS certificate via acme.sh for configured lab domains & services."""
    body = request.get_json(silent=True) or {}
    force = bool(body.get("force", False))
    res, code = cert_manager.generate_certificate(force=force, client_ip=get_client_ip())
    return jsonify(res), code

@app.route("/certs/caddy/apply", methods=["POST"])
def certs_apply_caddy_endpoint():
    """Regenerates Caddyfile from server.yaml certificates.services and reloads Caddy."""
    res, code = cert_manager.apply_caddy_config()
    return jsonify(res), code

@app.route("/certs/public", methods=["GET"])
def certs_public_download():
    """Downloads public fullchain.pem (contains no private key)."""
    ssl_dir = Path((CONFIG.get("certificates") or {}).get("ssl_dir", "/etc/ssl/lab"))
    fullchain = ssl_dir / "fullchain.pem"
    if not fullchain.is_file():
        return jsonify({"status": "error", "error": "Public certificate not generated yet."}), 404
    return send_file(str(fullchain), as_attachment=True, download_name="fullchain.pem", mimetype="application/x-pem-file")

@app.route("/certs/tokens", methods=["POST"])
def certs_create_token_endpoint():
    """Creates a short-lived, optional AES-256 encrypted one-time SSL key distribution token."""
    body = request.get_json(silent=True) or {}
    label = body.get("label", "homelab-node")
    ttl = int(body.get("ttl_seconds", 600))
    max_uses = int(body.get("max_uses", 1))
    passphrase = body.get("passphrase", "")
    res, code = cert_manager.create_distribution_token(
        label=label,
        ttl_seconds=ttl,
        max_uses=max_uses,
        passphrase=passphrase,
        client_ip=get_client_ip(),
    )
    return jsonify(res), code

@app.route("/certs/tokens/<token_hash>", methods=["DELETE"])
def certs_revoke_token_endpoint(token_hash):
    """Revokes an active SSL key distribution token."""
    res, code = cert_manager.revoke_token(token_hash, client_ip=get_client_ip())
    return jsonify(res), code

@app.route("/certs/bundle/<token>", methods=["GET"])
def certs_download_bundle_endpoint(token):
    """CIDR-gated one-time endpoint to download SSL cert+key bundle."""
    payload, meta, code = cert_manager.consume_bundle_token(token, client_ip=get_client_ip())
    if code != 200 or payload is None:
        return jsonify(meta), code

    is_enc = meta.get("encrypted", False)
    fname = "ssl-bundle.tar.gz.enc" if is_enc else "ssl-bundle.tar.gz"
    mime = "application/octet-stream" if is_enc else "application/gzip"
    return send_file(io.BytesIO(payload), as_attachment=True, download_name=fname, mimetype=mime)

@app.route("/certs/pull", methods=["GET"])
def certs_bearer_pull_endpoint():
    """CIDR-gated + Bearer-authenticated automated pull endpoint for cluster nodes."""
    auth_header = request.headers.get("Authorization", "")
    fmt = request.args.get("format", "targz").lower()
    if g.api_client and not g.api_client["can_pull_certs"]:
        return _deny("certs_not_allowed", "This API key may not download certificates.", 403)
    res, code = cert_manager.pull_with_bearer(
        auth_header, client_ip=get_client_ip(), fmt=fmt, app_name=g.api_client["app_name"] if g.api_client else None)
    if code != 200:
        return jsonify(res), code
    if fmt == "json":
        return jsonify(res), 200
    return send_file(io.BytesIO(res), as_attachment=True, download_name="ssl-bundle.tar.gz", mimetype="application/gzip")


# ------------------------------------------------------------------------------
# Local Internal CA (PostgreSQL mTLS, App Auth, Browser .p12, curl | bash)
# ------------------------------------------------------------------------------
@app.route("/local-ca/status", methods=["GET"])
def local_ca_status_endpoint():
    """Returns Local Root CA status, issued internal certs, and CIDR permission state."""
    return jsonify(cert_manager.get_local_ca_status(client_ip=get_client_ip()))


@app.route("/local-ca/init", methods=["POST"])
def local_ca_init_endpoint():
    """Initializes or rotates the internal Local Root CA."""
    body = request.get_json(silent=True) or {}
    res, code = cert_manager.init_local_ca(
        common_name=body.get("common_name"),
        valid_days=int(body.get("valid_days", 3650) or 3650),
        key_type=str(body.get("key_type", "ecdsa-p256")),
        force=bool(body.get("force", False)),
        client_ip=get_client_ip(),
    )
    return jsonify(res), code


@app.route("/local-ca/ca.crt", methods=["GET"])
def local_ca_cert_download():
    """Downloads the public Local Root CA certificate (no private key)."""
    ca_crt = cert_manager._local_ca_files()["crt"]
    if not ca_crt.is_file():
        return jsonify({"status": "error", "error": "Local CA is not initialized yet."}), 404
    return send_file(str(ca_crt), as_attachment=True, download_name="local-ca.crt", mimetype="application/x-pem-file")


@app.route("/local-ca/certs", methods=["GET", "POST"])
def local_ca_certs_collection():
    """List or issue Local CA signed certificates for Postgres, App Auth, or Browser .p12."""
    if request.method == "GET":
        return jsonify({"status": "success", "certs": cert_manager.list_local_ca_certs()})
    body = request.get_json(silent=True) or {}
    res, code = cert_manager.issue_local_ca_cert(body, client_ip=get_client_ip())
    return jsonify(res), code


@app.route("/local-ca/certs/<int:cert_id>/download", methods=["GET"])
def local_ca_cert_download_bundle(cert_id):
    """CIDR-gated download of a Local CA certificate bundle (.tar.gz or .p12)."""
    fmt = request.args.get("format", "targz").strip().lower()
    payload, meta, code = cert_manager.get_local_ca_bundle(cert_id, fmt=fmt, client_ip=get_client_ip())
    if code != 200 or payload is None:
        return jsonify(meta), code
    return send_file(io.BytesIO(payload), as_attachment=True, download_name=meta["filename"], mimetype=meta["mime"])


@app.route("/local-ca/certs/<int:cert_id>/revoke", methods=["POST"])
def local_ca_cert_revoke(cert_id):
    """Revokes a Local CA certificate and updates crl.pem."""
    res, code = cert_manager.revoke_local_ca_cert(cert_id, client_ip=get_client_ip())
    return jsonify(res), code


@app.route("/local-ca/certs/<int:cert_id>", methods=["DELETE"])
def local_ca_cert_delete(cert_id):
    """Revokes and deletes a Local CA certificate."""
    res, code = cert_manager.delete_local_ca_cert(cert_id, client_ip=get_client_ip())
    return jsonify(res), code


@app.route("/local-ca/certs/<int:cert_id>/install-token", methods=["POST"])
def local_ca_cert_install_token(cert_id):
    """Creates a short-lived install token for `curl <url>/local-ca/install.sh?token=... | bash`."""
    body = request.get_json(silent=True) or {}
    res, code = cert_manager.create_local_ca_install_token(
        cert_id,
        install_dir=str(body.get("install_dir", "") or ""),
        ttl_seconds=int(body.get("ttl_seconds", 600) or 600),
        max_uses=int(body.get("max_uses", 3) or 3),
        client_ip=get_client_ip(),
    )
    return jsonify(res), code


@app.route("/local-ca/install.sh", methods=["GET"])
def local_ca_install_script():
    """Serves a self-contained bash script for `curl <url> | bash` client installation."""
    scheme = (request.headers.get("X-Forwarded-Proto") or request.scheme or "http").split(",")[0].strip()
    host = (request.headers.get("X-Forwarded-Host") or request.host).split(",")[0].strip()
    base_url = f"{scheme}://{host}"
    token = request.args.get("token", "")
    script, code = cert_manager.render_client_install_script(base_url, token=token, client_ip=get_client_ip())
    return Response(script, status=code, mimetype="text/x-shellscript")

# ------------------------------------------------------------------------------
# Projects Partition Management API
# ------------------------------------------------------------------------------
@app.route("/projects", methods=["GET", "POST"])
def projects_collection():
    """List all projects with stats, or register a new project partition."""
    if request.method == "GET":
        projects = [p for p in ducklake_engine.list_projects() if project_keys.allowed(g.projects, p["project_id"])]
        return jsonify({"status": "success", "projects": projects})
    
    elif request.method == "POST":
        body = request.get_json(silent=True) or {}
        project_id = body.get("project_id", "").strip()
        display_name = (body.get("display_name") or "").strip() or None  # one that isn't given stays as it is
        description = body["description"].strip() if isinstance(body.get("description"), str) else None
        
        if not project_id:
            return jsonify({"status": "error", "error": "'project_id' is required"}), 400
        if not project_keys.allowed(g.projects, project_id):
            return _deny("project_key", "This API key has no access to that project.", 403)

        res = ducklake_engine.create_project(project_id, display_name, description)
        status_code = 200 if res.get("status") == "success" else 400
        return jsonify(res), status_code

@app.route("/projects/setup", methods=["POST"])
def project_setup_endpoint():
    """
    Makes a project with what its app needs, and returns the lines for the app's .env file once. For admins
    only, unlike POST /projects, which every upload uses: this creates accounts and keys.
    """
    body = request.get_json(silent=True)
    try:
        if not isinstance(body, dict):
            raise project_setup.SetupError("Send a JSON object")
        return _setup_project(body)
    except project_setup.SetupError as e:
        return jsonify({"status": "error", "error": str(e)}), e.status


def _setup_project(body: Dict[str, Any]):
    def option(name: str, default: bool) -> bool:
        value = body.get(name, default)
        if not isinstance(value, bool):
            raise project_setup.SetupError(f"'{name}' must be true or false")
        return value

    def text(name: str) -> Optional[str]:
        value = body.get(name)
        if value is not None and not isinstance(value, str):
            raise project_setup.SetupError(f"'{name}' must be text")
        return value.strip() if value is not None else None

    if not text("project_id"):
        raise project_setup.SetupError("'project_id' is required")
    name = sanitize_ident(text("project_id"), "p")
    project_setup.check_name(name)
    display_name, description = text("display_name"), text("description")
    has_lake = bool(ducklake_engine.ducklake_sources)
    lake, warehouse, api_key = option("ducklake", has_lake), option("warehouse", True), option("api_key", False)
    postgres = body.get("postgres", False)
    if isinstance(postgres, dict) and set(postgres) <= {"pgvector"} and isinstance(postgres.get("pgvector", True), bool):
        pgvector, postgres = postgres.get("pgvector", True), True
    elif isinstance(postgres, bool):
        pgvector = True
    else:
        raise project_setup.SetupError("'postgres' must be true, false or {\"pgvector\": true or false}")

    # Everything that can be refused is refused here, before anything is made
    if lake and not has_lake:
        raise project_setup.SetupError(NO_LAKE, 409)
    if api_key and not (lake or warehouse):
        raise project_setup.SetupError("An API key needs 'ducklake' or 'warehouse'")
    if api_key and any(k["app_name"].lower() == name for k in auth_store().list_api_keys()):
        raise project_setup.SetupError(f"'{name}' already has an API key. Revoke it first to make a new one.", 409)
    if postgres:
        project_setup.check_database(CONFIG, name, pgvector)

    database = key = None
    try:
        if postgres:
            password = project_setup.create_database(CONFIG, name, pgvector)
            database = {"host": project_setup.postgres_host(CONFIG), "port": int(CONFIG["postgres"].get("port") or 5432),
                        "database": name, "user": name, "password": password}
        if api_key:
            try:
                key = auth_store().create_api_key(name, warehouse_only=not lake, projects=[name])
            except ValueError as e:
                raise project_setup.SetupError(str(e), 409)
        project = ducklake_engine.create_project(name, display_name or None, description, lake=lake, warehouse=warehouse)
        if project.get("status") != "success":
            raise project_setup.SetupError(project.get("error") or "Could not make the project", 500)
    except Exception:
        if key:
            for made in auth_store().list_api_keys():
                if made["app_name"] == name:
                    auth_store().revoke_api_key(made["id"])
        if database:
            try:
                project_setup.drop_new_database(CONFIG, name)
            except Exception as e:
                logger.error(f"Could not remove the new database '{name}' after a failed setup: {e}")
        raise

    notes = project_setup.access_notes(CONFIG, database["host"]) if database else []
    base_url = str(CONFIG["server"].get("console_url") or "").strip() or request.host_url
    made = {"ducklake": lake, "warehouse": warehouse, "postgres": bool(database), "pgvector": bool(database) and pgvector,
            "api_key": bool(key)}
    logger.info(f"Project '{name}' set up from {get_client_ip()}: {', '.join(k for k, v in made.items() if v) or 'name only'}")
    response = jsonify({
        "status": "success", "project_id": name, "display_name": project["display_name"], "description": project["description"],
        "options": made, "env": project_setup.env_block(name, base_url, key, database, lake=lake or warehouse), "notes": notes,
    })
    response.headers["Cache-Control"] = "no-store"
    return response, 201


@app.route("/projects/<project_id>", methods=["GET", "DELETE"])
def project_item(project_id):
    """Retrieve details or delete a project partition."""
    if request.method == "GET":
        limit = request.args.get("files_limit", type=int)
        data = ducklake_engine.get_project(project_id, files_limit=None if limit is None else max(0, limit))
        if not data:
            return jsonify({"status": "error", "error": f"Project '{project_id}' not found"}), 404
        return jsonify({"status": "success", "project": data})
        
    elif request.method == "DELETE":
        purge = request.args.get("purge", "false").lower() in {"true", "1", "yes"}
        res, code = ducklake_engine.delete_project(project_id, purge_files=purge)
        return jsonify(res), code

@app.route("/projects/<project_id>/upload", methods=["POST"])
def project_upload(project_id):
    """Upload data directly into a project partition (DuckLake table or Warehouse raw file)."""
    if "file" not in request.files:
        return jsonify({"status": "error", "error": "No 'file' field in multipart payload"}), 400
    file_storage = request.files["file"]
    if not file_storage or not file_storage.filename:
        return jsonify({"status": "error", "error": "Uploaded file has no filename"}), 400
        
    target = request.form.get("target", "lake").lower()
    tier = request.form.get("tier", "silver").lower()
    warehouse_mount = request.form.get("warehouse_mount", "default").strip() or "default"
    table_name = request.form.get("table_name", "").strip() or None
    mode = request.form.get("mode", "replace").lower()

    ducklake_engine.create_project(project_id)

    if target == "warehouse":
        res = ducklake_engine.save_warehouse_file(
            file_storage,
            file_storage.filename,
            overwrite=True,
            project_id=project_id,
            warehouse_mount=warehouse_mount,
            store=requested_store(),
        )
    else:
        res = ducklake_engine.ingest_file_to_ducklake(
            file_storage, file_storage.filename, table_name=table_name, mode=mode, project_id=project_id, tier=tier
        )

    code = 200 if res.get("status") == "success" else 400
    return jsonify(res), code

class _RequestBody:
    """The raw request body, offered like an uploaded file so that it goes straight to disk."""

    def __init__(self, start: bytes):
        self.start = start

    def save(self, dst):
        with open(dst, "wb") as f:
            f.write(self.start)
            shutil.copyfileobj(request.stream, f, 1024 * 1024)


def _write_table(table_name, project_id, tier):
    """Replaces (PUT) or appends to (PATCH) a table with the request's file, raw data or JSON records."""
    mode = "replace" if request.method == "PUT" else "append"
    content_type = request.headers.get("Content-Type", "").lower()

    # 1. Multipart form upload
    if "multipart/form-data" in content_type and "file" in request.files:
        file_storage = request.files["file"]
        if not file_storage.filename:
            return jsonify({"status": "error", "error": "Uploaded file has no filename"}), 400
        result = ducklake_engine.ingest_file_to_ducklake(file_storage, file_storage.filename, table_name, mode, project_id=project_id, tier=tier)

    # 2. JSON body (array of records or {"records": [...]})
    elif "application/json" in content_type:
        body = request.get_json(silent=True)
        if body is None:
            return jsonify({"status": "error", "error": "Invalid or missing JSON payload"}), 400
        records = body
        if isinstance(body, dict):
            records = body.get("records") or body.get("data")
            project_id = project_id or body.get("project_id")
            tier = (body.get("tier") or tier).strip().lower()
        if not records or not isinstance(records, list):
            return jsonify({"status": "error", "error": "JSON payload must be an array of objects or contain a 'records' list"}), 400
        result = ducklake_engine.insert_records(table_name, records, mode, project_id=project_id, tier=tier)

    # 3. Raw data (CSV, TSV, Parquet, JSON lines)
    else:
        start = request.stream.read(4)
        if not start:
            return jsonify({"status": "error", "error": "Empty request body for table creation/update"}), 400
        ext = ".csv"
        if "parquet" in content_type or start == b"PAR1":
            ext = ".parquet"
        elif "tsv" in content_type or "tab-separated" in content_type:
            ext = ".tsv"
        elif "json" in content_type:
            ext = ".json"
        result = ducklake_engine.ingest_file_to_ducklake(_RequestBody(start), f"{table_name}{ext}", table_name, mode, project_id=project_id, tier=tier)

    if result.get("status") != "success":
        return jsonify(result), 400
    return jsonify(result), 201 if request.method == "PUT" else 200


@app.route("/projects/<project_id>/tables/<table_name>", methods=["PUT", "PATCH"])
def project_table_endpoint(project_id, table_name):
    """Replaces (PUT) or appends to (PATCH) a project table, from a data file or JSON records."""
    tier = (request.args.get("tier") or "silver").lower()
    ducklake_engine.create_project(project_id)
    response, code = _write_table(table_name, project_id, tier)
    return response, 200 if code == 201 else code

@app.route("/projects/<project_id>/files/<path:filename>", methods=["GET", "HEAD", "PUT", "DELETE"])
def project_file_endpoint(project_id, filename):
    """
    RESTful raw Bronze file in a project partition. Subfolders in the name are kept, and the
    content (a raw body, or a multipart field named "file") is stored byte for byte. ?store= picks
    a Warehouse store; otherwise an existing file is used, or the project's store for a new one.
    """
    mount = (request.args.get("mount") or "default").strip() or "default"
    store = request.args.get("store") or None
    if request.method in {"GET", "HEAD"}:
        path = own_file(ducklake_engine.find_project_file(project_id, filename, mount, store))
        if not path:
            return jsonify({"status": "error", "error": f"Project '{project_id}': {ducklake_engine.not_found(filename, store)}"}), 404
        if request.args.get("preview", "false").lower() in {"true", "1", "yes"}:
            res = ducklake_engine.preview_file(path, int(request.args.get("max_lines", 100)))
            return jsonify(res), 200 if res.get("status") == "success" else 404
        return send_warehouse_file(path)

    if request.method == "DELETE":
        check_own_file(ducklake_engine.find_project_file(project_id, filename, mount, store))
        res, code = ducklake_engine.delete_project_file(project_id, filename, mount, store)
        return jsonify(res), code

    ducklake_engine.create_project(project_id)
    stream = request.stream
    if request.mimetype == "multipart/form-data":  # checked first: reading request.files uses up any other form body
        if "file" not in request.files:
            return jsonify({"status": "error", "error": "No 'file' field in multipart payload"}), 400
        stream = request.files["file"].stream
    res = ducklake_engine.save_project_file(project_id, filename, stream, mount, store)
    return jsonify(res), 200 if res.get("status") == "success" else 400

@app.route("/projects/<project_id>/files", methods=["POST"])
def project_files_archive(project_id):
    """
    Uploads many raw files at once as an uncompressed tar, keeping its folders. Far faster than one
    request per file. Returns the size and SHA-256 of each stored file, so clients can verify them.
    """
    mount = (request.args.get("mount") or "default").strip() or "default"
    ducklake_engine.create_project(project_id)
    res = ducklake_engine.save_project_archive(project_id, request.stream, mount, request.args.get("store") or None)
    return jsonify(res), 400 if res["status"] == "error" else 200

# ------------------------------------------------------------------------------
# AI Models Listing & Sync API
# ------------------------------------------------------------------------------
@app.route("/ai/models", methods=["GET"])
def detailed_models_endpoint():
    """Returns rich AI models catalog (accessible to Web Console and dashboard clients)."""
    models = ai_engine.list_models()
    return jsonify({"status": "success", "models": models})

@app.route("/ai/models/sync", methods=["POST"])
def sync_models_endpoint():
    """Forces rescanning of storage.models_dir and updates PostgreSQL catalog."""
    models = ai_engine.sync_models()
    return jsonify({"status": "success", "count": len(models), "models": models})

# ------------------------------------------------------------------------------
# 2. Local AI Endpoints (Gated to 10.0.2.0/24 - OpenAI Compatible)
# ------------------------------------------------------------------------------
@app.route("/v1/models", methods=["GET"])
@require_ai_network
def list_models():
    """Retrieves registered ONNX models from PostgreSQL catalog (OpenAI-compatible)."""
    if not CONFIG["ai"].get("enabled", True):
        return jsonify({"object": "list", "data": [], "warning": "AI inference service is currently disabled to free memory"}), 200

    models = ai_engine.list_models()
    data = [
        {
            "id": m["id"],
            "object": "model",
            "owned_by": m["owned_by"],
            "permission": []
        }
        for m in models
    ]
    return jsonify({"object": "list", "data": data})

def _ai_off():
    """Why no model can run right now, as an OpenAI error, or None."""
    if not CONFIG["ai"].get("enabled", True):
        return {"message": "AI inference service is currently disabled to free memory. Enable it via /services/ai or the web console.", "type": "service_unavailable"}
    if not ai_engine.is_available:
        reasons = "; ".join(f"{b['label']}: {b['reason']}" for b in ai_engine.backend_status())
        return {"message": f"No AI backend is available. {reasons}".strip(), "type": "system_error"}
    return None

def _ai_error(e):
    """An exception of the AI engine as an OpenAI error, and its HTTP status."""
    if isinstance(e, BadRequest):
        return {"message": str(e), "type": "invalid_request_error", "code": e.code}, 400
    if isinstance(e, ValueError):
        return {"message": str(e), "type": "invalid_request_error", "code": "model_not_found"}, 404
    if isinstance(e, QueueFull):
        return {"message": str(e), "type": "rate_limit_error", "code": "rate_limit_exceeded"}, 429
    return {"message": str(e), "type": "system_error"}, 503

def _client_left():
    """A function that tells whether the client of this request has closed the connection. Only gunicorn's can be checked."""
    connection = request.environ.get("gunicorn.socket")

    def left():
        if connection is None:
            return False
        try:
            return bool(select.select([connection], [], [], 0)[0]) and not connection.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True
    return left

@app.route("/v1/chat/completions", methods=["POST"])
@require_ai_network
def chat_completions():
    """OpenAI-compatible chat completions endpoint (supports SSE streaming)."""
    return _complete(chat=True)

@app.route("/v1/completions", methods=["POST"])
@require_ai_network
def text_completions():
    """OpenAI-compatible completions: continues the text in `prompt`, without a chat format."""
    return _complete(chat=False)

def _complete(chat):
    off = _ai_off()
    if off:
        return jsonify({"error": off}), 503

    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    try:
        if not isinstance(body.get("model"), str) or not body["model"]:
            raise BadRequest("Model ID is required")
        if not chat and (not isinstance(body.get("prompt"), str) or not body["prompt"]):
            raise BadRequest("'prompt' must be a text")
        result = ai_engine.chat_completion(body, get_client_ip(), None if chat else body["prompt"], _client_left())
    except (RuntimeError, ValueError) as e:
        error, status = _ai_error(e)
        return jsonify({"error": error}), status

    if body.get("stream"):
        return Response(stream_with_context(result), content_type="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return jsonify(result)

def _embed(body):
    """Answers the embedding routes: (vectors, tokens read, None), or (None, 0, (OpenAI error, status))."""
    def refuse(message, error_type="invalid_request_error", code=400):
        return None, 0, ({"message": message, "type": error_type}, code)

    off = _ai_off()
    if off:
        return None, 0, (off, 503)
    if not isinstance(body, dict) or not isinstance(body.get("model"), str) or not body["model"]:
        return refuse("Model ID is required")
    texts, dimensions = body.get("input"), body.get("dimensions")
    texts = [texts] if isinstance(texts, str) else texts
    if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
        return refuse("'input' must be a text or a list of texts")
    if dimensions is not None and (type(dimensions) is not int or dimensions < 1):
        return refuse("'dimensions' must be a whole number above 0")
    try:
        return *ai_engine.embeddings(body["model"], texts, dimensions), None
    except (RuntimeError, ValueError) as e:
        return None, 0, _ai_error(e)

@app.route("/v1/embeddings", methods=["POST"])
@require_ai_network
def openai_embeddings():
    """OpenAI-compatible embeddings: a vector for each text in `input`."""
    body = request.get_json(silent=True)
    vectors, tokens, error = _embed(body)
    if error:
        return jsonify({"error": error[0]}), error[1]
    if body.get("encoding_format") == "base64":  # what OpenAI's own Python library asks for
        vectors = [base64.b64encode(struct.pack(f"<{len(v)}f", *v)).decode("ascii") for v in vectors]
    return jsonify({
        "object": "list",
        "model": body["model"],
        "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)],
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    })

@app.route("/api/embed", methods=["POST"])
@require_ai_network
def ollama_embed():
    """The same as /v1/embeddings, for apps that expect Ollama."""
    started = time.perf_counter_ns()
    body = request.get_json(force=True, silent=True)  # Ollama's own examples send no content type
    vectors, tokens, error = _embed(body)
    if error:
        return jsonify({"error": error[0]["message"]}), error[1]
    return jsonify({"model": body["model"], "embeddings": vectors, "prompt_eval_count": tokens,
                    "total_duration": time.perf_counter_ns() - started})

ollama_api.add_routes(app, ai_engine, require_ai_network, _ai_off, _ai_error, get_client_ip, _client_left, lambda: CONFIG)
model_downloads.add_routes(app, lambda: CONFIG, ai_engine.sync_models)

# ------------------------------------------------------------------------------
# 3. DuckLake Analytics Endpoints (Cluster-Wide Access)
# ------------------------------------------------------------------------------
@app.route("/ducklake/catalog", methods=["GET"])
@app.route("/ducklake/tables", methods=["GET"])
def ducklake_catalog():
    """Lists registered native DuckLake Silver/Gold tables, Bronze files, and categories. ?files=false leaves out the last two."""
    tier = (request.args.get("tier") or "").strip().lower() or None
    project_id = (request.args.get("project_id") or "").strip() or None
    if project_id and not project_keys.allowed(g.projects, project_id):
        return _deny("project_key", "This API key has no access to that project.", 403)
    tables = [t for t in ducklake_engine.list_ducklake_tables(tier=tier, project_id=project_id)
              if project_keys.allowed(g.projects, t["project_id"])]
    if (request.args.get("files") or "").strip().lower() in {"false", "0", "no"}:
        return jsonify({"status": "success", "tables": tables})
    raw_files = []
    categories = ducklake_engine.get_warehouse_categories() if g.projects is None else []
    try:
        with get_pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT file_name, file_path, file_format, file_size_bytes, status, schema_info,
                           last_scanned, relative_path, category, project_id, warehouse_mount, source_id
                    FROM (
                        SELECT *, row_number() OVER (PARTITION BY source_id ORDER BY category, relative_path, file_name) AS n
                        FROM warehouse.raw_files WHERE %(projects)s::text[] IS NULL OR project_id = ANY(%(projects)s)
                    ) files
                    WHERE n <= 5000 ORDER BY category ASC, relative_path ASC, file_name ASC;
                """, {"projects": None if g.projects is None else sorted(g.projects)})  # up to 5000 per store, so that a small store isn't crowded out by a large one
                for r in cur.fetchall():
                    raw_files.append({
                        "file_name": r[0],
                        "file_path": r[1],
                        "format": r[2],
                        "file_size_bytes": r[3],
                        "status": r[4],
                        "schema": r[5] if isinstance(r[5], list) else (json.loads(r[5]) if r[5] else []),
                        "last_scanned": r[6].isoformat() if r[6] else None,
                        "relative_path": r[7] or r[0],
                        "category": r[8] or "default/general",
                        "project_id": r[9] or "default",
                        "warehouse_mount": r[10] or "default",
                        "store": r[11] or "default",
                    })
    except Exception as e:
        return jsonify({"status": "error", "message": f"Database catalog error: {e}"}), 500

    return jsonify({
        "status": "success",
        "ducklake_directory": lake_dir(ducklake_engine.silver_dir),
        "ducklake_silver_directory": lake_dir(ducklake_engine.silver_dir),
        "ducklake_gold_directory": lake_dir(ducklake_engine.gold_dir),
        "warehouse_directory": str(ducklake_engine.warehouse_dir),
        "sources": shown_sources(),
        "tables": tables,
        "raw_files": raw_files,
        "categories": categories
    })

@app.route("/ducklake/sources", methods=["GET"])
@app.route("/warehouse/sources", methods=["GET"])
def medallion_sources():
    """Lists configured Bronze warehouse sources (with mounts/symlinks) and Silver/Gold DuckLake sources."""
    return jsonify({"status": "success", **shown_sources()})

@app.route("/ducklake/query", methods=["POST"])
def ducklake_query():
    """
    Executes SQL on DuckDB across DuckLake catalogs and Bronze datasets.

    Optional: `params` (a list for the query's ? placeholders), `project_id` and `tier` (where unqualified
    table names are looked up) and `max_rows`. `truncated` in the answer says whether rows were left out.
    Heavy queries of lake tables go to a helper node, if there is one, unless `run_on` is "local"; with
    "helper" lighter ones do too. `ran_on` in the answer names the helper.
    """
    body = request.get_json(silent=True) or {}
    sql = str(body.get("query") or "").strip()
    if not sql:
        return jsonify({"status": "error", "error": "Query string is required"}), 400
    params, max_rows = body.get("params"), body.get("max_rows")
    if params is not None and not isinstance(params, list):
        return jsonify({"status": "error", "error": "'params' must be a list"}), 400
    if max_rows is not None and (not isinstance(max_rows, int) or max_rows < 1):
        return jsonify({"status": "error", "error": "'max_rows' must be a positive number"}), 400
    run_on = body.get("run_on") or "auto"
    if run_on not in ("auto", "local", "helper"):
        return jsonify({"status": "error", "error": "'run_on' must be auto, local or helper"}), 400

    project_id, limited = body.get("project_id"), g.projects is not None
    if limited:
        project_id = project_id or min(g.projects, default=None)
        if not project_keys.allowed(g.projects, project_id):
            return _deny("project_key", "This API key has no access to that project.", 403)
        refused = ducklake_engine._validate_sql_storage_isolation(sql)
        if not refused:
            try:
                answer = query_guard.check(sql, params, g.projects, project_id, body.get("tier"), ducklake_engine.row_limit(max_rows))
            except project_keys.NotAllowed as e:
                refused = str(e)
            else:
                if answer:
                    return jsonify(answer)
        if refused:
            return jsonify({"status": "error", "error": refused, "type": "project_key"}), 400

    if run_on != "local":
        answer = helper_pool.run(sql, params, project_id, body.get("tier"), max_rows, only_heavy=run_on == "auto")
        if answer:
            ducklake_engine.log_query(sql, get_client_ip(), answer["execution_time_ms"], answer["row_count"])
            return jsonify(answer)

    result = ducklake_engine.execute_query(
        sql, get_client_ip(), params=params, project_id=project_id, tier=body.get("tier"), max_rows=max_rows, lake_only=limited,
    )
    status_code = 200 if result.get("status") == "success" else 400
    return jsonify(result), status_code

@app.route("/ducklake/sync", methods=["POST", "GET"])
def ducklake_sync():
    """Forces rescanning of Bronze /srv/Warehouse mounts and synchronization of DuckLake catalogs."""
    stats = ducklake_engine.scan_and_sync()
    return jsonify({"status": "success", "synced": stats})

@app.route("/ducklake/scan", methods=["GET", "POST"])
def ducklake_scan():
    """Starts a Warehouse scan in the background (POST, `full` to check every row again), or tells how the last one went."""
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        started = ducklake_engine.start_scan(full=body.get("full") is True)
        return jsonify({"status": "success", "started": started, "scan": ducklake_engine.scan_status}), 202
    return jsonify({"status": "success", "scan": ducklake_engine.scan_status})

@app.route("/ducklake/convert", methods=["POST"])
def ducklake_convert():
    """Promotes a raw Bronze warehouse dataset (CSV/JSON/Parquet) into Silver or Gold via DuckDB SQL."""
    body = request.get_json(silent=True) or {}
    source_file = body.get("source_file", "").strip()
    table_name = body.get("table_name", "").strip() or None
    project_id = body.get("project_id", "").strip() or None
    tier = (body.get("tier") or "silver").strip().lower()

    if not source_file:
        return jsonify({"status": "error", "error": "source_file parameter is required"}), 400

    res = ducklake_engine.convert_raw_to_parquet(source_file, table_name, project_id=project_id, tier=tier, store=body.get("store") or None)
    status_code = 200 if res.get("status") == "success" else 400
    return jsonify(res), status_code

@app.route("/ducklake/promote", methods=["POST"])
def ducklake_promote():
    """Promotes a Silver DuckLake table into Gold via DuckDB SQL."""
    body = request.get_json(silent=True) or {}
    source_table = (body.get("source_table") or "").strip()
    target_table = (body.get("target_table") or "").strip() or None
    project_id = (body.get("project_id") or "").strip() or None
    source_tier = (body.get("source_tier") or "silver").strip().lower()
    target_tier = (body.get("target_tier") or "gold").strip().lower()
    sql_select = (body.get("sql_select") or "").strip() or None

    if not source_table and not sql_select:
        return jsonify({"status": "error", "error": "source_table or sql_select is required"}), 400

    res = ducklake_engine.promote_to_gold(
        source_table=source_table or (target_table or "promoted"),
        target_table=target_table,
        project_id=project_id,
        source_tier=source_tier,
        target_tier=target_tier,
        sql_select=sql_select,
    )
    status_code = 200 if res.get("status") == "success" else 400
    return jsonify(res), status_code

@app.route("/ducklake/queries", methods=["GET"])
def ducklake_queries_history():
    """Returns recent query logs from PostgreSQL warehouse.query_history."""
    limit = min(int(request.args.get("limit", 50)), 200)
    history = []
    try:
        with get_pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id, query_text, client_ip, execution_time_ms, row_count, status, error_message, created_at
                    FROM warehouse.query_history ORDER BY id DESC LIMIT %s;
                """, (limit,))
                for r in cur.fetchall():
                    history.append({
                        "id": r[0],
                        "query": r[1],
                        "client_ip": r[2],
                        "execution_time_ms": r[3],
                        "row_count": r[4],
                        "status": r[5],
                        "error_message": r[6],
                        "created_at": r[7].isoformat() if r[7] else None
                    })
    except Exception as e:
        return jsonify({"status": "error", "error": str(e)}), 500

    return jsonify({"status": "success", "history": history})

# ------------------------------------------------------------------------------
# DuckLake Guide Operations (Data Inlining Flush, Compaction, Snapshots, SDK)
# ------------------------------------------------------------------------------
@app.route("/ducklake_client.py", methods=["GET"])
@app.route("/client/python", methods=["GET"])
def download_python_client():
    """Serves the standalone DuckLake & Warehouse Python Client SDK."""
    sdk_path = Path(__file__).resolve().parent / "ducklake_client.py"
    if not sdk_path.exists():
        return jsonify({"status": "error", "error": "Client module ducklake_client.py not found"}), 404
    return send_file(
        str(sdk_path),
        mimetype="text/x-python",
        as_attachment=True,
        download_name="ducklake_client.py"
    )

@app.route("/ducklake/flush", methods=["POST"])
def ducklake_flush():
    """Flushes inlined records buffer into Parquet storage via native CALL ducklake_flush_inlined_data."""
    body = request.get_json(silent=True) or {}
    t_name = body.get("table_name")
    p_id = body.get("project_id")
    tier = body.get("tier")
    res = ducklake_engine.flush_inlined_data(t_name, p_id, tier=tier)
    return jsonify(res)

@app.route("/projects/<project_id>/flush", methods=["POST"])
def project_flush(project_id):
    """Flushes inlined records for a specific project partition."""
    body = request.get_json(silent=True) or {}
    t_name = body.get("table_name")
    tier = body.get("tier")
    res = ducklake_engine.flush_inlined_data(t_name, project_id, tier=tier)
    return jsonify(res)

@app.route("/ducklake/compact", methods=["POST"])
def ducklake_compact():
    """Compacts Parquet tables via native CALL ducklake_merge_adjacent_files."""
    body = request.get_json(silent=True) or {}
    t_name = body.get("table_name")
    p_id = body.get("project_id")
    tier = body.get("tier")
    res = ducklake_engine.merge_adjacent_files(t_name, p_id, tier=tier)
    return jsonify(res)

@app.route("/projects/<project_id>/compact", methods=["POST"])
def project_compact(project_id):
    """Compacts Parquet tables for a specific project partition."""
    body = request.get_json(silent=True) or {}
    t_name = body.get("table_name")
    tier = body.get("tier")
    res = ducklake_engine.merge_adjacent_files(t_name, project_id, tier=tier)
    return jsonify(res)

@app.route("/ducklake/expire", methods=["POST"])
def ducklake_expire():
    """Expires old snapshots via native CALL ducklake_expire_snapshots, or counts them with `dry_run`."""
    body = request.get_json(silent=True) or {}
    days = body.get("older_than_days")
    tier = body.get("tier")
    if days is not None and (not isinstance(days, int) or isinstance(days, bool) or days < 0):
        return jsonify({"status": "error", "error": "'older_than_days' must be a whole number, 0 or more"}), 400
    res = ducklake_engine.expire_snapshots(older_than_days=days, tier=tier, dry_run=body.get("dry_run") is True)
    return jsonify(res)

@app.route("/ducklake/cleanup", methods=["POST"])
def ducklake_cleanup():
    """Physically removes unreferenced/orphaned storage files via CALL ducklake_cleanup_old_files."""
    body = request.get_json(silent=True) or {}
    tier = body.get("tier")
    cleanup_all = bool(body.get("cleanup_all", False))
    res = ducklake_engine.cleanup_old_files(tier=tier, cleanup_all=cleanup_all)
    return jsonify(res)

@app.route("/ducklake/snapshots", methods=["GET"])
def ducklake_snapshots():
    """Returns transactional snapshot history from native <catalog>.snapshots()."""
    limit = int(request.args.get("limit", 100))
    tier = (request.args.get("tier") or "").strip().lower() or None
    snaps = ducklake_engine.get_snapshots(limit=limit, tier=tier)
    return jsonify({"status": "success", "snapshots": snaps})

@app.route("/ducklake/options", methods=["GET", "POST"])
def ducklake_options():
    """Get or set native DuckLake configuration options (<catalog>.options() / set_option)."""
    tier = (request.args.get("tier") or "").strip().lower() or None
    if request.method == "GET":
        try:
            opts = ducklake_engine.get_options(tier=tier)
            return jsonify({"status": "success", "options": opts})
        except Exception as e:
            return jsonify({"status": "error", "error": str(e)}), 500
    else:
        body = request.get_json(silent=True) or {}
        name = body.get("option_name")
        val = body.get("option_value")
        tier = (body.get("tier") or tier or "").strip().lower() or None
        if not name or val is None:
            return jsonify({"status": "error", "error": "option_name and option_value required"}), 400
        ducklake_engine.set_option(name, str(val), tier=tier)
        return jsonify({"status": "success", "updated": {name: str(val)}})

# ------------------------------------------------------------------------------
# 4. RESTful DuckLake Table Endpoints (GET, PUT, PATCH, DELETE)
# ------------------------------------------------------------------------------
@app.route("/ducklake/tables/<table_name>", methods=["GET", "HEAD", "PUT", "PATCH", "DELETE"])
def ducklake_table_resource(table_name):
    """
    RESTful Resource endpoint for a DuckLake Parquet Table:
      - GET    : Read table schema and preview records (or download parquet if requested).
      - PUT    : Idempotently create or replace the table with uploaded data or records.
      - PATCH  : Append new records or dataset rows to the existing table.
      - DELETE : Delete the table and remove its Parquet file and catalog metadata.
    """
    project_id = (request.args.get("project_id") or "").strip() or None
    tier = (request.args.get("tier") or "silver").strip().lower()

    if request.method in {"GET", "HEAD"}:
        accept_header = request.headers.get("Accept", "").lower()
        if "application/octet-stream" in accept_header or "application/x-parquet" in accept_header:
            return ducklake_table_download(table_name)

        try:
            limit = int(request.args.get("limit", 50))
            offset = int(request.args.get("offset", 0))
        except ValueError:
            return jsonify({"status": "error", "error": "limit and offset must be integers"}), 400

        cols_arg = request.args.get("columns")
        columns = [c.strip() for c in cols_arg.split(",") if c.strip()] if cols_arg else None
        result = ducklake_engine.get_table_preview(table_name, limit, offset, columns, project_id=project_id, tier=tier)
        status_code = 200 if result.get("status") == "success" else 404
        return jsonify(result), status_code

    elif request.method in {"PUT", "PATCH"}:
        return _write_table(table_name, project_id, tier)

    elif request.method == "DELETE":
        result, status_code = ducklake_engine.delete_table(table_name, project_id=project_id, tier=tier)
        return jsonify(result), status_code

@app.route("/ducklake/tables/<table_name>/download", methods=["GET"])
def ducklake_table_download(table_name):
    """Exports a DuckLake table snapshot to Parquet via DuckDB SQL and streams it."""
    sanitized = ducklake_engine.sanitize_table_name(table_name)
    project_id = (request.args.get("project_id") or "").strip() or None
    tier = (request.args.get("tier") or "silver").strip().lower()
    payload, err = ducklake_engine.export_table_parquet(sanitized, project_id=project_id, tier=tier)
    if err or payload is None:
        return jsonify({"status": "error", "error": err or f"Table '{table_name}' not found"}), 404
    return send_file(
        io.BytesIO(payload),
        as_attachment=True,
        download_name=f"{sanitized}.parquet",
        mimetype="application/octet-stream"
    )

# ------------------------------------------------------------------------------
# 5. RESTful Warehouse File & Category Endpoints (GET, PUT, DELETE)
# ------------------------------------------------------------------------------
LARGE_FILE_BYTES = 8 * 1024 * 1024
_file_server_seen = {"at": 0.0, "online": False}

def file_server_online() -> bool:
    """Whether the Warehouse file server accepts connections. Asked at most every 10 seconds."""
    if time.monotonic() - _file_server_seen["at"] > 10 or not _file_server_seen["at"]:
        try:
            socket.create_connection(("127.0.0.1", int(CONFIG["server"].get("warehouse_port") or 0)), timeout=1).close()
            online = True
        except (OSError, ValueError, OverflowError):
            online = False
        _file_server_seen.update(at=time.monotonic(), online=online)
    return _file_server_seen["online"]

def file_server_url() -> Optional[str]:
    """The Warehouse file server's address for this client, or None if it can't be used."""
    if not file_server_online():
        return None
    configured = str(CONFIG["server"].get("warehouse_url") or "").rstrip("/")
    if configured or is_https_request():  # a browser on https can't go on to an http address
        return configured or None
    host = urlsplit(f"//{request.host}").hostname or "127.0.0.1"
    return f"http://{f'[{host}]' if ':' in host else host}:{CONFIG['server']['warehouse_port']}"

def _store_path(path: Path) -> Tuple[str, str]:
    store = ducklake_engine._store_of(path)
    return store["id"], str(path.relative_to(store_root(store)))

def send_warehouse_file(path: Path):
    """Sends a small file; a client that wants a large one is sent on to the Warehouse file server."""
    base = file_server_url() if path.stat().st_size >= LARGE_FILE_BYTES else None
    if base:
        return redirect(base + file_links.make_link(CONFIG, *_store_path(path), hours=12, download=True), 307)
    return send_file(str(path.resolve()), as_attachment=True, download_name=path.name)

@app.route("/warehouse/links", methods=["POST"])
def warehouse_link():
    """
    A temporary link to a file, for players and pages that can't send an API key. Body: `path`, and
    optionally `store`, `hours` (12 unless given, at most 168) and `download` (save instead of play).
    """
    body = request.get_json(silent=True) or {}
    filename, store, hours = body.get("path"), body.get("store") or None, body.get("hours", 12)
    if not isinstance(filename, str) or not filename or not (store is None or isinstance(store, str)):
        return jsonify({"status": "error", "error": "'path' is required"}), 400
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= file_links.MAX_HOURS:
        return jsonify({"status": "error", "error": f"'hours' must be more than 0 and at most {file_links.MAX_HOURS}"}), 400
    path = own_file(ducklake_engine._find_warehouse_file(filename, store))
    if not path:
        return jsonify({"status": "error", "error": ducklake_engine.not_found(filename, store)}), 404
    base = file_server_url()
    if not base:
        reason = ("Set server.warehouse_url to the Warehouse file server's https:// address to make links here."
                  if file_server_online() else "The Warehouse file server is not running.")
        return jsonify({"status": "error", "error": reason}), 503
    url = base + file_links.make_link(CONFIG, *_store_path(path), hours=hours, download=body.get("download") is True)
    return jsonify({"status": "success", "url": url, "expires_at": int(time.time() + hours * 3600)})

warehouse_uploads = uploads.Uploads(ducklake_engine)
uploads.add_routes(app, lambda: (CONFIG, ducklake_engine.warehouse_sources))  # used while there is no file server

@app.route("/warehouse/uploads", methods=["POST"])
def upload_start():
    """Starts an upload of any size, or goes on with it. See uploads.py."""
    result = warehouse_uploads.start(CONFIG, request.get_json(silent=True) or {}, lambda path: own_file(path) is not None)
    if "address" in result:
        result["url"] = (file_server_url() or "") + result.pop("address")  # else on this server
    return jsonify({"status": "success", **result})

@app.route("/warehouse/uploads/<upload_id>/finish", methods=["POST"])
def upload_finish(upload_id):
    """Puts an upload that has arrived in its place."""
    return jsonify({"status": "success", **warehouse_uploads.finish(
        upload_id, request.get_json(silent=True) or {}, lambda path: own_file(path) is not None)}), 201

@app.route("/warehouse/uploads/<upload_id>", methods=["DELETE"])
def upload_cancel(upload_id):
    """Gives up an unfinished upload and deletes what has arrived."""
    warehouse_uploads.cancel(upload_id, request.args.get("store"), lambda path: own_file(path) is not None)
    return jsonify({"status": "success"})

# The upload app for phones, and the command for Linux
@app.route("/upload", methods=["GET"])
def upload_page():
    response = app.make_response(render_template("upload.html"))
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    return response

@app.route("/upload/app.webmanifest", methods=["GET"])
def upload_manifest():
    icons = [{"src": f"/static/upload-{n}.png", "sizes": f"{n}x{n}", "type": "image/png", "purpose": p} for n in (192, 512) for p in ("any", "maskable")]
    response = jsonify({
        "id": "/upload", "name": "Warehouse Upload", "short_name": "Warehouse", "start_url": "/upload", "scope": "/upload",
        "display": "standalone", "background_color": "#0d1117", "theme_color": "#0d1117", "icons": icons,
        "share_target": {"action": "/upload/share", "method": "POST", "enctype": "multipart/form-data",
                         "params": {"files": [{"name": "files", "accept": ["*/*"]}]}},
    })
    response.mimetype = "application/manifest+json"
    return response

@app.route("/upload/sw.js", methods=["GET"])
def upload_worker():
    response = send_file(BASE_DIR / "static" / "upload-sw.js", mimetype="text/javascript", max_age=0)
    response.headers["Service-Worker-Allowed"] = "/upload"
    return response

@app.route("/upload/share", methods=["POST"])
def upload_shared():
    """Shared files are handled in the phone by the service worker. Without it, only the page can be shown."""
    return redirect("/upload?share=failed", 303)

@app.route("/client/upload", methods=["GET"])
def download_upload_client():
    """The upload command for Linux, and for Termux on Android."""
    return send_file(BASE_DIR / "clients" / "warehouse_upload.py", mimetype="text/x-python", as_attachment=True, download_name="warehouse-upload")

@app.route("/client/android", methods=["GET"])
def download_android_app():
    """The Android app, if it has been built for this server: clients/android/build.sh puts it here."""
    apk = BASE_DIR / "clients" / "android" / "warehouse-upload.apk"
    if not apk.is_file():
        return jsonify({"status": "error", "error": "The Android app has not been built for this server. See docs/10-android-app.md."}), 404
    return send_file(apk, mimetype="application/vnd.android.package-archive", as_attachment=True,
                     download_name="warehouse-upload.apk", max_age=0)

# ------------------------------------------------------------------------------
# The Warehouse viewer: projects, folders, and what is in files
# ------------------------------------------------------------------------------
@app.route("/viewer", methods=["GET"])
def viewer_page():
    """Browse a project's files, and look at mail, documents, pictures and the rest. See docs/09-viewer.md."""
    nonce = secrets.token_urlsafe(18)
    files = file_server_url()
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(files)) if files else ""
    response = app.make_response(render_template("viewer.html", nonce=nonce))
    # Mail is shown in a frame that inherits this, so that it can't load anything from elsewhere either
    response.headers["Content-Security-Policy"] = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
        f"img-src 'self' data: blob: {origin}; media-src blob: {origin}; frame-src blob: {origin}; "
        "manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ).replace("  ", " ")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response

class CatalogueDown(Exception):
    pass

@app.errorhandler(CatalogueDown)
def catalogue_down(error):
    return jsonify({"status": "error", "error": "The list of Warehouse files in PostgreSQL can't be read now. Is PostgreSQL running?"}), 503

def catalogue(read, *args, **kwargs):
    """Reads the Warehouse's list of files in PostgreSQL."""
    try:
        return read(*args, **kwargs)
    except StoreError:
        raise
    except Exception as e:
        logger.error(f"Reading the Warehouse catalogue failed: {e}")
        raise CatalogueDown() from e

@app.route("/warehouse/projects", methods=["GET", "POST"])
def warehouse_projects():
    """
    The projects and where their new files go (`folder`). POST {"name": "Holiday 2026"} makes a project, or
    gives the one of that name. Personal is always there, for files that belong to no project.
    """
    projects = [p for p in catalogue(ducklake_engine.warehouse_projects) if project_keys.allowed(g.projects, p["project_id"])]
    if request.method == "GET":
        return jsonify({"status": "success", "projects": projects})
    name = (request.get_json(silent=True) or {}).get("name")
    if not isinstance(name, str) or not 0 < len(name.strip()) <= 64 or any(ord(c) < 32 or ord(c) == 127 for c in name):
        return jsonify({"status": "error", "error": "Give the project a name of at most 64 characters"}), 400
    name = name.strip()
    project_id = sanitize_ident(name, "p")
    if project_id in ("default", "main"):
        return jsonify({"status": "error", "error": f"'{name}' is taken by the server. Choose another name."}), 400
    known = next((p for p in projects if p["project_id"] == project_id), None)
    if known:
        return jsonify({"status": "success", "created": False, "project": known})
    if not project_keys.allowed(g.projects, project_id):
        return _deny("project_key", "This API key has no access to that project.", 403)
    result = ducklake_engine.create_project(project_id, name)
    if result.get("status") != "success":
        return jsonify(result), 400
    logger.info(f"Project '{project_id}' made from the viewer or an upload client, from {get_client_ip()}")
    project = next((p for p in catalogue(ducklake_engine.warehouse_projects) if p["project_id"] == project_id), None)
    return jsonify({"status": "success", "created": True, "project": project}), 201

def _number(name: str, default: int = 0) -> int:
    value = request.args.get(name, "")
    if not value:
        return default
    if not value.isascii() or not value.isdigit():
        raise StoreError(f"'{name}' must be a number")
    return int(value)

@app.route("/warehouse/browse", methods=["GET"])
def warehouse_browse():
    """
    A folder of a project: ?project=personal&path=personal/photos. With ?q= (part of a name or path)
    or ?kind= (mail, pdf, image, video, audio, document or text) the matching files anywhere below it.
    """
    args = request.args
    kind = args.get("kind", "").strip()
    if kind and kind not in viewer.FILTERS:
        return jsonify({"status": "error", "error": f"'kind' must be one of {', '.join(viewer.FILTERS)}"}), 400
    if not project_keys.allowed(g.projects, args.get("project") or "personal"):
        return _deny("project_key", "This API key has no access to that project.", 403)
    result = catalogue(
        ducklake_engine.browse_warehouse, args.get("project") or "personal", args.get("path", ""), args.get("q", "").strip(),
        viewer.FILTERS.get(kind), limit=200, offset=_number("offset"),
    )
    for f in result["files"]:
        f["kind"] = viewer.kind_of(f["name"])
        file_path = f.pop("file_path")
        if f["kind"] == "mail" and file_path:
            f["title"] = viewer.mail_title(Path(file_path))
    response = jsonify({"status": "success", **result})
    response.headers["Cache-Control"] = "no-store"
    return response

@app.route("/warehouse/view", methods=["GET"])
def warehouse_view():
    """
    What the viewer shows of a file: ?path=...&store=... Text comes in parts: ?offset= is where the next one
    starts. Pictures, audio, video and PDFs only get their kind: ask POST /warehouse/links for an address.
    """
    path, store = request.args.get("path", ""), request.args.get("store") or None
    file = own_file(ducklake_engine.viewer_file(path, store))
    if not file:
        return jsonify({"status": "error", "error": ducklake_engine.not_found(path, store)}), 404
    offset = _number("offset")
    try:
        shown = viewer.view(file, offset)
    except Exception as e:
        logger.warning(f"The viewer could not read {file}: {e}")
        shown = {"kind": "binary", "size": file.stat().st_size, "reason": "This file could not be read."}
    store_id, rel = _store_path(file)
    response = jsonify({"status": "success", "store": store_id, "path": rel, "name": file.name, **shown})
    response.headers["Cache-Control"] = "no-store"
    return response

@app.route("/warehouse/categories", methods=["GET"])
def warehouse_categories_list():
    """Lists aggregated warehouse file categories with file counts and sizes."""
    categories = ducklake_engine.get_warehouse_categories()
    return jsonify({
        "status": "success",
        "warehouse_directory": str(ducklake_engine.warehouse_dir),
        "categories": categories
    })

@app.route("/warehouse/files", methods=["GET"])
def warehouse_files_list():
    """Lists or recursively searches raw files cataloged in the Warehouse."""
    q = request.args.get("q", "").strip()
    cat = request.args.get("category", "").strip() or None
    fmt = request.args.get("format", "").strip() or None
    try:
        limit = int(request.args.get("limit", 500))
        offset = int(request.args.get("offset", 0))
    except ValueError:
        limit, offset = 500, 0

    store = requested_store()
    if q or cat or fmt or store or g.projects is not None or "limit" in request.args or "offset" in request.args:
        res = ducklake_engine.search_warehouse_files(query=q, category=cat, format_filter=fmt, limit=limit, offset=offset, store=store,
                                                     projects=g.projects)
        res["warehouse_directory"] = str(ducklake_engine.warehouse_dir)
        return jsonify(res)

    files = []
    try:
        with get_pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT file_name, file_path, file_format, file_size_bytes, status, schema_info,
                           last_scanned, relative_path, category, project_id, warehouse_mount, source_id
                    FROM warehouse.raw_files ORDER BY category ASC, relative_path ASC, file_name ASC LIMIT 5000;
                """)
                for r in cur.fetchall():
                    files.append({
                        "file_name": r[0],
                        "file_path": r[1],
                        "format": r[2],
                        "file_size_bytes": r[3],
                        "status": r[4],
                        "schema": r[5] if isinstance(r[5], list) else (json.loads(r[5]) if r[5] else []),
                        "last_scanned": r[6].isoformat() if r[6] else None,
                        "relative_path": r[7] or r[0],
                        "category": r[8] or "default/general",
                        "project_id": r[9] or "default",
                        "warehouse_mount": r[10] or "default",
                        "store": r[11] or "default",
                    })
    except Exception as e:
        return jsonify({"status": "error", "error": str(e)}), 500

    return jsonify({
        "status": "success",
        "warehouse_directory": str(ducklake_engine.warehouse_dir),
        "total_count": len(files),
        "files": files
    })

@app.route("/warehouse/files/<path:filename>", methods=["GET", "HEAD", "PUT", "DELETE"])
def warehouse_file_resource(filename):
    """
    RESTful Resource endpoint for a Raw Warehouse File:
      - GET    : Read/download file, or preview text/JSON with ?preview=true.
      - PUT    : Idempotently create or replace the file at this exact URI.
      - DELETE : Delete the file at this exact URI.
    ?store= picks a Warehouse store. Without it the file is looked up in every store, and a new
    file goes to the default one.
    """
    store = request.args.get("store") or None
    if request.method in {"GET", "HEAD"}:
        preview_mode = request.args.get("preview", "false").lower() in {"true", "1", "yes"}
        if g.projects is not None and not own_file(ducklake_engine._find_warehouse_file(filename, store)):
            return jsonify({"status": "error", "error": ducklake_engine.not_found(filename, store)}), 404
        if preview_mode:
            max_lines = int(request.args.get("max_lines", 100))
            res = ducklake_engine.read_warehouse_preview(filename, max_lines, store)
            status_code = 200 if res.get("status") == "success" else 404
            return jsonify(res), status_code
        else:
            safe_path = ducklake_engine._find_warehouse_file(filename, store)
            if not safe_path:
                return jsonify({"status": "error", "error": ducklake_engine.not_found(filename, store)}), 404
            return send_warehouse_file(safe_path)

    elif request.method == "PUT":
        safe_path = ducklake_engine.warehouse_write_path(filename, store)
        if not safe_path:
            return jsonify({"status": "error", "error": "Invalid filename or path traversal detected"}), 400
        check_own_file(safe_path)

        is_new = not safe_path.exists()
        os.makedirs(safe_path.parent, exist_ok=True)
        content_type = request.headers.get("Content-Type", "").lower()

        # 1. Multipart Form Upload
        if "multipart/form-data" in content_type and "file" in request.files:
            file_storage = request.files["file"]
            if not file_storage:
                return jsonify({"status": "error", "error": "No file uploaded in form"}), 400
            file_storage.save(str(safe_path))

        # 2. Raw Body Stream (binary or text)
        else:
            data = request.get_data()
            with open(safe_path, "wb") as f:
                f.write(data)

        ducklake_engine._catalog_changes([safe_path])
        status_code = 201 if is_new else 200
        wh = ducklake_engine._store_of(safe_path)
        return jsonify({
            "status": "success",
            "message": "File created" if is_new else "File replaced",
            "file_name": safe_path.name,
            "store": wh["id"],
            "relative_path": str(safe_path.relative_to(store_root(wh))),
            "file_path": str(safe_path),
            "file_size_bytes": safe_path.stat().st_size,
            "format": safe_path.suffix.lower().lstrip(".")
        }), status_code

    elif request.method == "DELETE":
        check_own_file(ducklake_engine._find_warehouse_file(filename, store))
        result, status_code = ducklake_engine.delete_warehouse_file(filename, store)
        return jsonify(result), status_code

# ------------------------------------------------------------------------------
# Backwards-Compatible Ingestion Command Aliases
# ------------------------------------------------------------------------------
@app.route("/ducklake/upload", methods=["POST"])
def ducklake_upload():
    """Uploads a dataset file into DuckLake (Convenience POST alias for PUT /ducklake/tables/<name>)."""
    if "file" not in request.files:
        return jsonify({"status": "error", "error": "No 'file' field in multipart/form-data payload"}), 400
    file_storage = request.files["file"]
    if not file_storage or not file_storage.filename:
        return jsonify({"status": "error", "error": "Uploaded file has no filename"}), 400

    table_name = request.form.get("table_name")
    project_id = request.form.get("project_id") or request.args.get("project_id")
    tier = (request.form.get("tier") or request.args.get("tier") or "silver").strip().lower()
    mode = request.form.get("mode", "replace").lower()
    if mode not in {"replace", "append"}:
        mode = "replace"

    result = ducklake_engine.ingest_file_to_ducklake(file_storage, file_storage.filename, table_name, mode, project_id=project_id, tier=tier)
    status_code = 200 if result.get("status") == "success" else 400
    return jsonify(result), status_code

@app.route("/ducklake/insert", methods=["POST"])
def ducklake_insert():
    """Ingests JSON records into DuckLake (Convenience POST alias for PUT/PATCH /ducklake/tables/<name>)."""
    body = request.get_json(silent=True) or {}
    table_name = body.get("table_name")
    project_id = body.get("project_id") or request.args.get("project_id")
    tier = (body.get("tier") or request.args.get("tier") or "silver").strip().lower()
    records = body.get("records")
    mode = body.get("mode", "append").lower()

    if not table_name:
        return jsonify({"status": "error", "error": "'table_name' is required"}), 400
    if not records or not isinstance(records, list):
        return jsonify({"status": "error", "error": "'records' must be a non-empty array of JSON objects"}), 400
    if mode not in {"append", "replace"}:
        mode = "append"

    result = ducklake_engine.insert_records(table_name, records, mode, project_id=project_id, tier=tier)
    status_code = 200 if result.get("status") == "success" else 400
    return jsonify(result), status_code

@app.route("/warehouse/upload", methods=["POST"])
def warehouse_upload():
    """Uploads file into Bronze Warehouse (Convenience POST alias for PUT /warehouse/files/<path>)."""
    if "file" not in request.files:
        return jsonify({"status": "error", "error": "No 'file' field in multipart/form-data payload"}), 400
    file_storage = request.files["file"]
    if not file_storage or not file_storage.filename:
        return jsonify({"status": "error", "error": "Uploaded file has no filename"}), 400

    dest_subfolder = request.form.get("destination_path", "")
    project_id = request.form.get("project_id") or request.args.get("project_id")
    warehouse_mount = request.form.get("warehouse_mount", "default").strip() or "default"
    overwrite = request.form.get("overwrite", "true").lower() in {"true", "1", "yes"}

    result = ducklake_engine.save_warehouse_file(
        file_storage, file_storage.filename, dest_subfolder, overwrite, project_id=project_id, warehouse_mount=warehouse_mount,
        store=requested_store(),
    )
    status_code = 200 if result.get("status") == "success" else 400
    return jsonify(result), status_code

@app.route("/warehouse/write", methods=["POST"])
def warehouse_write():
    """Writes raw content into Warehouse (Convenience POST alias for PUT /warehouse/files/<path>)."""
    body = request.get_json(silent=True) or {}
    filename = body.get("filename")
    content = body.get("content")
    mode = body.get("mode", "overwrite").lower()

    if not filename:
        return jsonify({"status": "error", "error": "'filename' is required"}), 400
    if content is None:
        return jsonify({"status": "error", "error": "'content' is required"}), 400
    if mode not in {"overwrite", "append"}:
        mode = "overwrite"

    if g.projects is not None:
        check_own_file(ducklake_engine.warehouse_write_path(str(filename), body.get("store") or None))
    result = ducklake_engine.write_warehouse_text(filename, str(content), mode, body.get("store") or None)
    status_code = 200 if result.get("status") == "success" else 400
    return jsonify(result), status_code

# ------------------------------------------------------------------------------
# 6. Service Discovery & LLM Agent Manifest
# ------------------------------------------------------------------------------
def generate_service_manifest(client_ip: str) -> Dict[str, Any]:
    """Generates dynamic manifest and OpenAI tool definitions for client applications and local models."""
    ai_allowed = is_ip_allowed_for_ai(client_ip)

    parquet_tables = []
    warehouse_files = []
    try:
        for t in ducklake_engine.list_ducklake_tables():
            parquet_tables.append({
                "catalog": t["catalog"],
                "tier": t["tier"],
                "table_name": t["table_name"],
                "full_name": t["full_name"],
                "source_path": t["source_path"],
                "row_count": t["row_count"],
                "file_size_bytes": t["file_size_bytes"],
                "columns": t["schema"],
                "sql_query_example": f"SELECT * FROM {t['full_name']} LIMIT 10;",
            })

        with get_pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT file_name, file_path, file_format, file_size_bytes, status, schema_info, relative_path, warehouse_mount
                    FROM warehouse.raw_files ORDER BY file_name ASC LIMIT 500;
                """)
                for r in cur.fetchall():
                    warehouse_files.append({
                        "file_name": r[0],
                        "file_path": r[1],
                        "file_format": r[2],
                        "file_size_bytes": r[3],
                        "status": r[4],
                        "schema": r[5] if isinstance(r[5], list) else json.loads(r[5] or "[]"),
                        "relative_path": r[6] or r[0],
                        "warehouse_mount": r[7] or "default",
                    })
    except Exception as e:
        logger.warning(f"Error reading catalog for manifest: {e}")

    tools = [
        {
            "type": "function",
            "function": {
                "name": "query_ducklake",
                "description": "Execute an analytical SQL query on DuckLake Parquet tables or DuckDB views. Query runs at memory speed directly over Parquet files in /srv/DuckLake.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "DuckDB SQL statement to execute. E.g., 'SELECT * FROM cluster_nodes WHERE status = \\'active\\';' or 'SHOW TABLES;'."
                        }
                    },
                    "required": ["query"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "get_table_schema",
                "description": "Get column names, data types, row count, and sample data rows from a DuckLake Parquet table.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "table_name": {
                            "type": "string",
                            "description": "Name of the DuckLake table to inspect."
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Number of preview rows to fetch (default: 10, max: 100)."
                        }
                    },
                    "required": ["table_name"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "insert_ducklake_records",
                "description": "Ingest structured records directly into a DuckLake Parquet table. Automatically creates the table if it does not exist, or appends records to it using ZSTD compression.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "table_name": {
                            "type": "string",
                            "description": "Target DuckLake table name."
                        },
                        "records": {
                            "type": "array",
                            "items": { "type": "object" },
                            "description": "List of JSON objects representing rows to insert."
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["append", "replace"],
                            "description": "Whether to append to the existing table or replace it (default: 'append')."
                        }
                    },
                    "required": ["table_name", "records"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "write_warehouse_file",
                "description": "Write or append raw text, JSON, or CSV data directly to a file inside the Warehouse (/srv/Warehouse).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {
                            "type": "string",
                            "description": "Relative filename or path within the warehouse (e.g., 'metrics/log.jsonl' or 'raw_data.csv')."
                        },
                        "content": {
                            "type": "string",
                            "description": "The string content to write."
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["overwrite", "append"],
                            "description": "Write mode: 'overwrite' to replace file, 'append' to add to end (default: 'overwrite')."
                        }
                    },
                    "required": ["filename", "content"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "read_warehouse_file",
                "description": "Read the contents or preview of a raw file stored in the Warehouse (/srv/Warehouse).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {
                            "type": "string",
                            "description": "Relative filename or path inside /srv/Warehouse."
                        },
                        "max_lines": {
                            "type": "integer",
                            "description": "Maximum number of lines to preview (default: 100)."
                        }
                    },
                    "required": ["filename"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "list_warehouse_files",
                "description": "List all raw files currently stored in the Warehouse (/srv/Warehouse) with formats, sizes, and paths.",
                "parameters": {
                    "type": "object",
                    "properties": {}
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "convert_warehouse_to_parquet",
                "description": "Convert a raw warehouse dataset (e.g., CSV or JSON) into a high-performance compressed Parquet file in DuckLake (/srv/DuckLake).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "source_file": {
                            "type": "string",
                            "description": "Filename of the raw dataset in the Warehouse."
                        },
                        "table_name": {
                            "type": "string",
                            "description": "Optional custom table name for the created Parquet file."
                        }
                    },
                    "required": ["source_file"]
                }
            }
        }
    ]

    system_prompt = (
        "You are an intelligent data assistant connected to a DuckLakeHouse server (Medallion Architecture).\n"
        "- Bronze (/srv/Warehouse/<project>) contains raw unstructured and semi-structured files (CSV, JSON, SQLite, text).\n"
        "- Silver (/srv/DuckLakeSilver) and Gold (/srv/DuckLakeGold) are native DuckLake catalogs queried via DuckDB.\n"
        "- Dedicated project schemas isolate tables under silver.<project>.<table> and gold.<project>.<table>.\n"
        "- Metadata is partitioned in PostgreSQL schemas (`ducklake_silver`, `ducklake_gold`, `warehouse`, `ai`, `ca`).\n\n"
        "URL Prefix Convention:\n"
        "- The '/v1/' prefix is strictly reserved for OpenAI-compatible AI endpoints (/v1/models, /v1/chat/completions, /v1/completions, /v1/embeddings). '/api/' has the same in Ollama's format.\n"
        "- Analytical DuckLake, raw Warehouse, Projects, and Management endpoints reside at clean root paths (/ducklake/*, /warehouse/*, /projects/*, /config, /status, /manifest).\n\n"
        "RESTful HTTP Conventions:\n"
        "1. PUT is used to idempotently create or replace resources at a specific URI (tables or files).\n"
        "2. PATCH is used for partial updates / appending data to an existing resource.\n"
        "3. GET is used for reading resource schemas, contents, and downloading files.\n"
        "4. DELETE is used for dropping tables and deleting warehouse files.\n"
        "5. POST is reserved strictly for commands and actions (running SQL queries, converting formats, syncing catalog, chat completions).\n\n"
        "Guidelines for Actions:\n"
        "1. For analytical questions and aggregation, use 'query_ducklake' or inspect tables with 'get_table_schema'.\n"
        "2. To store structured records from your analysis, use 'insert_ducklake_records' (PUT / PATCH).\n"
        "3. To upload or replace raw files, use 'write_warehouse_file' (PUT).\n"
        "4. To read raw data, use 'read_warehouse_file' (GET).\n"
        "5. To transform a raw CSV/JSON dataset into an optimized Parquet table, use 'convert_warehouse_to_parquet' (POST)."
    )

    rest_api_guide = {
        "restful_ducklake_table_endpoints": [
            {
                "path": "/ducklake/tables/<table_name>",
                "method": "PUT",
                "description": "RESTful Idempotent Create or Replace Table. Accepts CSV/TSV/JSON/Parquet raw stream, JSON records array, or multipart file.",
                "curl_example": "curl -X PUT http://<host>:5000/ducklake/tables/inventory --data-binary @inventory.csv -H 'Content-Type: text/csv'"
            },
            {
                "path": "/ducklake/tables/<table_name>",
                "method": "PATCH",
                "description": "RESTful Partial Update / Append to Table. Appends new rows to existing Parquet table using UNION ALL BY NAME.",
                "curl_example": "curl -X PATCH http://<host>:5000/ducklake/tables/inventory -H 'Content-Type: application/json' -d '[{\"sku\":\"A104\",\"qty\":10}]'"
            },
            {
                "path": "/ducklake/tables/<table_name>",
                "method": "GET",
                "description": "RESTful Read Table Resource. Returns column schema and preview data rows (or streams Parquet if Accept: application/octet-stream).",
                "query_params": {"limit": "integer (default 50)", "offset": "integer (default 0)", "columns": "comma-separated column list"},
                "curl_example": "curl http://<host>:5000/ducklake/tables/cluster_nodes?limit=10"
            },
            {
                "path": "/ducklake/tables/<table_name>",
                "method": "DELETE",
                "description": "RESTful Delete Table Resource. Deletes Parquet file, drops DuckDB view, and removes catalog metadata.",
                "curl_example": "curl -X DELETE http://<host>:5000/ducklake/tables/old_table"
            },
            {
                "path": "/ducklake/tables/<table_name>/download",
                "method": "GET",
                "description": "Explicit download endpoint for the table's raw .parquet file.",
                "curl_example": "curl -O http://<host>:5000/ducklake/tables/cluster_nodes/download"
            }
        ],
        "restful_warehouse_file_endpoints": [
            {
                "path": "/warehouse/files/<path:filename>",
                "method": "PUT",
                "description": "RESTful Idempotent Create or Replace Raw File at exact URI. Accepts raw binary or text stream, JSON, or multipart.",
                "curl_example": "curl -X PUT http://<host>:5000/warehouse/files/configs/cluster.conf --data-binary @cluster.conf"
            },
            {
                "path": "/warehouse/files/<path:filename>",
                "method": "GET",
                "description": "RESTful Read / Download Raw File at exact URI. Add ?preview=true to view JSON lines of text/CSV files.",
                "query_params": {"preview": "true/false (returns JSON lines if true)", "max_lines": "integer (default 100)"},
                "curl_example": "curl 'http://<host>:5000/warehouse/files/sample_telemetry.csv?preview=true'"
            },
            {
                "path": "/warehouse/files/<path:filename>",
                "method": "DELETE",
                "description": "RESTful Delete Raw File at exact URI. Deletes file and updates PostgreSQL catalog.",
                "curl_example": "curl -X DELETE http://<host>:5000/warehouse/files/temp_data.csv"
            },
            {
                "path": "/warehouse/files",
                "method": "GET",
                "description": "List all raw files stored in the Warehouse collection.",
                "curl_example": "curl http://<host>:5000/warehouse/files"
            },
            {
                "path": "/warehouse/sources",
                "method": "GET",
                "description": "Warehouse stores (one per drive) with free space, and whether each is online. "
                               "Add ?store=<id> to any Warehouse or project file request to use one of them.",
                "curl_example": "curl http://<host>:5000/warehouse/sources"
            }
        ],
        "project_partition_endpoints": [
            {
                "path": "/projects",
                "method": "GET",
                "description": "List all project partitions with DuckLake and Warehouse storage metrics.",
                "curl_example": "curl http://<host>:5000/projects"
            },
            {
                "path": "/projects",
                "method": "POST",
                "content_type": "application/json",
                "description": "Create a new isolated project partition under /srv/DuckLake/<id> and /srv/Warehouse/<id>.",
                "body_example": {"project_id": "my_app", "description": "My application archive"},
                "curl_example": "curl -X POST http://<host>:5000/projects -H 'Content-Type: application/json' -d '{\"project_id\":\"my_app\"}'"
            },
            {
                "path": "/projects/setup",
                "method": "POST",
                "content_type": "application/json",
                "description": "For administrators: create a project with an optional PostgreSQL database (pgvector) and API key. "
                               "Returns the lines for the app's .env file once.",
                "body_example": {"project_id": "my_app", "ducklake": True, "warehouse": True,
                                 "postgres": {"pgvector": True}, "api_key": True},
                "curl_example": "curl -b jar -X POST http://<host>:5000/projects/setup -H 'Content-Type: application/json' "
                                "-d '{\"project_id\":\"my_app\",\"postgres\":true,\"api_key\":true}'"
            },
            {
                "path": "/projects/<project_id>",
                "method": "GET",
                "description": "Get details, table list, and file list for a specific project partition.",
                "curl_example": "curl http://<host>:5000/projects/my_app"
            },
            {
                "path": "/projects/<project_id>",
                "method": "DELETE",
                "description": "Delete a project partition and all its tables and files.",
                "curl_example": "curl -X DELETE http://<host>:5000/projects/my_app"
            },
            {
                "path": "/projects/<project_id>/tables/<table_name>",
                "method": "PUT",
                "description": "RESTful Idempotent Create or Replace Parquet Table within project partition.",
                "curl_example": "curl -X PUT http://<host>:5000/projects/my_app/tables/metrics -F 'file=@metrics.csv'"
            },
            {
                "path": "/projects/<project_id>/tables/<table_name>",
                "method": "PATCH",
                "description": "RESTful Partial Update / Append records to an existing project table.",
                "curl_example": "curl -X PATCH http://<host>:5000/projects/my_app/tables/metrics -H 'Content-Type: application/json' -d '[{\"val\":42}]'"
            },
            {
                "path": "/projects/<project_id>/files/<path:filename>",
                "method": "PUT",
                "description": "RESTful Upload or Replace raw file in project warehouse.",
                "curl_example": "curl -X PUT http://<host>:5000/projects/my_app/files/logs/run.log --data-binary @run.log"
            },
            {
                "path": "/projects/<project_id>/files",
                "method": "POST",
                "description": "Upload many raw files at once as an uncompressed tar, keeping folders. Returns each file's size and SHA-256.",
                "curl_example": "tar -cf - logs | curl -X POST http://<host>:5000/projects/my_app/files -H 'Content-Type: application/x-tar' --data-binary @-"
            },
            {
                "path": "/projects/<project_id>/files/<path:filename>",
                "method": "DELETE",
                "description": "RESTful Delete raw file from project warehouse.",
                "curl_example": "curl -X DELETE http://<host>:5000/projects/my_app/files/logs/run.log"
            }
        ],
        "command_endpoints_post": [
            {
                "path": "/ducklake/query",
                "method": "POST",
                "content_type": "application/json",
                "description": "Command: Execute analytical SQL query across DuckLake Parquet tables and warehouse datasets.",
                "body_example": {"query": "SELECT * FROM cluster_nodes WHERE role = ? LIMIT 5;", "params": ["compute"]},
                "optional_fields": {
                    "params": "Values for the ? placeholders. They are not written to the query history.",
                    "project_id": "Project whose tables unqualified names refer to.",
                    "tier": "silver (default) or gold, used with project_id.",
                    "max_rows": "Rows to return at most; 'truncated' in the answer says if there were more."
                },
                "curl_example": "curl -X POST http://<host>:5000/ducklake/query -H 'Content-Type: application/json' -d '{\"query\":\"SELECT * FROM cluster_nodes LIMIT 5;\"}'"
            },
            {
                "path": "/ducklake/convert",
                "method": "POST",
                "content_type": "application/json",
                "description": "Command: Convert a raw warehouse dataset (CSV/JSON) into compressed Parquet lake storage.",
                "body_example": {"source_file": "telemetry.csv", "table_name": "telemetry"},
                "curl_example": "curl -X POST http://<host>:5000/ducklake/convert -H 'Content-Type: application/json' -d '{\"source_file\":\"telemetry.csv\"}'"
            },
            {
                "path": "/ducklake/sync",
                "method": "POST",
                "description": "Command: Trigger rescan and synchronization of /srv/DuckLake and /srv/Warehouse.",
                "curl_example": "curl -X POST http://<host>:5000/ducklake/sync"
            },
            {
                "path": "/v1/chat/completions",
                "method": "POST",
                "content_type": "application/json",
                "description": "Command: Generate chat completions from local ONNX LLM (restricted to 10.0.2.0/24).",
                "curl_example": "curl -X POST http://10.0.2.1:5000/v1/chat/completions -H 'Content-Type: application/json' -d '{\"model\":\"qwen2-int4-0.5b\",\"messages\":[{\"role\":\"user\",\"content\":\"Hi\"}]}'"
            },
            {
                "path": "/v1/embeddings",
                "method": "POST",
                "content_type": "application/json",
                "description": "Command: Turn texts into vectors for search with a local embedding model (restricted to 10.0.2.0/24). /api/embed does the same in Ollama's format.",
                "curl_example": "curl -X POST http://10.0.2.1:5000/v1/embeddings -H 'Content-Type: application/json' -d '{\"model\":\"embeddinggemma-2\",\"input\":[\"Hi\"]}'"
            }
        ],
        "ducklake_guide_operations": [
            {
                "path": "/ducklake/flush",
                "method": "POST",
                "description": "Flush small inlined records buffer into persistent Parquet storage (Chapter 3: CALL ducklake_flush_inlined_data).",
                "curl_example": "curl -X POST http://<host>:5000/ducklake/flush"
            },
            {
                "path": "/ducklake/compact",
                "method": "POST",
                "description": "Compacts Parquet lake tables to optimize row group size and ZSTD compression (Chapter 5: CALL ducklake_merge_adjacent_files).",
                "curl_example": "curl -X POST http://<host>:5000/ducklake/compact"
            },
            {
                "path": "/ducklake/cleanup",
                "method": "POST",
                "description": "Physically removes obsolete/temporary storage files (Chapter 5: CALL ducklake_cleanup_old_files).",
                "curl_example": "curl -X POST http://<host>:5000/ducklake/cleanup"
            },
            {
                "path": "/ducklake/snapshots",
                "method": "GET",
                "description": "Inspect catalog snapshot transaction history and operations (Chapter 4: FROM snapshots()).",
                "curl_example": "curl http://<host>:5000/ducklake/snapshots"
            },
            {
                "path": "/ducklake_client.py",
                "method": "GET",
                "description": "Download standalone, zero-dependency Python Client SDK module for apps and projects.",
                "curl_example": "curl -O http://<host>:5000/ducklake_client.py"
            }
        ],
        "discovery_endpoints": [
            {
                "path": "/manifest",
                "method": "GET",
                "description": "Self-describing service manifest, dynamic active catalog, and OpenAI tool definitions for LLM agents."
            },
            {
                "path": "/openapi.json",
                "method": "GET",
                "description": "Standard OpenAPI 3.0.3 specification for the entire service."
            }
        ]
    }

    return {
        "service": "DuckLakeHouse",
        "version": "1.2.0",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "client": {
            "ip": client_ip,
            "ai_inference_allowed": ai_allowed,
            "allow_remote_ai": bool(CONFIG["security"].get("allow_remote_ai", False)),
            "required_ai_network": CONFIG["security"]["ai_allowed_cidrs"],
            "ducklake_services_allowed": True
        },
        "storage": {
            "ducklake_dir": lake_dir(ducklake_engine.silver_dir),
            "ducklake_silver_dir": lake_dir(ducklake_engine.silver_dir),
            "ducklake_gold_dir": lake_dir(ducklake_engine.gold_dir),
            "warehouse_dir": str(ducklake_engine.warehouse_dir),
            "models_dir": CONFIG["storage"]["models_dir"]
        },
        "system_prompt": system_prompt,
        "active_catalog": {
            "ducklake_parquet_tables": parquet_tables,
            "warehouse_raw_files": warehouse_files
        },
        "tools": tools,
        "rest_api_guide": rest_api_guide
    }

def generate_openapi_spec() -> Dict[str, Any]:
    """Generates OpenAPI 3.0.3 documentation specification for the server."""
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "DuckLakeHouse API",
            "version": "1.2.0",
            "description": "RESTful Analytical DuckLake (Parquet + DuckDB), raw file Warehouse, and local ONNX GenAI inference engine."
        },
        "paths": {
            "/ducklake/tables/{table_name}": {
                "get": {
                    "summary": "Read table schema and preview records",
                    "parameters": [
                        {"name": "table_name", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 50}},
                        {"name": "offset", "in": "query", "schema": {"type": "integer", "default": 0}},
                        {"name": "columns", "in": "query", "schema": {"type": "string"}}
                    ],
                    "responses": {
                        "200": {"description": "Table details and preview rows, or Parquet binary stream"}
                    }
                },
                "put": {
                    "summary": "RESTful Create or Replace DuckLake Table",
                    "description": "Idempotently creates or replaces the table. Accepts raw CSV/TSV/JSON/Parquet body, JSON records array, or multipart upload.",
                    "parameters": [
                        {"name": "table_name", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {"schema": {"type": "array", "items": {"type": "object"}}},
                            "text/csv": {"schema": {"type": "string"}},
                            "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"file": {"type": "string", "format": "binary"}}
                                }
                            }
                        }
                    },
                    "responses": {
                        "200": {"description": "Table replaced successfully"},
                        "201": {"description": "Table created successfully"}
                    }
                },
                "patch": {
                    "summary": "RESTful Append rows to existing DuckLake Table",
                    "description": "Appends new rows to an existing Parquet table matching schema by column names.",
                    "parameters": [
                        {"name": "table_name", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {"schema": {"type": "array", "items": {"type": "object"}}},
                            "text/csv": {"schema": {"type": "string"}}
                        }
                    },
                    "responses": {
                        "200": {"description": "Rows appended successfully"}
                    }
                },
                "delete": {
                    "summary": "RESTful Delete DuckLake Table",
                    "description": "Deletes the underlying Parquet file, drops the DuckDB view, and cleans up catalog metadata.",
                    "parameters": [
                        {"name": "table_name", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {
                        "200": {"description": "Table deleted successfully"},
                        "404": {"description": "Table not found"}
                    }
                }
            },
            "/ducklake/tables/{table_name}/download": {
                "get": {
                    "summary": "Download raw Parquet file",
                    "parameters": [{"name": "table_name", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "Parquet binary attachment"}}
                }
            },
            "/warehouse/files": {
                "get": {
                    "summary": "List all Warehouse raw files",
                    "responses": {"200": {"description": "List of files with size and format"}}
                }
            },
            "/warehouse/files/{filename}": {
                "get": {
                    "summary": "Download or preview raw warehouse file",
                    "parameters": [
                        {"name": "filename", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "preview", "in": "query", "schema": {"type": "boolean", "default": False}},
                        {"name": "max_lines", "in": "query", "schema": {"type": "integer", "default": 100}}
                    ],
                    "responses": {"200": {"description": "Raw file stream or JSON preview lines"}}
                },
                "put": {
                    "summary": "RESTful Create or Replace Raw File in Warehouse",
                    "description": "Idempotently saves raw file at specified path. Accepts raw binary/text stream or multipart upload.",
                    "parameters": [
                        {"name": "filename", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
                            "text/plain": {"schema": {"type": "string"}},
                            "multipart/form-data": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"file": {"type": "string", "format": "binary"}}
                                }
                            }
                        }
                    },
                    "responses": {
                        "200": {"description": "File replaced"},
                        "201": {"description": "File created"}
                    }
                },
                "delete": {
                    "summary": "RESTful Delete Raw File from Warehouse",
                    "parameters": [
                        {"name": "filename", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {
                        "200": {"description": "File deleted successfully"},
                        "404": {"description": "File not found"}
                    }
                }
            },
            "/ducklake/query": {
                "post": {
                    "summary": "Command: Execute analytical SQL query",
                    "description": "Runs DuckDB query across Parquet lake tables and Warehouse datasets.",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "query": {"type": "string"},
                                        "params": {"type": "array", "items": {}},
                                        "project_id": {"type": "string"},
                                        "tier": {"type": "string", "enum": ["silver", "gold"]},
                                        "max_rows": {"type": "integer", "minimum": 1}
                                    },
                                    "required": ["query"]
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "Query results"}}
                }
            },
            "/ducklake/convert": {
                "post": {
                    "summary": "Command: Convert raw warehouse dataset to Parquet table",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "source_file": {"type": "string"},
                                        "table_name": {"type": "string"}
                                    },
                                    "required": ["source_file"]
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "File converted to Parquet"}}
                }
            },
            "/ducklake/sync": {
                "post": {
                    "summary": "Command: Rescan storage and sync PostgreSQL metadata",
                    "responses": {"200": {"description": "Synchronization summary"}}
                }
            },
            "/ducklake/scan": {
                "get": {
                    "summary": "State and result of the last Warehouse scan",
                    "responses": {"200": {"description": "Scan status"}}
                },
                "post": {
                    "summary": "Command: Start a Warehouse scan in the background ({\"full\": true} checks every row again)",
                    "responses": {"202": {"description": "Scan status; `started` is false if one was already running"}}
                }
            },
            "/v1/models": {
                "get": {
                    "summary": "List AI models (OpenAI format, Restricted to 10.0.2.0/24)",
                    "responses": {"200": {"description": "List of available models"}}
                }
            },
            "/v1/chat/completions": {
                "post": {
                    "summary": "Command: OpenAI-compatible chat completions (Restricted to 10.0.2.0/24)",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "model": {"type": "string"},
                                        "messages": {"type": "array", "items": {"type": "object"}},
                                        "stream": {"type": "boolean"},
                                        "temperature": {"type": "number"}
                                    },
                                    "required": ["model", "messages"]
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "Chat completion response"}}
                }
            },
            **{path: {
                "post": {
                    "summary": f"Command: {style}-compatible text embeddings (Restricted to 10.0.2.0/24)",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "model": {"type": "string"},
                                        "input": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                                        "dimensions": {"type": "integer"}
                                    },
                                    "required": ["model", "input"]
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "A vector for each text"}}
                }
            } for path, style in (("/v1/embeddings", "OpenAI"), ("/api/embed", "Ollama"))},
            "/status": {
                "get": {
                    "summary": "Service status, health, and network authorization",
                    "responses": {"200": {"description": "Service status"}}
                }
            },
            "/manifest": {
                "get": {
                    "summary": "Service discovery manifest and LLM agent function tools",
                    "responses": {"200": {"description": "Full manifest, active catalog, and tool schemas"}}
                }
            },
            "/projects": {
                "get": {
                    "summary": "List all project partitions with DuckLake and Warehouse storage stats",
                    "responses": {"200": {"description": "List of projects"}}
                },
                "post": {
                    "summary": "Create a new project partition",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "project_id": {"type": "string"},
                                        "description": {"type": "string"}
                                    },
                                    "required": ["project_id"]
                                }
                            }
                        }
                    },
                    "responses": {"201": {"description": "Project created"}}
                }
            },
            "/projects/setup": {
                "post": {
                    "summary": "Create a project with a database, API key and .env lines (administrators)",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {
                            "type": "object",
                            "properties": {
                                "project_id": {"type": "string"},
                                "display_name": {"type": "string"},
                                "description": {"type": "string"},
                                "ducklake": {"type": "boolean"},
                                "warehouse": {"type": "boolean"},
                                "postgres": {"oneOf": [
                                    {"type": "boolean"},
                                    {"type": "object", "properties": {"pgvector": {"type": "boolean"}}},
                                ]},
                                "api_key": {"type": "boolean"}
                            },
                            "required": ["project_id"]
                        }}}
                    },
                    "responses": {
                        "201": {"description": "Project created. 'env' holds its secrets, which are not shown again"},
                        "409": {"description": "The database, account or API key exists already. Nothing was changed"}
                    }
                }
            },
            "/projects/{project_id}": {
                "get": {
                    "summary": "Get details, tables, and files for a specific project partition",
                    "parameters": [{"name": "project_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "Project partition details"}}
                },
                "delete": {
                    "summary": "Delete a project partition",
                    "parameters": [{"name": "project_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "Project partition deleted"}}
                }
            },
            "/projects/{project_id}/tables/{table_name}": {
                "put": {
                    "summary": "Create or replace Parquet table inside project partition",
                    "parameters": [
                        {"name": "project_id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "table_name", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {"200": {"description": "Table replaced"}, "201": {"description": "Table created"}}
                },
                "patch": {
                    "summary": "Append rows to table inside project partition",
                    "parameters": [
                        {"name": "project_id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "table_name", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {"200": {"description": "Rows appended"}}
                }
            },
            "/projects/{project_id}/files": {
                "post": {
                    "summary": "Upload many raw files as an uncompressed tar",
                    "parameters": [{"name": "project_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "requestBody": {"content": {"application/x-tar": {"schema": {"type": "string", "format": "binary"}}}},
                    "responses": {"200": {"description": "Size and SHA-256 of each stored file, and any rejected names"}}
                }
            },
            "/projects/{project_id}/files/{filename}": {
                "put": {
                    "summary": "Upload or replace raw file inside project warehouse",
                    "parameters": [
                        {"name": "project_id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "filename", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {"200": {"description": "File replaced"}, "201": {"description": "File created"}}
                },
                "delete": {
                    "summary": "Delete raw file from project warehouse",
                    "parameters": [
                        {"name": "project_id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "filename", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {"200": {"description": "File deleted"}}
                }
            },
            "/services/adminer": {
                "get": {
                    "summary": "Get status of Adminer DB management web service",
                    "responses": {"200": {"description": "Adminer service status"}}
                },
                "post": {
                    "summary": "Control Adminer service state (toggle/start/stop)",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"action": {"type": "string", "enum": ["toggle", "start", "stop"]}}
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "Action executed"}}
                }
            },
            "/services/ai": {
                "get": {
                    "summary": "Get status of local AI inference runtime",
                    "responses": {"200": {"description": "AI service runtime status and loaded model memory"}}
                },
                "post": {
                    "summary": "Control AI service state (toggle/start/stop, unloads ONNX models to reclaim RAM)",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"action": {"type": "string", "enum": ["toggle", "start", "stop"]}}
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "Action executed"}}
                }
            },
            "/services/remote-ai": {
                "get": {
                    "summary": "Get remote AI access toggle status",
                    "responses": {"200": {"description": "Remote AI access state"}}
                },
                "post": {
                    "summary": "Toggle or set remote AI access policy (allow_remote_ai)",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"action": {"type": "string", "enum": ["toggle", "enable", "disable"]}}
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "Action executed"}}
                }
            },
            "/config": {
                "get": {
                    "summary": "Get active server configuration",
                    "responses": {"200": {"description": "Server configuration"}}
                },
                "patch": {
                    "summary": "Update server configuration dynamically",
                    "responses": {"200": {"description": "Configuration updated"}}
                }
            },
            "/certs/status": {
                "get": {
                    "summary": "Inspect TLS certificate metadata, lab service routes, and distribution audit logs",
                    "responses": {"200": {"description": "Certificate status and active tokens"}}
                }
            },
            "/certs/generate": {
                "post": {
                    "summary": "Generate or renew wildcard/service TLS certificates via acme.sh and reload Caddy",
                    "responses": {"200": {"description": "Certificate issued or verified"}}
                }
            },
            "/certs/tokens": {
                "post": {
                    "summary": "Create a short-lived one-time SSL key distribution token (optionally AES-256 encrypted)",
                    "responses": {"200": {"description": "One-time token created"}}
                }
            },
            "/certs/bundle/{token}": {
                "get": {
                    "summary": "Download SSL cert+key bundle using a one-time token (CIDR-gated)",
                    "responses": {"200": {"description": "TAR.GZ or AES-256 encrypted SSL bundle"}}
                }
            },
            "/certs/pull": {
                "get": {
                    "summary": "Automated node pull of SSL cert+key bundle (CIDR-gated + Bearer CERT_DISTRIBUTION_TOKEN)",
                    "responses": {"200": {"description": "SSL bundle or JSON PEM payload"}}
                }
            },
            "/local-ca/status": {
                "get": {"summary": "Inspect internal Local Root CA and issued certificates", "responses": {"200": {"description": "Local CA status"}}}
            },
            "/local-ca/init": {
                "post": {"summary": "Initialize or recreate the internal Local Root CA", "responses": {"200": {"description": "Local CA initialized"}}}
            },
            "/local-ca/certs": {
                "get": {"summary": "List certificates issued by the Local CA", "responses": {"200": {"description": "Issued certificates"}}},
                "post": {"summary": "Issue a Postgres, App Auth, Browser .p12, or internal server cert", "responses": {"200": {"description": "Certificate issued"}}}
            },
            "/local-ca/install.sh": {
                "get": {"summary": "Self-contained bash installer for `curl <url> | bash` client trust/key setup", "responses": {"200": {"description": "Shell script"}}}
            },
            "/ducklake_client.py": {
                "get": {
                    "summary": "Download standalone Python Client SDK module",
                    "responses": {"200": {"description": "Python SDK script attachment"}}
                }
            },
            "/ducklake/flush": {
                "post": {
                    "summary": "Flush inlined small-record buffers into persistent Parquet storage",
                    "responses": {"200": {"description": "Flush status and rows transferred"}}
                }
            },
            "/ducklake/compact": {
                "post": {
                    "summary": "Compact small adjacent Parquet lake files into optimized single Parquet file",
                    "responses": {"200": {"description": "Compaction status and snapshot ID"}}
                }
            },
            "/ducklake/cleanup": {
                "post": {
                    "summary": "Physically delete orphaned and temporary storage files",
                    "responses": {"200": {"description": "Cleanup summary"}}
                }
            },
            "/ducklake/snapshots": {
                "get": {
                    "summary": "Get catalog snapshot transaction history (FROM snapshots())",
                    "responses": {"200": {"description": "Snapshot list"}}
                }
            },
            "/ducklake/options": {
                "get": {
                    "summary": "List DuckLake tuning configuration options",
                    "responses": {"200": {"description": "DuckLake options"}}
                },
                "post": {
                    "summary": "Set DuckLake tuning option",
                    "responses": {"200": {"description": "Option updated"}}
                }
            }
        }
    }

@app.route("/manifest", methods=["GET"])
@app.route("/service-manifest", methods=["GET"])
@app.route("/ducklake/manifest", methods=["GET"])
def service_manifest():
    """Machine-readable manifest, dynamic catalog, and OpenAI tool definitions for local LLMs."""
    client_ip = get_client_ip()
    manifest_data = generate_service_manifest(client_ip)
    return jsonify(manifest_data)

@app.route("/openapi.json", methods=["GET"])
def openapi_spec():
    """OpenAPI 3.0.3 specification for the DuckLakeHouse server."""
    return jsonify(generate_openapi_spec())

# ==============================================================================
# Initialization & CLI Entry Point
# ==============================================================================
def main():
    parser = argparse.ArgumentParser(description="DuckLakeHouse server")
    parser.add_argument("--config", type=str, default="server.yaml", help="Path to server.yaml")
    parser.add_argument("--host", type=str, default=None, help="Server host binding")
    parser.add_argument("--port", type=int, default=None, help="Server port binding")
    args = parser.parse_args()

    # Initialize PostgreSQL metadata schemas
    init_postgres_metadata(CONFIG)
    ai_engine.sync_models()

    host = args.host or CONFIG["server"].get("host", "0.0.0.0")
    port = args.port or CONFIG["server"].get("port", 5000)
    debug = CONFIG["server"].get("debug", False)

    logger.info("=" * 60)
    logger.info(f"DuckLakeHouse starting on http://{host}:{port}")
    logger.info(f"DuckLake Silver Dir : {ducklake_engine.silver_dir}")
    logger.info(f"DuckLake Gold Dir   : {ducklake_engine.gold_dir}")
    logger.info(f"Bronze Warehouse    : {ducklake_engine.warehouse_dir}")
    logger.info(f"AI Allowed Networks : {CONFIG['security']['ai_allowed_cidrs']}")
    logger.info("=" * 60)

    app.run(host=host, port=port, debug=debug)

if __name__ == "__main__":
    main()
