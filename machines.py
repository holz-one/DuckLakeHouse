"""
The machines of the lab: servers and workers that this one reaches over SSH.

The list, the SSH key and the shared settings files are in <db_cache_dir>, readable only by the server's
account and apart from PostgreSQL, so SQL run through the lakehouse cannot reach them. The console can list
and check machines and send them the shared files. Running commands, choosing which files are shared,
rebooting and shutting down only work in a terminal: python machines.py --help
"""

import argparse
import base64
import difflib
import grp
import hashlib
import ipaddress
import logging
import os
import pwd
import re
import shlex
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("ducklake.machines")

ROLES = ("server", "worker")
MAX_FILE_BYTES = 1024 * 1024
HOSTS_FILE = "/etc/hosts"
HOSTS_BEGIN, HOSTS_END = "# BEGIN DuckLakeHouse machines", "# END DuckLakeHouse machines"

# Files that belong to one machine. A copy from another one can keep it from starting or lock you out.
OWN_FILES = re.compile(r"/etc/(passwd|shadow|group|gshadow|subuid|subgid)-?|/etc/(fstab|hostname|machine-id|crypttab|sudoers)"
                       r"|/etc/sudoers\.d/.*|/etc/ssh/ssh_host_.*|/etc/netplan/.*|/etc/network/.*|/etc/NetworkManager/.*"
                       r"|/(boot|dev|proc|sys|run)/.*|.*/\.ssh/.*|.*/\.env")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS machines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    user TEXT NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL DEFAULT 22,
    role TEXT NOT NULL,
    needed INTEGER NOT NULL DEFAULT 0,
    host_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (host, port)
);
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    mode INTEGER NOT NULL,
    owner TEXT NOT NULL,
    grp TEXT NOT NULL,
    reload TEXT NOT NULL DEFAULT '',
    content BLOB NOT NULL,
    updated_at REAL NOT NULL
);
"""

# Installs standard input as a file: $1 path, $2 mode, $3 owner, $4 group. The version before stays beside it.
_INSTALL = """set -eu
if [ -L "$1" ]; then echo "$1 is a link there, so it was left alone" >&2; exit 3; fi
mkdir -p "$(dirname "$1")"
t=$(mktemp "$1.XXXXXX"); trap 'rm -f "$t"' EXIT
cat > "$t"; chown "$3:$4" "$t"; chmod "$2" "$t"
if [ -e "$1" ]; then
  if cmp -s "$t" "$1" && [ "$(stat -c %a:%U:%G "$t")" = "$(stat -c %a:%U:%G "$1")" ]; then echo same; exit 0; fi
  cp -p "$1" "$1.before-dlh"
fi
mv -f "$t" "$1" 2>/dev/null || { cat "$t" > "$1"; chown "$3:$4" "$1"; chmod "$2" "$1"; }  # a mounted file can't be replaced
echo changed"""

_READ = """for p; do
if [ -L "$p" ]; then echo link; elif [ -f "$p" ]; then echo "$(stat -c %a:%U:%G "$p") $(base64 -w0 < "$p")"; else echo missing; fi
done"""

_STATUS = """echo "hostname=$(hostname)"; echo "architecture=$(uname -m)"; echo "cpus=$(nproc)"
echo "load=$(cut -d' ' -f1 /proc/loadavg)"; echo "uptime_s=$(cut -d. -f1 /proc/uptime)"
awk '/^MemTotal/{print "memory_mb=" int($2/1024)} /^MemAvailable/{print "memory_free_mb=" int($2/1024)}' /proc/meminfo
echo "disk_free_gb=$(df -Pk / | awk 'NR==2{print int($4/1048576)}')"
if [ "$(id -u)" = 0 ] || sudo -n true 2>/dev/null; then echo sudo=1; else echo sudo=0; fi
echo "ducklakehouse=$(systemctl is-active aisrv 2>/dev/null)\""""


