#!/usr/bin/env python3
"""
Admin sign-in for the DuckLakeHouse server.

Administrators are email addresses enrolled from the server's command line. They sign in
with an authenticator app code or a one-time recovery code, both of which work without any
network, or with an emailed code when SMTP is configured in .env.

Accounts live in <db_cache_dir>/auth.sqlite3 (mode 0600), separate from PostgreSQL, so SQL
run through the lakehouse cannot reach them.

    python auth.py add you@example.com      Enroll an admin (shows a QR code)
    python auth.py list | remove | reset | unlock | test-email
"""

import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import sys
import threading
import time
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from totp_qr import build_otpauth_uri, format_secret_grouped, generate_totp_secret, render_qr_terminal, verify_totp

logger = logging.getLogger("ducklake.auth")

MAX_FAILURES = 5
LOCK_BASE_SECONDS = 15 * 60
LOCK_MAX_SECONDS = 24 * 3600
EMAIL_CODE_TTL = 10 * 60
EMAIL_CODE_ATTEMPTS = 5
EMAIL_CODES_PER_HOUR = 5
RECOVERY_CODE_COUNT = 8

_SCHEMA = """
CREATE TABLE IF NOT EXISTS admins (
    email TEXT PRIMARY KEY,
    totp_secret TEXT,
    last_totp_step INTEGER,
    failures INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    last_login_at REAL
);
CREATE TABLE IF NOT EXISTS recovery_codes (
    code_hash TEXT PRIMARY KEY,
    email TEXT NOT NULL REFERENCES admins(email) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS email_codes (
    challenge_hash TEXT PRIMARY KEY,
    email TEXT NOT NULL REFERENCES admins(email) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    used INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    email TEXT NOT NULL REFERENCES admins(email) ON DELETE CASCADE,
    created_at REAL NOT NULL,
    last_seen_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    app_name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    key_hash TEXT NOT NULL UNIQUE,
    key_hint TEXT NOT NULL,
    can_pull_certs INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    last_used_at REAL,
    last_used_ip TEXT,
    read_only INTEGER NOT NULL DEFAULT 0,
    network TEXT,
    warehouse_only INTEGER NOT NULL DEFAULT 0,
    projects TEXT
);
"""

API_KEY_PREFIX = "dlh_"

_NEW_KEY_COLUMNS = {
    "read_only": "INTEGER NOT NULL DEFAULT 0",
    "network": "TEXT",
    "warehouse_only": "INTEGER NOT NULL DEFAULT 0",
    "projects": "TEXT",  # JSON list of project IDs; NULL = all projects
}



def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _projects(row) -> Optional[List[str]]:
    """The projects a key is limited to, or None for all. A value that can't be read allows none."""
    if row["projects"] is None:
        return None
    try:
        return [str(p) for p in json.loads(row["projects"])]
    except (TypeError, ValueError):
        return []


def _in_network(ip: str, network: str) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return (getattr(address, "ipv4_mapped", None) or address) in ipaddress.ip_network(network)


def normalize_email(email: Any) -> str:
    return str(email or "").strip().lower()


def smtp_settings() -> Optional[Dict[str, Any]]:
    """SMTP settings from the environment, or None when email sign-in is not configured."""
    host = os.getenv("SMTP_HOST", "").strip()
    if not host:
        return None
    security = (os.getenv("SMTP_SECURITY", "") or "starttls").strip().lower()
    if security not in {"starttls", "ssl", "none"}:
        raise ValueError("SMTP_SECURITY must be starttls, ssl or none")
    user = os.getenv("SMTP_USER", "").strip()
    return {
        "host": host,
        "port": int(os.getenv("SMTP_PORT", "") or (465 if security == "ssl" else 587)),
        "security": security,
        "user": user,
        "password": os.getenv("SMTP_PASSWORD", ""),
        "sender": os.getenv("SMTP_FROM", "").strip() or user,
    }


