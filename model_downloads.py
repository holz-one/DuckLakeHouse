"""Finding .rkllm models on Hugging Face and downloading them to models/rkllm, from the console's AI page. For administrators."""

import os
import tempfile
from pathlib import Path

from flask import jsonify, request

from ai_backends.rockchip import hub

ENDPOINTS = {"hub_status", "hub_token", "hub_search", "hub_files", "hub_download", "hub_download_cancel"}
# These use the token and the internet connection of the server, so even reading is for administrators
READ_ENDPOINTS = {"hub_status", "hub_search", "hub_files"}


def add_routes(app, config, on_done):
    def token_file():
        return Path(config()["storage"]["db_cache_dir"]) / "hf_token"

    def token():
        try:
            return token_file().read_text(encoding="utf-8").strip()
        except OSError:
            return os.environ.get("HF_TOKEN", "").strip()

    def save_token(value):
        path = token_file()
        if not value:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".hf_token-")  # only readable by this user
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(value)
        os.replace(temporary, path)

    downloads = hub.Downloads(Path(config()["storage"]["models_dir"]) / "rkllm", on_done)

    def route(path, **options):
        def add(f):
            def view(**args):
                try:
                    return jsonify({"status": "success", **f(**args)})
                except hub.HubError as e:
                    return jsonify({"status": "error", "error": str(e)}), e.status
            app.add_url_rule(path, f.__name__, view, **options)
            return f
        return add

    def body():
        value = request.get_json(silent=True)
        if not isinstance(value, dict):
            raise hub.HubError("The request must be a JSON object", 400)
        return value

    @route("/ai/hub")
    def hub_status():
        current = token()
        return {"token": f"…{current[-4:]}" if current else None, "downloads": downloads.list()}

    @route("/ai/hub/token", methods=["PUT"])
    def hub_token():
        value = body().get("token")
        if not isinstance(value, str):
            raise hub.HubError("'token' must be a text", 400)
        value = value.strip()
        message = f"Token saved for {hub.whoami(value)}." if value else "Token removed."  # only one that works is saved
        save_token(value)
        return {"message": message}

    @route("/ai/hub/search")
    def hub_search():
        return {"models": hub.search(token(), request.args.get("q", ""))}

    @route("/ai/hub/files")
    def hub_files():
        repo = request.args.get("repo", "")
        files = hub.repo_files(token(), repo)["files"]

        def listing(suffix):
            return [{"name": f["name"], "size": f["size"], "wrong_chip": hub.wrong_chip(f"{repo}/{f['name']}")}
                    for f in files if f["name"].lower().endswith(suffix)]
        return {"models": listing(".rkllm"), "encoders": listing(".rknn")}

    @route("/ai/hub/downloads", methods=["POST"])
    def hub_download():
        wanted = body()
        repo, file, encoder = wanted.get("repo"), wanted.get("file"), wanted.get("encoder")
        if not isinstance(repo, str) or not isinstance(file, str) or not isinstance(encoder, (str, type(None))):
            raise hub.HubError("'repo' and 'file' are required", 400)
        return {"download": downloads.start(token(), repo, file, encoder)}

    @route("/ai/hub/downloads/<job_id>", methods=["DELETE"])
    def hub_download_cancel(job_id):
        if not downloads.cancel(job_id):
            raise hub.HubError("There is no such download", 404)
        return {"message": "Cancelling."}

    return downloads
