"""Finds .rkllm models on Hugging Face and downloads them."""
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import requests

log = logging.getLogger("aisrv")
HF = "https://huggingface.co"
COMPANIONS = {"tokenizer_config.json", "chat_template.jinja"}
REPO_ID = re.compile(r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9][\w.-]*")
MARKER = ".hf-source.json"
TIMEOUT = (30, 60)  # to connect, and between two pieces of a file
MAX_ACTIVE = 2
ACTIVE = ("downloading", "verifying", "cancelling")


class HubError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _client(token):
    # requests drops the Authorization header when redirected to another host, such as the one with the files
    session = requests.Session()
    session.trust_env = False  # or a ~/.netrc would replace the token
    session.headers["User-Agent"] = "DuckLakeHouse"
    if token:
        session.headers["Authorization"] = f"Bearer {token}"
    return session


def _check(status, repo):
    if status in (401, 403, 404):
        raise HubError(f"Cannot open '{repo}'. Check the name; if it is private or gated, set a Hugging Face "
                       "token that has access and accept the model's terms on its page.", 404)
    if status == 429:
        raise HubError("Hugging Face is rate-limiting this address. Try again later.", 429)
    if status >= 400:
        raise HubError(f"Hugging Face returned HTTP {status}.")


def _get_json(token, url, repo="", **params):
    try:
        with _client(token) as c:
            r = c.get(url, params=params, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise HubError(f"Could not reach Hugging Face: {type(e).__name__}") from None
    _check(r.status_code, repo)
    return r.json()


def whoami(token):
    """Return the account name, or raise HubError(status=401) for a bad token."""
    try:
        with _client(token) as c:
            r = c.get(f"{HF}/api/whoami-v2", timeout=TIMEOUT)
    except (requests.RequestException, UnicodeEncodeError) as e:
        raise HubError(f"Could not check the token: {type(e).__name__}") from None
    if r.status_code == 401:
        raise HubError("Hugging Face rejected that token.", 401)
    if r.status_code >= 400:
        raise HubError(f"Hugging Face returned HTTP {r.status_code}.")
    return r.json().get("name", "")


def search(token, query):
    found = _get_json(token, f"{HF}/api/models", search=f"rkllm {query}".strip(), limit=30, sort="downloads")
    return [{"id": m["id"], "downloads": m.get("downloads", 0)} for m in found]


def repo_files(token, repo):
    if not REPO_ID.fullmatch(repo):
        raise HubError("Repository must look like 'owner/name'.", 400)
    info = _get_json(token, f"{HF}/api/models/{repo}", repo, blobs="true")
    return {"revision": info["sha"], "files": [
        {"name": s["rfilename"], "size": s.get("size") or 0,
         "sha256": (s.get("lfs") or {}).get("sha256")} for s in info.get("siblings", [])]}


def wrong_chip(name):
    """True if the file name names a Rockchip chip other than the RK3588."""
    chips = re.findall(r"r[kv]\d{4}", name.lower())
    return bool(chips) and "rk3588" not in chips


class Cancelled(Exception):
    pass


class Downloads:
    def __init__(self, models_dir, on_done):
        self.models_dir, self.on_done = Path(models_dir), on_done
        self.jobs = {}
        self._lock = threading.Lock()

    def list(self):
        return [{k: v for k, v in j.items() if not k.startswith("_")} for j in self.jobs.values()]

    def cancel(self, job_id):
        job = self.jobs.get(job_id)
        if job and job["status"] in ACTIVE:
            job["_cancel"].set()
            job["status"] = "cancelling"
        return bool(job)

    def cancel_all(self):
        for j in self.jobs.values():
            j["_cancel"].set()

    def _folder(self, repo):
        """A folder for this repo that never belongs to someone else's files."""
        for name in (repo.split("/")[1], repo.replace("/", "--")):
            folder = self.models_dir / name
            if not folder.exists():
                return folder
            try:
                if json.loads((folder / MARKER).read_text())["repo"] == repo:
                    return folder
            except (OSError, ValueError, KeyError):
                pass
        raise HubError(f"{folder} already exists and was not created by this server.", 409)

    def start(self, token, repo, filename, encoder=None):
        """Download a .rkllm file and, for vision models, its .rknn image encoder."""
        info = repo_files(token, repo)
        by_name = {f["name"]: f for f in info["files"]}
        main = by_name.get(filename)
        if not main or not filename.lower().endswith(".rkllm"):
            raise HubError(f"'{filename}' is not a .rkllm file in {repo}.", 404)
        wanted = [main]
        if encoder:
            if encoder not in by_name or not encoder.lower().endswith(".rknn"):
                raise HubError(f"'{encoder}' is not a .rknn file in {repo}.", 404)
            wanted.insert(0, by_name[encoder])
        with self._lock:
            active = [j for j in self.jobs.values() if j["status"] in ACTIVE]
            if any(j["repo"] == repo and j["file"] == filename for j in active):
                raise HubError("That file is already downloading or being cancelled.", 409)
            if len(active) >= MAX_ACTIVE:
                raise HubError(f"Only {MAX_ACTIVE} downloads can run at once.", 429)
            folder = self._folder(repo)
            if encoder and any(f.name != PurePosixPath(encoder).name for f in folder.glob("*.rknn")):
                raise HubError(f"{folder} already has another image encoder. Remove it first.", 409)
            wanted = [f for f in wanted if not (folder / PurePosixPath(f["name"]).name).exists()]
            if not wanted:
                raise HubError(f"This is already in {folder}.", 409)
            size = sum(f["size"] for f in wanted)
            self.models_dir.mkdir(parents=True, exist_ok=True)
            free = shutil.disk_usage(self.models_dir).free
            if size + 1_000_000_000 > free:
                raise HubError(f"Not enough disk space: this needs {size / 1e9:.1f} GB "
                               f"and {free / 1e9:.1f} GB is free.", 507)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / MARKER).write_text(json.dumps({"repo": repo}))
            job = {"id": uuid.uuid4().hex[:12], "repo": repo, "file": filename, "status": "downloading",
                   "done": 0, "size": size, "error": None, "started": int(time.time()),
                   "_cancel": threading.Event(), "_base": 0}
            self.jobs[job["id"]] = job
        parent = PurePosixPath(filename).parent
        extras = [f for f in info["files"] if PurePosixPath(f["name"]).name in COMPANIONS
                  and PurePosixPath(f["name"]).parent in (parent, PurePosixPath("."))]
        # Files beside the model win over ones at the top of the repo.
        extras.sort(key=lambda f: PurePosixPath(f["name"]).parent == parent)
        threading.Thread(target=self._run, args=(job, token, info["revision"], wanted, extras, folder),
                         daemon=True).start()
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def _run(self, job, token, revision, wanted, extras, folder):
        try:
            with _client(token) as c:
                for f in extras:
                    self._fetch(c, job, revision, f, folder, track=False)
                for f in wanted:
                    self._fetch(c, job, revision, f, folder, track=True)
                    job["_base"] += f["size"]
            job["status"] = "done"
            log.info("downloaded %s from %s", job["file"], job["repo"])
            self.on_done()
        except Cancelled:
            job["status"] = "cancelled"
        except (HubError, OSError) as e:
            job["status"], job["error"] = "failed", str(e) or type(e).__name__
            log.warning("download of %s failed: %s", job["file"], job["error"])
        except Exception:
            job["status"], job["error"] = "failed", "Unexpected error; see the server log."
            log.exception("download of %s failed", job["file"])

    def _fetch(self, client, job, revision, f, folder, track):
        """Download one file, resuming a partial one, and check its hash."""
        if track and not job["_cancel"].is_set():
            job["status"] = "downloading"  # after verifying the previous file
        target = folder / PurePosixPath(f["name"]).name
        # The hash is in the name so a partial file never mixes two versions.
        part = folder / f"{target.name}.{(f['sha256'] or revision)[:12]}.part"
        url = f"{HF}/{job['repo']}/resolve/{revision}/{quote(f['name'])}"
        failures = 0
        while True:
            have = part.stat().st_size if part.exists() else 0
            if f["size"] and have >= f["size"]:
                break
            before = have
            try:
                with client.get(url, headers={"Range": f"bytes={have}-"} if have else {}, stream=True, timeout=TIMEOUT) as r:
                    if r.status_code >= 500:
                        raise requests.ConnectionError(f"HTTP {r.status_code}")
                    _check(r.status_code, job["repo"])
                    if r.status_code != 206:
                        have = 0  # the server ignored the range
                    with open(part, "ab" if have else "wb") as out:
                        for chunk in r.iter_content(1 << 16):
                            if job["_cancel"].is_set():
                                raise Cancelled
                            out.write(chunk)
                            have += len(chunk)
                            if track:
                                job["done"] = job["_base"] + have
                break
            except requests.RequestException:
                # Long downloads over Wi-Fi drop often: give up only when stuck.
                failures = 1 if have > before else failures + 1
                if failures > 8:
                    raise
                if job["_cancel"].wait(min(2 ** failures, 60)):
                    raise Cancelled from None
        if f["size"] and part.stat().st_size != f["size"]:
            raise HubError("The download is incomplete. Start it again to resume.")
        if f["sha256"]:
            if job["_cancel"].is_set():
                raise Cancelled
            if track:
                job["status"], job["done"] = "verifying", job["_base"] + f["size"]
            digest = hashlib.sha256()
            with open(part, "rb") as fh:
                while chunk := fh.read(1 << 22):
                    if job["_cancel"].is_set():
                        raise Cancelled
                    digest.update(chunk)
            if digest.hexdigest() != f["sha256"]:
                part.unlink()
                raise HubError("The downloaded file was corrupt, so it was deleted.")
        os.replace(part, target)
