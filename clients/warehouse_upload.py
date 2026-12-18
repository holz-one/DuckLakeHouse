#!/usr/bin/env python3
"""
Uploads files and folders to a DuckLakeHouse Warehouse. Works on Linux, and in Termux on Android.

    warehouse-upload setup                       asks for the server's address and an API key
    warehouse-upload film.mkv photos/            into the Personal project
    warehouse-upload --project Films film.mkv    into a project, which is made if it is new
    warehouse-upload --project Films --to 2026 film.mkv     into a folder of the project
    warehouse-upload --path default/films film.mkv          into any folder of the Warehouse

Files of any size work. Files that are already there are skipped, and an upload that was cut off goes on
where it stopped: just run the same command again. Needs only Python 3.8 or newer.
"""

import argparse
import getpass
import hashlib
import http.client
import ipaddress
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlsplit

CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "warehouse-upload.json"
GIVE_UP_AFTER = 600  # seconds without any progress


class Failed(Exception):
    """With a message for the user. `status` is the HTTP status, or None without an answer."""

    def __init__(self, message, status=None, answer=None):
        super().__init__(message)
        self.status, self.answer = status, answer or {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # the key must only go to the address that was entered


_open = urllib.request.build_opener(_NoRedirect).open


def check_server(address):
    address = address.strip().rstrip("/")
    if "://" not in address:
        address = "https://" + address
    parts = urlsplit(address)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.path or parts.query:
        raise Failed("Enter an address such as https://ducklake.lab.example.com or http://10.0.2.1:5000")
    if parts.scheme == "http":  # anyone on the way could read the key
        try:
            found = {info[4][0].split("%")[0] for info in socket.getaddrinfo(parts.hostname, None)}
        except OSError:
            raise Failed(f"No address was found for {parts.hostname}")
        if not all(ipaddress.ip_address(ip).is_private for ip in found):
            raise Failed("Use https:// for a server outside your own network")
    return address


def request(url, method="GET", body=None, headers=None, timeout=60):
    """The JSON answer to one request."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with _open(req, timeout=timeout) as res:
            status, text = res.status, res.read()
    except urllib.error.HTTPError as e:
        status, text = e.code, e.read()
    except (OSError, http.client.HTTPException) as e:
        raise Failed(f"The server can't be reached: {getattr(e, 'reason', None) or e or type(e).__name__}")
    try:
        answer = json.loads(text)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise Failed(f"The server's answer was not understood (HTTP {status})", status)
    if status >= 300 or answer.get("status") == "error":
        raise Failed(str(answer.get("error") or f"HTTP {status}"), status, answer)
    return answer


def passing(error):
    """Whether it may work a little later. 409 means that the upload stands elsewhere, so it is asked again."""
    return error.status in (None, 408, 409, 429, 500, 502, 503, 504)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000


class Uploader:
    def __init__(self, server, key, store=None, if_exists="skip", verify=False, quiet=False):
        self.server, self.store, self.if_exists, self.verify, self.quiet = server, store, if_exists, verify, quiet
        self.headers = {"Content-Type": "application/json"}
        if key:
            self.headers["Authorization"] = f"Bearer {key}"

    def call(self, path, body):
        return request(self.server + path, "POST", json.dumps(body).encode(), self.headers, timeout=600)

    def show(self, text, end="\r"):
        if not self.quiet and (sys.stderr.isatty() or end == "\n"):
            print(f"\033[K{text}" if sys.stderr.isatty() else text, end=end, file=sys.stderr, flush=True)

    def upload(self, path, target):
        """'uploaded', 'skipped' or 'different', with the path on the server."""
        last_progress, wait = time.monotonic(), 1
        best = -1

        def again(error):
            nonlocal wait
            if not passing(error) or time.monotonic() - last_progress > GIVE_UP_AFTER:
                raise error
            self.show(f"{path}: {error}. Trying again…")
            time.sleep(wait)
            wait = min(wait * 2, 30)

        while True:
            st = os.stat(path)
            try:
                job = self.call("/warehouse/uploads", {"path": target, "size": st.st_size, "modified": st.st_mtime,
                                                       "store": self.store, "if_exists": self.if_exists})
            except Failed as e:
                again(e)
                continue
            if job["state"] == "exists":
                return ("skipped" if job["same"] else "different"), job["path"]
            url, offset, size = urljoin(self.server, job["url"]), job["offset"], job["size"]
            try:
                with open(path, "rb") as f:
                    started, first = time.monotonic(), offset
                    while offset < size:
                        f.seek(offset)
                        part = f.read(min(job["part_size"], size - offset))
                        if not part:
                            raise Failed("The file became shorter during the upload", 400)
                        # The address is signed, so the key stays out of this request
                        offset = request(url, "PATCH", part, {"Content-Type": "application/octet-stream", "Upload-Offset": str(offset)},
                                         timeout=120)["offset"]
                        if offset > best:
                            best, last_progress, wait = offset, time.monotonic(), 1
                        speed = (offset - first) / max(time.monotonic() - started, 0.001)
                        self.show(f"{path}: {offset * 100 // size}% of {human(size)}, {human(speed)}/s")
                    now = os.stat(path)
                    if (now.st_size, now.st_mtime) != (st.st_size, st.st_mtime):
                        raise Failed("The file changed during the upload. Run the command again.", 400)
                    body = {"store": job["store"]}
                    if self.verify:
                        self.show(f"{path}: checking…")
                        f.seek(0)
                        digest = hashlib.sha256()
                        for block in iter(lambda: f.read(1 << 20), b""):
                            digest.update(block)
                        body["sha256"] = digest.hexdigest()
                done = self.call(f"/warehouse/uploads/{job['id']}/finish", body)
                return "uploaded", done["path"]
            except Failed as e:
                if e.status not in (403, 404):  # an address that has run out, or an answer that got lost: start() knows
                    again(e)
                elif time.monotonic() - last_progress > GIVE_UP_AFTER:
                    raise
                else:
                    time.sleep(1)


def find_files(sources, folder):
    """(local path, path on the server). A folder keeps its name; hidden files and links are left out."""
    found = []
    for source in sources:
        source = Path(source)
        if source.is_file():
            found.append((source, f"{folder}/{source.name}"))
        elif source.is_dir():
            root = source.resolve()
            for where, folders, names in os.walk(root):
                folders[:] = sorted(d for d in folders if not d.startswith("."))
                for name in sorted(names):
                    path = Path(where) / name
                    if not name.startswith(".") and path.is_file() and not path.is_symlink():
                        found.append((path, f"{folder}/{root.name}/{path.relative_to(root).as_posix()}"))
        else:
            raise Failed(f"{source} does not exist")
    return found


def setup():
    server = check_server(input("Server address (such as https://ducklake.lab.example.com): "))
    print("Make an API key in the console, under Settings, with 'Warehouse files only'.")
    key = getpass.getpass("API key: ").strip()
    request(server + "/warehouse/sources", headers={"Authorization": f"Bearer {key}"} if key else {})
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
        json.dump({"server": server, "api_key": key}, f)
    os.replace(tmp, CONFIG)
    print(f"Connected. The settings are in {CONFIG}")


def project_folder(uploader, name):
    """The folder of a project, by its name or id. Asking for one that isn't there makes it."""
    answer = uploader.call("/warehouse/projects", {"name": name})
    project = answer["project"]
    if answer.get("created"):
        uploader.show(f"Made the project {project['name']}", "\n")
    if not project.get("folder"):
        raise Failed(f"Files can't be uploaded to the project {project['name']}. Use --path for a folder of your own.")
    return project["folder"]


def main(argv=None):
    parser = argparse.ArgumentParser(prog="warehouse-upload", description="Uploads files and folders to a DuckLakeHouse Warehouse.",
                                     epilog="First run: warehouse-upload setup")
    parser.add_argument("files", nargs="+", metavar="FILE", help="files and folders, or 'setup'")
    parser.add_argument("--project", default="Personal", help="project, by its name; a new one is made (default: %(default)s)")
    parser.add_argument("--to", default="", metavar="FOLDER", help="folder in the project")
    parser.add_argument("--path", metavar="FOLDER", help="any folder in the Warehouse instead, such as default/films")
    parser.add_argument("--store", help="Warehouse store (default: the server chooses)")
    parser.add_argument("--if-exists", choices=["skip", "replace", "rename"], default="skip",
                        help="for a file with the same name but another size or time (default: skip)")
    parser.add_argument("--verify", action="store_true", help="also compare checksums after each upload")
    parser.add_argument("--quiet", action="store_true", help="only show problems")
    args = parser.parse_args(argv)
    try:
        if args.files == ["setup"]:
            setup()
            return 0
        try:
            config = json.loads(CONFIG.read_text())
        except FileNotFoundError:
            config = {}
        server = os.environ.get("WAREHOUSE_URL") or config.get("server")
        # A key is never sent to another server than its own
        key = os.environ.get("WAREHOUSE_KEY") or (config.get("api_key") if server == config.get("server") else None)
        if not server:
            raise Failed("Run this first: warehouse-upload setup")
        uploader = Uploader(check_server(server), key, args.store, args.if_exists, args.verify, args.quiet)
        if args.path:
            folder = args.path.strip("/")
        else:
            folder = project_folder(uploader, args.project)
            inside = "/".join(p for p in args.to.split("/") if p.strip())
            folder = f"{folder}/{inside}" if inside else folder
        files = find_files(args.files, folder)
    except (Failed, EOFError) as e:
        print(e or "Stopped", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130

    count, problems = {"uploaded": 0, "skipped": 0}, 0
    for path, target in files:
        try:
            result, where = uploader.upload(path, target)
            if result == "different":
                problems += 1
                print(f"{path}: not uploaded, because there is another file {where}. Use --if-exists replace or rename.", file=sys.stderr)
                continue
            count[result] += 1
            if result == "uploaded":
                uploader.show(f"{path} -> {where}", "\n")
        except KeyboardInterrupt:
            print("\nStopped. Run the same command again to go on.", file=sys.stderr)
            return 130
        except (Failed, OSError) as e:
            problems += 1
            print(f"{path}: {e}", file=sys.stderr)
            if isinstance(e, Failed) and e.status in (None, 401, 507):  # the others would fail too
                break
    uploader.show(f"{count['uploaded']} uploaded, {count['skipped']} already there" + (f", {problems} with problems" if problems else ""), "\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
