#!/usr/bin/env python3
"""
Warehouse file server.

Sends raw files, such as audio and video, over HTTP GET on a port of its own, so that long downloads
and streams never take the threads of the lake server. It also takes the parts of uploads (uploads.py).
Anything else is changed through the lake server. Addresses are the same as there: /warehouse/files/<path>?store=<id>

    gunicorn --worker-class gthread --threads 32 --bind 0.0.0.0:5001 warehouse_server:app
"""

import logging
import mimetypes
import os
import threading
from pathlib import Path

import yaml
from flask import Flask, g, jsonify, render_template_string, request, send_file

import file_links
import server_config
import uploads
from DuckLake import normalize_storage_config, parse_warehouse_rel_path, resolve_safe_path, store_online, store_root

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s")
logger = logging.getLogger("warehouse")

for _ext, _type in {
    ".mkv": "video/x-matroska", ".webm": "video/webm", ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".avi": "video/x-msvideo", ".ts": "video/mp2t", ".m4a": "audio/mp4", ".aac": "audio/aac", ".flac": "audio/flac",
    ".ogg": "audio/ogg", ".opus": "audio/ogg", ".mka": "audio/x-matroska", ".wav": "audio/wav",
}.items():
    mimetypes.add_type(_ext, _type)

server_config.load_dotenv_file()

app = Flask(__name__, static_folder=None)
_lock = threading.Lock()
_loaded = {"version": None, "config": None, "stores": []}


def settings():
    """(settings, stores). Read again when server.yaml changes, so that access rules apply here at once too."""
    path = Path(os.getenv("SERVER_CONFIG") or server_config.BASE_DIR / "server.yaml")
    try:
        stat = path.stat()
        version = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
    except FileNotFoundError:
        version = _loaded["version"] or "none"  # if it disappears, the rules it set stay in force
    with _lock:
        if version != _loaded["version"]:
            try:
                if version != "none" and not isinstance(yaml.safe_load(path.read_text(encoding="utf-8")), dict):
                    raise ValueError("it holds no settings")
                config = server_config.load_server_config(path)
                _loaded.update(version=version, config=config, stores=normalize_storage_config(config)[0])
            except Exception as e:
                if _loaded["config"] is None:
                    raise
                logger.error(f"Keeping the earlier settings, because {path} can't be read: {e}")
        return _loaded["config"], _loaded["stores"]


def _deny(message: str, code: int):
    return jsonify({"status": "error", "error": message}), code


def check_access(config, filename: str):
    """A signed link for this very file, an API key, or an admin session. Returns an error response or None."""
    g.projects = None
    signature = request.args.get("signature")
    if signature is not None:
        if file_links.link_is_valid(config, request.args.get("store"), filename, request.args.get("expires"), signature):
            return None
        return _deny("This link is not valid, or no longer.", 403)
    ip = server_config.client_ip(config)
    key = server_config.presented_api_key()
    if key:
        if not server_config.is_https(config) and not server_config.ip_in_cidrs(ip, config["security"].get("admin_cidrs", [])):
            return _deny("Use the server's https:// address to send an API key from this network.", 403)
        client = server_config.auth_store(config).check_api_key(key, ip)
        if client:
            g.projects = client["projects"]  # None = all of them
            return None
        logger.warning(f"Rejected unknown API key from {ip}")
        return _deny("This API key is not valid here. It may have been revoked, or be limited to another network.", 401)
    if not config.get("auth", {}).get("require_api_key", False):
        return None
    if server_config.auth_store(config).session_email(request.cookies.get(server_config.SESSION_COOKIE)):
        return None
    return _deny("Send an API key (Authorization: Bearer dlh_...), or use a signed link from POST /warehouse/links.", 401)


@app.after_request
def add_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.path.startswith("/warehouse/uploads/"):
        # The upload page is on the lake server's address. Only the signature in the address counts here.
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, PATCH"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Upload-Offset"
        response.headers["Access-Control-Max-Age"] = "7200"
        response.headers["Cache-Control"] = "no-store"
        return response
    origin, allowed = request.headers.get("Origin"), _loaded["config"]["server"].get("cors_origins") or []
    if origin and _loaded["config"]["server"].get("cors_enabled", True) and ("*" in allowed or origin in allowed):
        response.headers["Access-Control-Allow-Origin"] = "*" if "*" in allowed else origin
        response.headers["Access-Control-Allow-Headers"] = "Authorization, X-API-Key, Range"
        response.headers["Access-Control-Expose-Headers"] = "Content-Range, Content-Length, Accept-Ranges"
        response.vary.add("Origin")
    return response