def send_email(to: str, subject: str, body: str):
    cfg = smtp_settings()
    if not cfg:
        raise RuntimeError("SMTP is not configured (set SMTP_HOST in .env)")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = cfg["sender"], to, subject
    msg.set_content(body)
    context = ssl.create_default_context()
    if cfg["security"] == "ssl":
        server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=20, context=context)
    else:
        server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=20)
    with server:
        if cfg["security"] == "starttls":
            server.starttls(context=context)
        if cfg["user"]:
            server.login(cfg["user"], cfg["password"])
        server.send_message(msg)


class AuthStore:
    """Admin accounts, sign-in codes and sessions."""

    def __init__(self, path: Path, idle_minutes: int = 30, max_hours: int = 12):
        self.path = Path(path)
        self.idle_seconds = int(idle_minutes) * 60
        self.max_seconds = int(max_hours) * 3600

    @contextmanager
    def _db(self):
        """One write transaction, so checks and counter updates cannot race between threads."""
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        conn = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(api_keys)")}
            for name, kind in _NEW_KEY_COLUMNS.items():  # for a database made by an older version
                if name not in columns:
                    conn.execute(f"ALTER TABLE api_keys ADD COLUMN {name} {kind}")
            yield conn
            conn.execute("COMMIT")
        finally:
            conn.close()  # rolls back if the block raised

    # -- Accounts ----------------------------------------------------------
    def has_admins(self) -> bool:
        if not self.path.exists():
            return False
        with self._db() as db:
            return db.execute("SELECT 1 FROM admins LIMIT 1").fetchone() is not None

    def list_admins(self) -> List[Dict[str, Any]]:
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT email, totp_secret IS NOT NULL AS authenticator, locked_until, last_login_at,"
                " (SELECT count(*) FROM recovery_codes r WHERE r.email = a.email) AS recovery_codes"
                " FROM admins a ORDER BY email")]

    def save_admin(self, email: str, totp_secret: Optional[str], totp_step: Optional[int] = None) -> List[str]:
        """Creates or re-enrolls an admin, ending their sessions. Returns new recovery codes."""
        email = normalize_email(email)
        if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
            raise ValueError(f"'{email}' is not a valid email address")
        codes = [base64.b32encode(secrets.token_bytes(10)).decode("ascii") for _ in range(RECOVERY_CODE_COUNT)]
        with self._db() as db:
            db.execute("DELETE FROM admins WHERE email = ?", (email,))
            db.execute(
                "INSERT INTO admins (email, totp_secret, last_totp_step, created_at) VALUES (?, ?, ?, ?)",
                (email, totp_secret, totp_step, time.time()),
            )
            db.executemany("INSERT INTO recovery_codes VALUES (?, ?)", [(_hash(c), email) for c in codes])
        return ["-".join(c[i:i + 4] for i in range(0, 16, 4)) for c in codes]

    def remove_admin(self, email: str) -> bool:
        with self._db() as db:
            return db.execute("DELETE FROM admins WHERE email = ?", (normalize_email(email),)).rowcount > 0

    def unlock_admin(self, email: str) -> bool:
        with self._db() as db:
            return db.execute(
                "UPDATE admins SET failures = 0, locked_until = 0 WHERE email = ?", (normalize_email(email),)
            ).rowcount > 0

    # -- Application API keys ----------------------------------------------
    def create_api_key(self, app_name: str, can_pull_certs: bool = False, read_only: bool = False,
                       network: Optional[str] = None, warehouse_only: bool = False,
                       projects: Optional[List[str]] = None) -> str:
        """
        Creates an application's key and returns it. Only a hash is stored, so it cannot be shown again.
        With network, the key is only accepted from there. With warehouse_only, it can't reach the lake's tables.
        With projects, it only has access to those.
        """
        network = str(network or "").strip() or None
        if network:
            try:
                network = str(ipaddress.ip_network(network, strict=False))
            except ValueError:
                raise ValueError("Enter a network such as 10.0.2.0/24, or a single address")
        app_name = str(app_name or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}", app_name):
            raise ValueError("Use 1-64 letters, digits, spaces, dots, dashes or underscores for the app name")
        key = API_KEY_PREFIX + secrets.token_urlsafe(32)
        with self._db() as db:
            if db.execute("SELECT 1 FROM api_keys WHERE app_name = ?", (app_name,)).fetchone():
                raise ValueError(f"'{app_name}' already has a key. Revoke it first to make a new one.")
            db.execute(
                "INSERT INTO api_keys (app_name, key_hash, key_hint, can_pull_certs, created_at, read_only, network, warehouse_only, projects)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (app_name, _hash(key), f"{key[:8]}...{key[-4:]}", int(can_pull_certs), time.time(),
                 int(read_only), network, int(warehouse_only), None if projects is None else json.dumps(projects)),
            )
        return key

    def list_api_keys(self) -> List[Dict[str, Any]]:
        with self._db() as db:
            return [{**dict(r), "projects": _projects(r), **{flag: bool(r[flag]) for flag in ("can_pull_certs", "read_only", "warehouse_only")}}
                    for r in db.execute(
                "SELECT id, app_name, key_hint, can_pull_certs, created_at, last_used_at, last_used_ip, read_only, network, warehouse_only, projects"
                " FROM api_keys ORDER BY app_name")]

    def limit_api_key(self, key_id: int, projects: Optional[List[str]]) -> bool:
        """Limits a key to projects, or with None gives it all of them. The key itself stays the same."""
        with self._db() as db:
            return db.execute("UPDATE api_keys SET projects = ? WHERE id = ?",
                              (None if projects is None else json.dumps(projects), key_id)).rowcount > 0

    def revoke_api_key(self, key_id: int) -> bool:
        with self._db() as db:
            return db.execute("DELETE FROM api_keys WHERE id = ?", (key_id,)).rowcount > 0

    def check_api_key(self, key: str, client_ip: str) -> Optional[Dict[str, Any]]:
        """Returns the application a key belongs to, or None."""
        with self._db() as db:
            row = db.execute("SELECT * FROM api_keys WHERE key_hash = ?", (_hash(key),)).fetchone()
            if not row:
                return None
            if row["network"] and not _in_network(client_ip, row["network"]):
                logger.warning(f"Rejected the key of '{row['app_name']}' from {client_ip}, outside {row['network']}")
                return None
            now = time.time()
            if row["last_used_ip"] != client_ip or now - (row["last_used_at"] or 0) > 60:  # avoid a write per request
                db.execute("UPDATE api_keys SET last_used_at = ?, last_used_ip = ? WHERE id = ?", (now, client_ip, row["id"]))
            projects = _projects(row)
            return {"app_name": row["app_name"], "projects": None if projects is None else frozenset(projects), **{flag: bool(row[flag]) for flag in ("can_pull_certs", "read_only", "warehouse_only")}}

    # -- Sign-in -----------------------------------------------------------
    def _start_session(self, db, email: str) -> str:
        now = time.time()
        token = secrets.token_urlsafe(32)
        db.execute("DELETE FROM sessions WHERE created_at < ? OR last_seen_at < ?",
                   (now - self.max_seconds, now - self.idle_seconds))
        db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (_hash(token), email, now, now))
        db.execute("UPDATE admins SET failures = 0, locked_until = 0, last_login_at = ? WHERE email = ?", (now, email))
        return token

    def login_with_code(self, email: str, code: str) -> Optional[str]:
        """Signs in with an authenticator or recovery code. Returns a session token or None."""
        email = normalize_email(email)
        now = time.time()
        with self._db() as db:
            row = db.execute("SELECT * FROM admins WHERE email = ?", (email,)).fetchone()
            if row is None:
                return None

            # Recovery codes are too long to guess, so they also work while the account is
            # locked. Otherwise anyone could lock an admin out by entering wrong codes.
            recovery = re.sub(r"[\s-]", "", str(code or "")).upper()
            if len(recovery) == 16:
                used = db.execute("DELETE FROM recovery_codes WHERE code_hash = ? AND email = ?",
                                  (_hash(recovery), email)).rowcount
                return self._start_session(db, email) if used else None

            if not row["totp_secret"] or row["locked_until"] > now:
                return None
            ok, step = verify_totp(row["totp_secret"], str(code or ""), last_used_step=row["last_totp_step"])
            if ok:
                db.execute("UPDATE admins SET last_totp_step = ? WHERE email = ?", (step, email))
                return self._start_session(db, email)

            failures = row["failures"] + 1
            locked_until = 0.0
            if failures >= MAX_FAILURES:
                # Each further failure doubles the lock, which keeps 6-digit codes unguessable
                delay = min(LOCK_BASE_SECONDS * 2 ** min(failures - MAX_FAILURES, 10), LOCK_MAX_SECONDS)
                locked_until = now + delay
                logger.warning(f"Admin sign-in locked for {int(delay // 60)} min after {failures} failed codes")
            db.execute("UPDATE admins SET failures = ?, locked_until = ? WHERE email = ?",
                       (failures, locked_until, email))
            return None

    def create_email_code(self, email: str) -> Tuple[str, Optional[str]]:
        """
        Returns (challenge, code). The code is None when nothing should be sent; callers must
        respond identically either way so the response does not reveal who is an admin.
        """
        email = normalize_email(email)
        challenge = secrets.token_urlsafe(32)
        now = time.time()
        with self._db() as db:
            db.execute("DELETE FROM email_codes WHERE created_at < ?", (now - 3600,))
            known = db.execute("SELECT 1 FROM admins WHERE email = ?", (email,)).fetchone()
            sent = db.execute("SELECT count(*) FROM email_codes WHERE email = ?", (email,)).fetchone()[0]
            if not known or sent >= EMAIL_CODES_PER_HOUR:
                return challenge, None
            code = f"{secrets.randbelow(10 ** 8):08d}"
            db.execute("INSERT INTO email_codes (challenge_hash, email, code_hash, created_at) VALUES (?, ?, ?, ?)",
                       (_hash(challenge), email, _hash(challenge + code), now))
        return challenge, code

    def login_with_email_code(self, challenge: str, code: str) -> Optional[str]:
        code = re.sub(r"\D", "", str(code or ""))
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM email_codes WHERE challenge_hash = ? AND used = 0 AND attempts < ? AND created_at > ?",
                (_hash(str(challenge or "")), EMAIL_CODE_ATTEMPTS, time.time() - EMAIL_CODE_TTL),
            ).fetchone()
            if row is None:
                return None
            if not hmac.compare_digest(row["code_hash"], _hash(str(challenge) + code)):
                db.execute("UPDATE email_codes SET attempts = attempts + 1 WHERE challenge_hash = ?",
                           (row["challenge_hash"],))
                return None
            db.execute("UPDATE email_codes SET used = 1 WHERE challenge_hash = ?", (row["challenge_hash"],))
            return self._start_session(db, row["email"])

    def session_email(self, token: Optional[str]) -> Optional[str]:
        """Email of the signed-in admin, or None if the session is missing or expired."""
        if not token or not self.path.exists():
            return None
        now = time.time()
        with self._db() as db:
            row = db.execute(
                "SELECT email FROM sessions WHERE token_hash = ? AND created_at > ? AND last_seen_at > ?",
                (_hash(token), now - self.max_seconds, now - self.idle_seconds),
            ).fetchone()
            if row is None:
                return None
            db.execute("UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?", (now, _hash(token)))
            return row["email"]

    def logout(self, token: Optional[str]):
        if token and self.path.exists():
            with self._db() as db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))