class MachineError(RuntimeError):
    """Something about a machine can't be done, with a message for the person who asked."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def check_name(name: Any) -> str:
    name = str(name or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", name) or name == "localhost":
        raise MachineError("Use 1-63 letters, digits and dashes for the name, because it is also the host name")
    return name


def parse_address(address: Any) -> Tuple[str, str, int]:
    """user@host or user@host:port. Nothing in it can be taken for an option of ssh."""
    match = re.fullmatch(r"([a-z_][a-z0-9_-]{0,31})@([A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?)(?::(\d{1,5}))?", str(address or "").strip())
    port = int(match[4] or 22) if match else 0
    if not match or not 0 < port < 65536:
        raise MachineError("Enter the SSH address as user@host, for example orangepi@10.0.2.1")
    return match[1], match[2].lower(), port


def fingerprint(host_key: str) -> str:
    """What ssh and ssh-keygen -l show for a key."""
    digest = hashlib.sha256(base64.b64decode(host_key.split()[1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def scan_host_key(host: str, port: int) -> str:
    """The key a machine identifies itself with, as "type key"."""
    try:
        out = subprocess.run(["ssh-keyscan", "-T", "6", "-p", str(port), "-t", "ed25519,ecdsa,rsa", host],
                             capture_output=True, text=True, timeout=25).stdout
    except FileNotFoundError:
        raise MachineError("OpenSSH's client is not installed here: sudo apt install openssh-client", 500)
    except subprocess.TimeoutExpired:
        out = ""
    keys = dict(line.split()[1:3] for line in out.splitlines() if not line.startswith("#") and len(line.split()) == 3)
    for kind in ("ssh-ed25519", "ecdsa-sha2-nistp256", "ssh-rsa", *keys):
        if kind in keys:
            return f"{kind} {keys[kind]}"
    raise MachineError(f"No SSH server answered at {host}:{port}", 502)


def is_this_machine(host: str) -> bool:
    """Whether an address is one of this machine's own."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((socket.gethostbyname(host), 0))
        return True
    except OSError:
        return False