# For a browser that opens this server's address: it only serves files, and the console is elsewhere
_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>DuckLakeHouse Warehouse</title><link rel="icon" href="data:,">
<style>
 body { background: #0d1117; color: #c9d1d9; font: 16px/1.5 system-ui, sans-serif; max-width: 560px; margin: 8vh auto; padding: 0 16px; }
 h1 { color: #f0f6fc; font-size: 1.4rem; } a.button { display: inline-block; margin: 12px 0; padding: 12px 18px; border-radius: 8px;
 background: #238636; color: #fff; text-decoration: none; font-weight: 600; } ul { padding-left: 1.2em; } .off { color: #f85149; }
 .note { color: #9da7b3; font-size: .9rem; } code { color: #e6edf3; }
</style></head><body>
<h1>📦 DuckLakeHouse Warehouse</h1>
<p>This is the Warehouse file server. It sends files, plays audio and video, and takes uploads, for the console
and for apps. It has no pages of its own.</p>
{% if console %}<a class="button" href="{{ console }}/#warehouse">Browse the Warehouse in the console</a>
{% else %}<p class="note">To link to the console here, set <code>server.console_url</code> in <code>server.yaml</code>,
such as <code>https://ducklake.lab.example.com</code>.</p>{% endif %}
<p>Stores:</p><ul>{% for id, online in stores.items() %}<li>{{ id }}{% if not online %} <span class="off">offline</span>{% endif %}</li>{% endfor %}</ul>
</body></html>"""


@app.route("/", methods=["GET"])
def health():
    config, stores = settings()
    status = {s["id"]: store_online(s) for s in stores}
    if request.accept_mimetypes.best_match(["application/json", "text/html"]) == "text/html":
        console = str(config["server"].get("console_url") or "").rstrip("/")
        response = app.make_response(render_template_string(_PAGE, stores=status,
                                                            console=console if console.startswith(("https://", "http://")) else ""))
        response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
        response.headers["Cache-Control"] = "no-store"
        return response
    return jsonify({"service": "DuckLakeHouse Warehouse", "status": "online", "stores": status})


uploads.add_routes(app, settings)


@app.route("/warehouse/files/<path:filename>", methods=["GET"])  # Flask adds HEAD and OPTIONS
def warehouse_file(filename):
    """One file, whole or in part (Range). Audio, video and pictures play in the browser unless ?download=1."""
    config, stores = settings()
    denied = check_access(config, filename)
    if denied:
        return denied
    wanted = request.args.get("store")
    if wanted and wanted not in {s["id"] for s in stores}:
        return _deny(f"Unknown Warehouse store '{wanted}'.", 404)
    offline = []
    for store in stores:
        if wanted and store["id"] != wanted:
            continue
        if not store_online(store):
            offline.append(store["id"])
            continue
        path = resolve_safe_path(store_root(store), filename)
        # Hidden files are the server's own, such as unfinished uploads
        if path and path.is_file() and not any(p.startswith(".") for p in path.relative_to(store_root(store)).parts):
            # For a key limited to some projects, a file of another one isn't there
            root = store_root(store)
            if g.projects is None or parse_warehouse_rel_path(path.relative_to(root), root)[1] in g.projects:
                break
    else:
        hint = f" It may be in a store that is offline: {', '.join(offline)}." if offline else ""
        return _deny(f"File '{filename}' not found.{hint}", 503 if wanted and offline else 404)

    kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    # Anything else could carry scripts that would run with this server's address. PDFs are shown by the
    # browser's own viewer, whose scripts can't reach the page; this address has no sign-in cookie anyway.
    playable = kind.startswith(("audio/", "video/", "image/")) and "svg" not in kind and "xml" not in kind
    inline = (playable or kind == "application/pdf") and request.args.get("download") not in ("1", "true")
    return send_file(path.resolve(), mimetype=kind, as_attachment=not inline, download_name=path.name, conditional=True, max_age=0)


if __name__ == "__main__":
    _config, _ = settings()
    app.run(host=_config["server"]["host"], port=_config["server"]["warehouse_port"], threaded=True)