def send_login_code(email: str, code: str):
    """Emails a sign-in code in the background so response time does not reveal valid emails."""
    def _send():
        try:
            send_email(email, "DuckLakeHouse sign-in code",
                       f"Your DuckLakeHouse sign-in code is {code}\n\n"
                       f"It expires in {EMAIL_CODE_TTL // 60} minutes. If you did not request it, ignore this email.\n")
        except Exception as e:
            logger.error(f"Could not send sign-in email: {e}")
    threading.Thread(target=_send, daemon=True).start()


# ==============================================================================
# Command line
# ==============================================================================
def _enroll(store: AuthStore, email: str, email_only: bool):
    secret, step = None, None
    if email_only:
        if not smtp_settings():
            sys.exit("Email sign-in needs SMTP_HOST in .env. Configure it first, or enroll with an authenticator app.")
    else:
        secret = generate_totp_secret()
        uri = build_otpauth_uri(email, secret)
        try:
            print(f"\nScan this with an authenticator app:\n\n{render_qr_terminal(uri)}\n\nOr", end=" ")
        except ValueError:  # address too long for the built-in QR encoder
            print("\nIn an authenticator app,", end=" ")
        print(f"enter this key by hand: {format_secret_grouped(secret)}\n")
        for _ in range(3):
            ok, step = verify_totp(secret, input("Enter the 6-digit code from the app: "))
            if ok:
                break
            print("That code did not match. Check that the server and phone clocks agree.")
        else:
            sys.exit("Not enrolled.")
    codes = store.save_admin(email, secret, step)
    print(f"\n{email} can now sign in. Store these one-time recovery codes somewhere safe;\nthey are not shown again:\n")
    print("\n".join(f"  {c}" for c in codes))