def _address_towards(host: str) -> Optional[str]:
    """This machine's address as the other one sees it. Connecting a UDP socket sends nothing."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((host, 9))
            return s.getsockname()[0]
    except OSError:
        return None


def hosts_with_machines(text: str, machines: List[Dict[str, Any]]) -> str:
    """/etc/hosts with a block for the machines. Older lines for the same names go, except loopback ones."""
    entries = []
    for m in machines:
        try:
            entries.append((str(ipaddress.ip_address(m["host"])), m["name"]))
        except ValueError:
            continue  # known by a name, so DNS already has it
    names = {name for _, name in entries}
    lines, inside = [], False
    for line in text.splitlines():
        if line.strip() in (HOSTS_BEGIN, HOSTS_END):
            inside = line.strip() == HOSTS_BEGIN
            continue
        if inside:
            continue
        fields, _, comment = line.partition("#")
        words = fields.split()
        if len(words) > 1 and not words[0].startswith("127.") and words[0] != "::1" and names & {w.lower() for w in words[1:]}:
            kept = [w for w in words[1:] if w.lower() not in names]
            if not kept:
                continue
            line = " ".join([words[0], *kept]) + (f"  #{comment}" if comment else "")
        lines.append(line)
    while lines and not lines[-1].strip():
        lines.pop()
    if entries:
        lines += ["", HOSTS_BEGIN, *(f"{ip} {name}" for ip, name in entries), HOSTS_END]
    return "\n".join(lines) + "\n"


def _is_text(data: bytes) -> bool:
    try:
        return "\0" not in data.decode("utf-8")
    except UnicodeDecodeError:
        return False


class Machines:
    """The list of machines, and what can be done on them."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.path = self.folder / "machines.sqlite3"
        self.ssh_dir = self.folder / "ssh"
        self.key = self.ssh_dir / "id_ed25519"

    @contextmanager
    def _db(self):
        if not self.path.exists():
            self.folder.mkdir(parents=True, exist_ok=True)
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.row_factory = sqlite3.Row
            db.executescript(_SCHEMA)
            with db:
                yield db
        finally:
            db.close()

    # ---- The list ----

    def list(self) -> List[Dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT * FROM machines ORDER BY role, name").fetchall()
        return [{**dict(r), "needed": bool(r["needed"]), "fingerprint": fingerprint(r["host_key"]),
                 "this": is_this_machine(r["host"])} for r in rows]

    def get(self, which: Any) -> Dict[str, Any]:
        """By id or name."""
        for m in self.list():
            if m["id"] == which or m["name"] == str(which).lower():
                return m
        raise MachineError(f"There is no machine '{which}'", 404)

    def select(self, names: Iterable[str] = (), role: Optional[str] = None) -> List[Dict[str, Any]]:
        found = [self.get(n) for n in names] if names else self.list()
        return [m for m in found if role in (None, m["role"])]

    def add(self, name: Any, address: Any, role: Any, needed: bool, confirm: Callable[[str], bool]) -> Dict[str, Any]:
        """confirm gets the fingerprint of the machine's key and says whether it is the right machine."""
        name, (user, host, port) = check_name(name), parse_address(address)
        if role not in ROLES:
            raise MachineError("The role must be server or worker")
        if any(m["name"] == name or (m["host"], m["port"]) == (host, port) for m in self.list()):
            raise MachineError("There is already a machine with this name or address. Remove it first to change it.", 409)
        host_key = scan_host_key(host, port)
        if not confirm(fingerprint(host_key)):
            raise MachineError("The machine was not added: its key was not confirmed", 409)
        try:
            with self._db() as db:
                db.execute("INSERT INTO machines (name, user, host, port, role, needed, host_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                           (name, user, host, port, role, int(bool(needed)), host_key, time.time()))
        except sqlite3.IntegrityError:
            raise MachineError("There is already a machine with this name or address", 409)
        self._write_known_hosts()
        return self.get(name)

    def remove(self, which: Any) -> bool:
        """Takes this server's key off the machine if it can, and forgets it. Returns whether the key is gone."""
        m, gone = self.get(which), False
        if not m["this"]:
            try:
                script = ('f=~/.ssh/authorized_keys; [ -f "$f" ] || exit 0; t=$(mktemp ~/.ssh/ak.XXXXXX); '
                          'grep -vF "$1" "$f" > "$t" || [ $? = 1 ]; cat "$t" > "$f"; rm -f "$t"')
                self.run(m, ["sh", "-c", script, "sh", self.public_key().split()[1]])
                gone = True
            except MachineError as e:
                logger.warning(f"The SSH key is still on {m['name']}: {e}")
        with self._db() as db:
            db.execute("DELETE FROM machines WHERE id = ?", (m["id"],))
        self._write_known_hosts()
        return gone or m["this"]

    # ---- SSH ----

    def public_key(self) -> str:
        """This server's own SSH key, made on first use."""
        if not self.key.exists():
            self.ssh_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"ducklakehouse@{socket.gethostname()}", "-f", str(self.key)],
                               check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=20)
            except (OSError, subprocess.SubprocessError) as e:
                raise MachineError(f"Could not make an SSH key: {e}", 500)
        return self.key.with_suffix(".pub").read_text(encoding="utf-8").strip()

    def key_line(self, host: str) -> str:
        """For authorized_keys: the key only works from this server's address, and forwards nothing."""
        address = _address_towards(host)
        return ",".join(([f'from="{address}"'] if address else []) + ["no-agent-forwarding", "no-port-forwarding", "no-X11-forwarding"]) \
            + " " + self.public_key()

    def key_command(self, host: str) -> str:
        """What to run on a machine, as its user, to let this server in."""
        return f"umask 077; mkdir -p ~/.ssh; echo {shlex.quote(self.key_line(host))} >> ~/.ssh/authorized_keys"

    def _write_known_hosts(self):
        self.ssh_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fresh = self.ssh_dir / f"known_hosts.{os.getpid()}.{time.monotonic_ns()}"
        fresh.write_text("".join(f"{m['name']} {m['host_key']}\n" for m in self.list()), encoding="utf-8")
        fresh.replace(self.ssh_dir / "known_hosts")

    def ssh_options(self, m: Dict[str, Any], own_key: bool = True) -> List[str]:
        options = [f"UserKnownHostsFile={self.ssh_dir / 'known_hosts'}", "GlobalKnownHostsFile=/dev/null", f"HostKeyAlias={m['name']}",
                   "StrictHostKeyChecking=yes", "ConnectTimeout=8", "ServerAliveInterval=15", "ForwardAgent=no"]
        if own_key:
            self.public_key()
            options += [f"IdentityFile={self.key}", "IdentitiesOnly=yes", "BatchMode=yes"]
        return ["-F", "/dev/null", *(a for o in options for a in ("-o", o))]

    def ssh_command(self, m: Dict[str, Any], own_key: bool = True) -> List[str]:
        return ["ssh", *self.ssh_options(m, own_key), "-p", str(m["port"]), f"{m['user']}@{m['host']}"]

    def run(self, m: Dict[str, Any], command, data: bytes = b"", timeout: float = 60, sudo: bool = False, check: bool = True):
        """Runs a command (a list, or a string for the shell) and returns the finished process, with output as bytes."""
        words = ["sh", "-c", command] if isinstance(command, str) else list(command)
        if sudo and (os.geteuid() != 0 if m["this"] else m["user"] != "root"):
            words = ["sudo", "-n", *words]
        full = words if m["this"] else [*self.ssh_command(m), shlex.join(words)]
        try:
            done = subprocess.run(full, input=data, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise MachineError(f"{m['name']} did not finish within {timeout:.0f} seconds", 504)
        except OSError as e:
            raise MachineError(f"{m['name']}: {e}", 500)
        if done.returncode:
            error, known = (done.stderr or done.stdout).decode("utf-8", "replace").strip(), None
            if done.returncode == 255 and not m["this"]:  # from ssh itself
                if "Host key verification failed" in error:
                    known = "its SSH key is not the one that was confirmed. If it was reinstalled, remove it and add it again."
                elif "Permission denied (" in error:
                    known = "it does not accept this server's SSH key yet"
            if known or check:
                raise MachineError(f"{m['name']}: {known or error[-500:] or f'exit code {done.returncode}'}", 502)
        return done

    def each(self, machines: List[Dict[str, Any]], work: Callable[[Dict[str, Any]], Any]) -> List[Tuple[Dict[str, Any], Any]]:
        """Does something on several machines at once. A machine that fails has its MachineError as the result."""
        def one(m):
            try:
                return work(m)
            except MachineError as e:
                return e
        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(zip(machines, pool.map(one, machines)))

    def status(self, m: Dict[str, Any]) -> Dict[str, Any]:
        text = self.run(m, _STATUS, timeout=20).stdout.decode("utf-8", "replace")
        info: Dict[str, Any] = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        for k in ("cpus", "uptime_s", "memory_mb", "memory_free_mb", "disk_free_gb"):
            info[k] = int(info[k]) if str(info.get(k, "")).isdigit() else None
        info["sudo"] = info.get("sudo") == "1"
        info["ducklakehouse"] = info.get("ducklakehouse") == "active"
        return info

    # ---- Shared files ----

    def files(self) -> List[Dict[str, Any]]:
        """The shared files, without their contents."""
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT path, role, mode, owner, grp, reload, updated_at, length(content) AS size FROM files ORDER BY path")]

    def share(self, path: str, role: str = "all", reload: Optional[str] = None) -> None:
        """Shares a file of this machine as it is now, or updates the shared copy. Only offered in a terminal."""
        path = os.path.abspath(path)
        if path == HOSTS_FILE:
            raise MachineError("/etc/hosts is always kept up to date with the list of machines, so it needs no sharing")
        if OWN_FILES.fullmatch(path):
            raise MachineError(f"{path} belongs to this machine, or holds secrets. On another one it could do harm.")
        if role not in ("all", *ROLES):
            raise MachineError("The role must be all, server or worker")
        try:
            if os.path.islink(path) or not os.path.isfile(path):
                raise MachineError(f"{path} is not a regular file")
            info = os.stat(path)
            with open(path, "rb") as f:
                content = f.read(MAX_FILE_BYTES + 1)
        except OSError as e:
            raise MachineError(f"{path} can't be read: {e.strerror}")
        if len(content) > MAX_FILE_BYTES:
            raise MachineError("Shared files can have at most 1 MB. Use the copy command for larger ones.")
        if b"PRIVATE KEY-----" in content:
            raise MachineError(f"{path} has a private key in it. Give each machine its own.")
        with self._db() as db:
            old = db.execute("SELECT reload FROM files WHERE path = ?", (path,)).fetchone()
            db.execute("INSERT OR REPLACE INTO files (path, role, mode, owner, grp, reload, content, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (path, role, stat.S_IMODE(info.st_mode), pwd.getpwuid(info.st_uid).pw_name, grp.getgrgid(info.st_gid).gr_name,
                        (old["reload"] if old else "") if reload is None else reload, content, time.time()))

    def unshare(self, path: str) -> None:
        with self._db() as db:
            if not db.execute("DELETE FROM files WHERE path = ?", (os.path.abspath(path),)).rowcount:
                raise MachineError(f"{path} is not shared", 404)

    def compare(self, m: Dict[str, Any], machines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """What sending the files to a machine would change there."""
        with self._db() as db:
            shared = [dict(r) for r in db.execute("SELECT * FROM files WHERE role IN ('all', ?) ORDER BY path", (m["role"],))]
        paths = [HOSTS_FILE, *(f["path"] for f in shared)]
        found = self.run(m, ["sh", "-c", _READ, "sh", *paths], sudo=True).stdout.decode().splitlines()
        if len(found) != len(paths):
            raise MachineError(f"{m['name']} gave an unexpected answer", 502)
        now: List[Tuple[str, bytes]] = []
        for line in found:
            attributes, _, content = line.partition(" ")
            now.append((attributes, base64.b64decode(content)))
        wanted = [{"path": HOSTS_FILE, "content": hosts_with_machines(now[0][1].decode("utf-8", "replace"), machines).encode(),
                   "mode": 0o644, "owner": "root", "grp": "root", "reload": ""}, *shared]
        changes = []
        for file, (attributes, content) in zip(wanted, now):
            target = f"{file['mode']:o}:{file['owner']}:{file['grp']}"
            if attributes == "link":
                raise MachineError(f"{m['name']}: {file['path']} is a link there")
            if attributes == target and content == file["content"]:
                continue
            if _is_text(content) and _is_text(file["content"]):
                diff = "".join(line if line.endswith("\n") else line + "\n" for line in difflib.unified_diff(
                    content.decode().splitlines(True), file["content"].decode().splitlines(True),
                    f"{m['name']}:{file['path']}", "shared"))
            else:
                diff = "(not text)\n"
            if attributes not in ("missing", target):
                diff += f"mode and owner: {attributes} -> {target}\n"
            changes.append({**file, "new": attributes == "missing", "diff": diff})
        return changes

    def send(self, m: Dict[str, Any], changes: List[Dict[str, Any]]) -> List[str]:
        """Installs what compare found, then runs the reload commands of the files that changed, each once."""
        done, reloads = [], []
        for file in changes:
            answer = self.run(m, ["sh", "-c", _INSTALL, "sh", file["path"], f"{file['mode']:o}", file["owner"], file["grp"]],
                              data=file["content"], sudo=True).stdout
            if answer.strip() == b"changed":
                done.append(file["path"])
                if file["reload"] and file["reload"] not in reloads:
                    reloads.append(file["reload"])
        for command in reloads:
            self.run(m, command, sudo=True)
        return done

    # ---- Power ----

    def stop_order(self, machines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Workers, then servers, then those the others need. This machine is last, because it gives the orders."""
        return sorted(machines, key=lambda m: (m["this"], m["needed"], m["role"] != "worker", m["name"]))

    def power(self, machines: List[Dict[str, Any]], action: str, say: Callable[[str], None]) -> None:
        """action: reboot or poweroff. DuckLakeHouse is stopped first where it needs another machine's PostgreSQL."""
        for m, result in self.each([m for m in machines if m["role"] == "server" and not m["needed"]], lambda m: self.run(
                m, "if systemctl is-active -q aisrv; then systemctl stop aisrv; fi", sudo=True, timeout=90)):
            if isinstance(result, MachineError):
                say(f"{result} (continuing)")
        for m in self.stop_order(machines):
            say(f"{m['name']}: {action}")
            # In two seconds, so that the answer still gets back
            try:
                self.run(m, ["systemd-run", "--quiet", "--on-active=2", "systemctl", action], sudo=True)
            except MachineError as e:
                say(str(e))


# ------------------------------------------------------------------------------
# In a terminal
# ------------------------------------------------------------------------------
def _yes(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _show(results) -> int:
    failed = 0
    for m, result in results:
        if isinstance(result, MachineError):
            failed += 1
            print(f"== {m['name']}\n{result}", file=sys.stderr)
            continue
        print(f"== {m['name']}", flush=True)
        sys.stdout.buffer.write(result.stdout + result.stderr)
        sys.stdout.flush()
        if result.returncode:
            failed += 1
            print(f"(exit code {result.returncode})")
    return 1 if failed else 0


def _add(lab: Machines, args) -> int:
    m = lab.add(args.name, args.address, args.role, args.needed, lambda found: _yes(
        f"The machine's SSH key is {found}\nTo compare, run there: ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub\nIs it the same?"))
    if not m["this"]:
        try:
            lab.run(m, "true")
        except MachineError:
            print(f"Signing in to {m['name']} once to install this server's key. It may ask for the password of {m['user']}.")
            if subprocess.run([*lab.ssh_command(m, own_key=False), lab.key_command(m["host"])]).returncode:
                print(f"That did not work. Run this on {m['name']} as {m['user']} instead:\n{lab.key_command(m['host'])}")
                return 1
            lab.run(m, "true")
    if not lab.status(m)["sudo"]:
        print(f"{m['user']} can't use sudo without a password there, so files, reboot and shutdown won't work.")
    print(f"{m['name']} is ready.")
    return 0


def _list(lab: Machines, args) -> int:
    for m, s in lab.each(lab.list(), lab.status):
        about = f"{s}" if isinstance(s, MachineError) else (
            f"up {s['uptime_s'] // 86400}d {s['uptime_s'] % 86400 // 3600}h, load {s['load']} of {s['cpus']}, "
            f"{s['memory_free_mb']} of {s['memory_mb']} MB memory free, {s['disk_free_gb']} GB disk free"
            f"{', DuckLakeHouse runs' if s['ducklakehouse'] else ''}{'' if s['sudo'] else ', no sudo'}")
        marks = [m["role"], *(["needed by others"] if m["needed"] else []), *(["this machine"] if m["this"] else [])]
        print(f"{m['name']:<14} {m['user']}@{m['host']}:{m['port']}  ({', '.join(marks)})\n{'':<14} {about}")
    return 0


def _push(lab: Machines, args) -> int:
    everyone, failed, todo = lab.list(), 0, []
    for m, changes in lab.each(lab.select(args.on, args.role), lambda m: lab.compare(m, everyone)):
        if isinstance(changes, MachineError):
            failed += 1
            print(changes, file=sys.stderr)
        elif not changes:
            print(f"{m['name']}: nothing to change")
        else:
            todo.append((m, changes))
            for c in changes:
                print(f"\n{m['name']}: {'new file ' if c['new'] else ''}{c['path']}\n{c['diff']}", end="")
                if c["reload"]:
                    print(f"then runs there: {c['reload']}")
    if not todo or args.dry_run or not (args.yes or _yes("\nSend these changes?")):
        return 1 if failed else 0
    plan = {m["name"]: changes for m, changes in todo}
    for m, done in lab.each([m for m, _ in todo], lambda m: lab.send(m, plan[m["name"]])):
        failed += isinstance(done, MachineError)
        print(done if isinstance(done, MachineError) else f"{m['name']}: changed {', '.join(done)}")
    return 1 if failed else 0


def _copy(lab: Machines, args) -> int:
    path = os.path.abspath(args.path)
    if not os.path.exists(path) or path == "/":
        raise MachineError(f"{path} can't be copied")
    failed = 0
    for m in lab.select(args.on, args.role):
        if m["this"]:
            continue
        print(f"== {m['name']}", flush=True)
        parent = os.path.dirname(path)
        try:
            if not args.dry_run:
                lab.run(m, ["mkdir", "-p", parent], sudo=args.sudo)
        except MachineError as e:
            failed += 1
            print(e, file=sys.stderr)
            continue
        remote = "sudo -n rsync" if args.sudo and m["user"] != "root" else "rsync"
        failed += subprocess.run(["rsync", "-a", "--info=stats1", "-e", shlex.join(["ssh", *lab.ssh_options(m), "-p", str(m["port"])]),
                                  f"--rsync-path={remote}", *(["--dry-run"] if args.dry_run else []), "--",
                                  path, f"{m['user']}@{m['host']}:{parent.rstrip('/')}/"]).returncode != 0
    return 1 if failed else 0


def _power(lab: Machines, args) -> int:
    machines = lab.stop_order(lab.select(args.on, args.role))
    away = [m["name"] for m, s in lab.each(machines, lambda m: lab.run(m, "true", sudo=True, timeout=20)) if isinstance(s, MachineError)]
    machines = [m for m in machines if m["name"] not in away]
    if away:
        print(f"Can't be reached, or have no sudo: {', '.join(away)}")
    if not machines or not (args.yes or _yes(f"{args.command.capitalize()}, in this order: {', '.join(m['name'] for m in machines)}?")):
        return 1
    lab.power(machines, "reboot" if args.command == "reboot" else "poweroff", print)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    import server_config

    parser = argparse.ArgumentParser(description="The machines of the lab: a list, shared settings files, and commands on all of them.")
    commands = parser.add_subparsers(dest="command", required=True)
    some = argparse.ArgumentParser(add_help=False)
    some.add_argument("--on", action="append", default=[], metavar="NAME", help="only this machine (can be repeated)")
    some.add_argument("--role", choices=ROLES, help="only servers, or only workers")

    p = commands.add_parser("add", help="add a machine and install this server's SSH key on it")
    p.add_argument("name")
    p.add_argument("address", help="user@host or user@host:port")
    p.add_argument("--role", choices=ROLES, default="worker")
    p.add_argument("--needed", action="store_true", help="others need it, for PostgreSQL or DNS: it is stopped after them")
    p = commands.add_parser("remove", help="take the SSH key off a machine and forget it")
    p.add_argument("name")
    commands.add_parser("list", help="show the machines and how they are doing")
    commands.add_parser("key", help="show this server's public SSH key")
    p = commands.add_parser("ssh", help="open a shell on a machine")
    p.add_argument("name")
    p = commands.add_parser("run", parents=[some], help="run a command on the machines: run -- uptime")
    p.add_argument("--sudo", action="store_true")
    p.add_argument("--timeout", type=float, default=600)
    p.add_argument("words", nargs="+", metavar="command", help="one quoted text goes to the shell, with pipes and such")
    p = commands.add_parser("copy", parents=[some], help="copy a file or folder to the same place on the others")
    p.add_argument("path")
    p.add_argument("--sudo", action="store_true", help="write there as root")
    p.add_argument("--dry-run", action="store_true")
    p = commands.add_parser("share", help="share a settings file of this machine, or update the shared copy")
    p.add_argument("path")
    p.add_argument("--role", choices=("all", *ROLES), default="all")
    p.add_argument("--reload", help="command to run as root on a machine after the file changed there")
    p = commands.add_parser("unshare", help="stop sharing a file. The machines keep theirs.")
    p.add_argument("path")
    commands.add_parser("files", help="show the shared files")
    p = commands.add_parser("push", parents=[some], help="send /etc/hosts entries and the shared files, after showing the changes")
    p.add_argument("--dry-run", action="store_true", help="only show what would change")
    p.add_argument("--yes", action="store_true", help="don't ask")
    for name in ("reboot", "shutdown"):
        p = commands.add_parser(name, parents=[some], help=f"{name} the machines in a safe order, this one last")
        p.add_argument("--yes", action="store_true", help="don't ask")
    args = parser.parse_args(argv)

    server_config.load_dotenv_file()
    lab = Machines(Path(server_config.load_server_config()["storage"]["db_cache_dir"]))
    try:
        if args.command == "add":
            return _add(lab, args)
        if args.command == "remove":
            print("Removed." if lab.remove(args.name) else "Removed from the list, but this server's key is still in its ~/.ssh/authorized_keys.")
        elif args.command == "list":
            return _list(lab, args)
        elif args.command == "key":
            print(lab.public_key())
        elif args.command == "ssh":
            m = lab.get(args.name)
            os.execvp("ssh", lab.ssh_command(m))
        elif args.command == "run":
            command = args.words[0] if len(args.words) == 1 else args.words
            return _show(lab.each(lab.select(args.on, args.role), lambda m: lab.run(m, command, timeout=args.timeout, sudo=args.sudo, check=False)))
        elif args.command == "copy":
            return _copy(lab, args)
        elif args.command == "share":
            lab.share(args.path, args.role, args.reload)
            print("Shared. Send it with: python machines.py push")
        elif args.command == "unshare":
            lab.unshare(args.path)
        elif args.command == "files":
            for f in lab.files():
                print(f"{f['path']}  ({f['role']}, {f['mode']:o} {f['owner']}:{f['grp']}, {f['size']} bytes){'  then: ' + f['reload'] if f['reload'] else ''}")
        elif args.command == "push":
            return _push(lab, args)
        else:
            return _power(lab, args)
        return 0
    except MachineError as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