def main():
    import yaml
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(description="Manage DuckLakeHouse administrators")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("add", "enroll an admin"), ("reset", "replace an admin's authenticator and recovery codes"),
                       ("remove", "remove an admin"), ("unlock", "clear a sign-in lock"),
                       ("test-email", "send a test email")):
        p = sub.add_parser(name, help=text)
        p.add_argument("email")
        if name in ("add", "reset"):
            p.add_argument("--email-only", action="store_true", help="sign in with emailed codes, no authenticator app")
    sub.add_parser("list", help="list admins")
    args = parser.parse_args()

    base = Path(__file__).resolve().parent
    load_dotenv(base / ".env")
    config_path = Path(os.getenv("SERVER_CONFIG") or base / "server.yaml")
    config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    db_dir = Path((config.get("storage") or {}).get("db_cache_dir") or "/cluster/database")
    if not db_dir.is_dir():
        sys.exit(f"{db_dir} does not exist. Run this on the DuckLakeHouse server.")
    if db_dir.stat().st_uid != os.geteuid():
        sys.exit(f"Run this as the user that owns {db_dir}, so the server can read the accounts.")
    store = AuthStore(db_dir / "auth.sqlite3")

    email = normalize_email(getattr(args, "email", ""))
    known = {a["email"] for a in store.list_admins()}
    if args.command == "list":
        for a in store.list_admins():
            notes = ["authenticator" if a["authenticator"] else "email only", f"{a['recovery_codes']} recovery codes"]
            if a["locked_until"] > time.time():
                notes.append("LOCKED")
            print(f"{a['email']}  ({', '.join(notes)})")
        if not known:
            print("No admins enrolled; admin changes are limited by security.admin_cidrs only.")
    elif args.command == "test-email":
        send_email(email, "DuckLakeHouse test email", "Email sign-in is configured correctly.\n")
        print("Sent.")
    elif args.command == "add":
        if email in known:
            sys.exit(f"{email} is already enrolled. Use 'reset' to replace their codes.")
        _enroll(store, email, args.email_only)
    elif email not in known:
        sys.exit(f"{email} is not enrolled.")
    elif args.command == "reset":
        _enroll(store, email, args.email_only)
    elif args.command == "unlock":
        store.unlock_admin(email)
        print("Unlocked.")
    elif args.command == "remove":
        if known == {email} and input(
            "This is the last admin. Without one, anyone on security.admin_cidrs can make changes.\nType 'yes' to continue: "
        ).strip() != "yes":
            sys.exit("Not removed.")
        store.remove_admin(email)
        print("Removed.")


if __name__ == "__main__":
    main()
