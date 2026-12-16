#!/usr/bin/env python3
"""
CertManager.py - Certificate Management, Caddy Routing & Secure SSL Key Distribution
====================================================================================
Manages wildcard & per-service TLS certificates via acme.sh (DNS-01 / acme-dns),
generates and validates Caddyfile routing for select home lab domains/services,
and provides audited, CIDR-gated, one-time / encrypted SSL key distribution.
"""

import base64
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import subprocess
import tarfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("CertManager")

_SUBDOMAIN_RE = re.compile(r"^(@|[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)$")
_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")
_SAFE_TARGET_RE = re.compile(r"^[a-zA-Z0-9._:/-]+$")
_SSH_HOST_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_SSH_USER_RE = re.compile(r"^[a-z_][a-z0-9._-]{0,63}$")
_APP_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
_SSL_PATH_RE = re.compile(r"^(/[a-zA-Z0-9._/-]+|~/?[a-zA-Z0-9._/-]*)$")


def default_cert_config() -> Dict[str, Any]:
    """Returns default certificate configuration dictionary."""
    home_acme = str(Path.home() / ".acme.sh")
    return {
        "enabled": True,
        "base_domain": "lab.example.com",
        "include_wildcard": True,
        "acme_provider": "dns_acmedns",
        "ca_server": "letsencrypt",
        "ssl_dir": "/etc/ssl/lab",
        "acme_home": home_acme,
        "acme_dns_conf": "",
        "caddyfile": "/etc/caddy/Caddyfile",
        "portal_root": "/var/www/lab",
        "allowed_cidrs": ["10.0.2.0/24", "127.0.0.1/32", "::1/128"],
        "services": [
            {"subdomain": "@", "type": "static", "target": "/var/www/lab", "enabled": True, "tls": True},
            {"subdomain": "ducklake", "type": "proxy", "target": "127.0.0.1:5000", "enabled": True, "tls": True},
            {"subdomain": "adminer", "type": "proxy", "target": "127.0.0.1:8080", "enabled": True, "tls": True},
            {"subdomain": "adguard", "type": "proxy", "target": "127.0.0.1:3000", "enabled": True, "tls": True},
        ],
    }


def init_cert_tables(get_pg_conn_fn):
    """Creates PostgreSQL tables for distribution tokens and audit logs in isolated `ca` schema."""
    try:
        with get_pg_conn_fn() as conn:
            with conn.cursor() as cur:
                cur.execute("CREATE SCHEMA IF NOT EXISTS ca;")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS ca.cert_distribution_tokens (
                        token_hash VARCHAR(64) PRIMARY KEY,
                        label VARCHAR(128) NOT NULL,
                        domains_json JSONB DEFAULT '[]'::jsonb,
                        encrypted BOOLEAN DEFAULT FALSE,
                        bundle_path TEXT DEFAULT '',
                        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        max_uses INTEGER DEFAULT 1,
                        uses_count INTEGER DEFAULT 0,
                        created_by_ip VARCHAR(64) DEFAULT '',
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS ca.cert_distribution_logs (
                        id SERIAL PRIMARY KEY,
                        action VARCHAR(64) NOT NULL,
                        client_ip VARCHAR(64) DEFAULT '',
                        target_label VARCHAR(128) DEFAULT '',
                        domains TEXT DEFAULT '',
                        success BOOLEAN DEFAULT TRUE,
                        detail TEXT DEFAULT '',
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS ca.enrolled_apps (
                        id SERIAL PRIMARY KEY,
                        app_name VARCHAR(128) NOT NULL UNIQUE,
                        subdomain VARCHAR(128) NOT NULL,
                        ssh_host VARCHAR(255) NOT NULL,
                        ssh_port INTEGER DEFAULT 22,
                        ssh_user VARCHAR(64) NOT NULL,
                        app_type VARCHAR(32) DEFAULT 'flask',
                        remote_ssl_dir TEXT DEFAULT '~/.ssl/app',
                        app_port INTEGER DEFAULT 5000,
                        reload_cmd TEXT DEFAULT '',
                        auto_sync BOOLEAN DEFAULT TRUE,
                        last_deployed_at TIMESTAMP WITH TIME ZONE,
                        last_status VARCHAR(32) DEFAULT 'pending',
                        last_message TEXT DEFAULT '',
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS ca.local_ca_certs (
                        id SERIAL PRIMARY KEY,
                        name VARCHAR(128) NOT NULL UNIQUE,
                        profile VARCHAR(32) NOT NULL,
                        common_name VARCHAR(255) NOT NULL,
                        sans_json JSONB DEFAULT '[]'::jsonb,
                        key_type VARCHAR(32) DEFAULT 'ecdsa-p256',
                        valid_days INTEGER DEFAULT 825,
                        cert_path TEXT NOT NULL,
                        key_path TEXT NOT NULL,
                        p12_path TEXT DEFAULT '',
                        serial_hex VARCHAR(128) DEFAULT '',
                        sha256_fingerprint VARCHAR(128) DEFAULT '',
                        not_before VARCHAR(64) DEFAULT '',
                        not_after VARCHAR(64) DEFAULT '',
                        revoked BOOLEAN DEFAULT FALSE,
                        revoked_at TIMESTAMP WITH TIME ZONE,
                        install_dir TEXT DEFAULT '',
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS ca.local_ca_install_tokens (
                        token_hash VARCHAR(64) PRIMARY KEY,
                        cert_id INTEGER REFERENCES ca.local_ca_certs(id) ON DELETE CASCADE,
                        install_dir TEXT DEFAULT '',
                        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        max_uses INTEGER DEFAULT 3,
                        uses_count INTEGER DEFAULT 0,
                        created_by_ip VARCHAR(64) DEFAULT '',
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                conn.commit()
    except Exception as e:
        logger.warning(f"Failed to initialize certificate tables: {e}")


class CertManager:
    """Manages lab certificates, Caddy reverse proxy rules, and key distribution."""

    def __init__(self, config: Dict[str, Any], get_pg_conn_fn):
        self.config = config
        self.get_pg_connection = get_pg_conn_fn
        db_cache_dir = Path(config.get("storage", {}).get("db_cache_dir", "/cluster/database"))
        self.bundle_dir = db_cache_dir / "cert_bundles"
        os.makedirs(self.bundle_dir, exist_ok=True)
        local_ca_cfg = (config.get("certificates") or {}).get("local_ca_dir")
        self.local_ca_dir = Path(local_ca_cfg) if local_ca_cfg else (db_cache_dir / "local_ca")
        os.makedirs(self.local_ca_dir, exist_ok=True)
        for d in (self.bundle_dir, self.local_ca_dir):
            try:
                os.chmod(d, 0o700)
            except Exception:
                pass

    def _cert_cfg(self) -> Dict[str, Any]:
        defaults = default_cert_config()
        merged = dict(defaults)
        merged.update(self.config.get("certificates", {}) or {})
        return merged

    def _log_audit(self, action: str, client_ip: str, label: str, domains: str, success: bool, detail: str = ""):
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO ca.cert_distribution_logs (action, client_ip, target_label, domains, success, detail)
                        VALUES (%s, %s, %s, %s, %s, %s);
                        """,
                        (action[:64], client_ip[:64], label[:128], domains[:500], bool(success), detail[:1000]),
                    )
                    conn.commit()
        except Exception as e:
            logger.debug(f"Audit log error: {e}")

    def is_ip_allowed_for_keys(self, client_ip: str) -> bool:
        """Checks if client_ip is inside certificates.allowed_cidrs."""
        allowed_cidrs = self._cert_cfg().get("allowed_cidrs", ["10.0.2.0/24", "127.0.0.1/32", "::1/128"])
        try:
            ip = ipaddress.ip_address(client_ip)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            for cidr in allowed_cidrs:
                net = ipaddress.ip_network(str(cidr).strip(), strict=False)
                if ip in net:
                    return True
        except Exception as e:
            logger.warning(f"Cert CIDR check error for {client_ip}: {e}")
        return False

    def _resolve_acme_dns_conf(self, cfg: Dict[str, Any]) -> Optional[Path]:
        """Locates acme-dns JSON credentials without exposing secrets."""
        explicit = (cfg.get("acme_dns_conf") or "").strip()
        if explicit and Path(explicit).is_file():
            return Path(explicit)
        acme_home = Path(cfg.get("acme_home") or (Path.home() / ".acme.sh"))
        if acme_home.is_dir():
            for candidate in sorted(acme_home.glob("acmedns*.json")):
                if candidate.is_file():
                    return candidate
        return None

    def _read_acme_dns_meta(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Reads only safe public CNAME metadata from acme-dns config."""
        conf_path = self._resolve_acme_dns_conf(cfg)
        if not conf_path:
            return {"configured": False, "fulldomain": None, "conf_path": None}
        try:
            data = json.loads(conf_path.read_text(encoding="utf-8"))
            return {
                "configured": True,
                "fulldomain": data.get("fulldomain"),
                "conf_path": str(conf_path),
            }
        except Exception:
            return {"configured": False, "fulldomain": None, "conf_path": str(conf_path)}

    def _inspect_x509(self, cert_path: Path) -> Dict[str, Any]:
        """Parses X.509 certificate metadata via openssl."""
        if not cert_path.is_file():
            return {"exists": False}
        try:
            res = subprocess.run(
                [
                    "openssl",
                    "x509",
                    "-in",
                    str(cert_path),
                    "-noout",
                    "-subject",
                    "-issuer",
                    "-dates",
                    "-fingerprint",
                    "-sha256",
                    "-ext",
                    "subjectAltName",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5,
            )
            if res.returncode != 0:
                return {"exists": True, "error": res.stderr.strip()}

            info: Dict[str, Any] = {"exists": True, "sans": []}
            lines = res.stdout.splitlines()
            for idx, line in enumerate(lines):
                s = line.strip()
                if s.startswith("subject="):
                    info["subject"] = s.split("=", 1)[1].strip()
                elif s.startswith("issuer="):
                    info["issuer"] = s.split("=", 1)[1].strip()
                elif s.startswith("notBefore="):
                    info["not_before"] = s.split("=", 1)[1].strip()
                elif s.startswith("notAfter="):
                    info["not_after"] = s.split("=", 1)[1].strip()
                elif "Fingerprint=" in s:
                    info["sha256_fingerprint"] = s.split("=", 1)[1].strip()
                elif "DNS:" in s:
                    for part in s.split(","):
                        p = part.strip()
                        if p.startswith("DNS:"):
                            info["sans"].append(p[4:])
            return info
        except Exception as e:
            return {"exists": True, "error": str(e)}

    def _service_fqdn(self, base_domain: str, subdomain: str) -> str:
        if subdomain == "@":
            return base_domain
        return f"{subdomain}.{base_domain}"

    def _validate_cert_config(self, cfg: Dict[str, Any]) -> Tuple[bool, str]:
        base_domain = (cfg.get("base_domain") or "").strip().lower()
        if not _DOMAIN_RE.match(base_domain):
            return False, f"Invalid base_domain '{base_domain}'"

        services = cfg.get("services") or []
        if not isinstance(services, list):
            return False, "'services' must be a list"

        for svc in services:
            if not isinstance(svc, dict):
                return False, "Each service must be an object"
            sub = str(svc.get("subdomain", "")).strip().lower()
            stype = str(svc.get("type", "proxy")).strip().lower()
            target = str(svc.get("target", "")).strip()
            if not _SUBDOMAIN_RE.match(sub):
                return False, f"Invalid subdomain '{sub}'"
            if stype not in {"static", "proxy", "cert-only"}:
                return False, f"Invalid service type '{stype}' (use static, proxy, or cert-only)"
            if stype in {"static", "proxy"} and (not target or not _SAFE_TARGET_RE.match(target)):
                return False, f"Invalid target '{target}' for subdomain '{sub}'"

        return True, ""

    def get_desired_domains(self, cfg: Optional[Dict[str, Any]] = None) -> List[str]:
        """Computes the ordered list of SAN domains for the certificate."""
        c = cfg or self._cert_cfg()
        base = (c.get("base_domain") or "").strip().lower()
        domains: List[str] = []
        if base:
            domains.append(base)
            if c.get("include_wildcard", True):
                domains.append(f"*.{base}")
        for svc in c.get("services") or []:
            if not svc.get("enabled", True) or not svc.get("tls", True):
                continue
            sub = str(svc.get("subdomain", "")).strip().lower()
            fqdn = self._service_fqdn(base, sub) if base else sub
            # Skip redundant explicit entries already covered by wildcard unless wildcard disabled
            if c.get("include_wildcard", True) and sub != "@" and "." not in sub:
                continue
            if fqdn and fqdn not in domains:
                domains.append(fqdn)
        return domains

    def get_status(self) -> Dict[str, Any]:
        """Returns sanitized certificate, Caddy, acme-dns, token, and audit status."""
        cfg = self._cert_cfg()
        ssl_dir = Path(cfg.get("ssl_dir", "/etc/ssl/lab"))
        fullchain_path = ssl_dir / "fullchain.pem"
        privkey_path = ssl_dir / "privkey.pem"

        cert_info = self._inspect_x509(fullchain_path)
        cert_info["fullchain_path"] = str(fullchain_path)
        cert_info["privkey_present"] = privkey_path.is_file()

        caddy_active = False
        try:
            res = subprocess.run(["systemctl", "is-active", "caddy"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=3)
            caddy_active = res.stdout.strip() == "active"
        except Exception:
            pass

        self._cleanup_expired_tokens()

        tokens: List[Dict[str, Any]] = []
        audit_logs: List[Dict[str, Any]] = []
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT LEFT(token_hash, 16), token_hash, label, domains_json, encrypted, expires_at, max_uses, uses_count, created_at
                        FROM ca.cert_distribution_tokens
                        WHERE expires_at > CURRENT_TIMESTAMP AND uses_count < max_uses
                        ORDER BY created_at DESC LIMIT 25;
                    """)
                    for r in cur.fetchall():
                        tokens.append({
                            "id": r[0],
                            "token_hash": r[1],
                            "label": r[2],
                            "domains": r[3] or [],
                            "encrypted": bool(r[4]),
                            "expires_at": r[5].isoformat() if r[5] else None,
                            "max_uses": r[6],
                            "uses_count": r[7],
                            "created_at": r[8].isoformat() if r[8] else None,
                        })

                    cur.execute("""
                        SELECT id, action, client_ip, target_label, domains, success, detail, created_at
                        FROM ca.cert_distribution_logs
                        ORDER BY id DESC LIMIT 25;
                    """)
                    for r in cur.fetchall():
                        audit_logs.append({
                            "id": r[0],
                            "action": r[1],
                            "client_ip": r[2],
                            "target_label": r[3],
                            "domains": r[4],
                            "success": bool(r[5]),
                            "detail": r[6],
                            "created_at": r[7].isoformat() if r[7] else None,
                        })
        except Exception as e:
            logger.debug(f"Failed loading cert tokens/logs: {e}")

        base_domain = (cfg.get("base_domain") or "").strip().lower()
        acme_meta = self._read_acme_dns_meta(cfg)
        challenge_host = f"_acme-challenge.{base_domain}" if base_domain else ""

        return {
            "status": "success",
            "config": {
                "enabled": bool(cfg.get("enabled", True)),
                "base_domain": base_domain,
                "include_wildcard": bool(cfg.get("include_wildcard", True)),
                "acme_provider": cfg.get("acme_provider", "dns_acmedns"),
                "ca_server": cfg.get("ca_server", "letsencrypt"),
                "ssl_dir": str(ssl_dir),
                "portal_root": cfg.get("portal_root", "/var/www/lab"),
                "allowed_cidrs": cfg.get("allowed_cidrs", []),
                "services": cfg.get("services", []),
            },
            "desired_domains": self.get_desired_domains(cfg),
            "certificate": cert_info,
            "acme_dns": {
                "configured": acme_meta.get("configured", False),
                "cname_host": challenge_host,
                "cname_target": acme_meta.get("fulldomain"),
            },
            "caddy_active": caddy_active,
            "bearer_token_configured": bool(os.getenv("CERT_DISTRIBUTION_TOKEN", "").strip()),
            "ssh_public_key": self.get_ssh_public_key(),
            "enrolled_apps": self.list_enrolled_apps(),
            "active_tokens": tokens,
            "audit_logs": audit_logs,
        }

    def check_dns_delegation(self) -> Dict[str, Any]:
        """Checks public DNS propagation for _acme-challenge.<base_domain>."""
        cfg = self._cert_cfg()
        base_domain = (cfg.get("base_domain") or "").strip().lower()
        if not base_domain:
            return {"status": "error", "error": "base_domain is not configured"}

        challenge_host = f"_acme-challenge.{base_domain}"
        acme_meta = self._read_acme_dns_meta(cfg)
        expected = (acme_meta.get("fulldomain") or "").strip().rstrip(".")

        found = ""
        try:
            res = subprocess.run(
                ["dig", "+short", "CNAME", challenge_host, "@1.1.1.1"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=8,
            )
            found = res.stdout.strip().splitlines()[0].rstrip(".") if res.stdout.strip() else ""
        except Exception as e:
            return {"status": "error", "error": f"DNS lookup failed: {e}"}

        matched = bool(expected and found.lower() == expected.lower())
        return {
            "status": "success",
            "challenge_host": challenge_host,
            "expected_cname": expected,
            "resolved_cname": found or None,
            "ready": matched,
        }

    def render_caddyfile(self, cfg: Optional[Dict[str, Any]] = None) -> str:
        """Generates Caddyfile contents from configured lab services."""
        c = cfg or self._cert_cfg()
        base = (c.get("base_domain") or "").strip().lower()
        ssl_dir = Path(c.get("ssl_dir", "/etc/ssl/lab"))
        fullchain = ssl_dir / "fullchain.pem"
        privkey = ssl_dir / "privkey.pem"
        has_cert = fullchain.is_file() and privkey.is_file()

        lines = [
            f"# Auto-generated by DuckLake CertManager for *.{base}",
            "# Do not edit manually; configure via Settings -> Certificates & Key Distribution",
            "",
        ]

        for svc in c.get("services") or []:
            if not svc.get("enabled", True):
                continue
            sub = str(svc.get("subdomain", "")).strip().lower()
            stype = str(svc.get("type", "proxy")).strip().lower()
            target = str(svc.get("target", "")).strip()
            if stype == "cert-only":
                continue

            fqdn = self._service_fqdn(base, sub)
            site_addr = fqdn if (has_cert and svc.get("tls", True)) else f"http://{fqdn}"
            lines.append(f"{site_addr} {{")
            if has_cert and svc.get("tls", True):
                lines.append(f"\ttls {fullchain} {privkey}")
            if stype == "static":
                lines.append(f"\troot * {target}")
                lines.append("\tfile_server")
            else:
                lines.append(f"\treverse_proxy {target}")
            lines.append("}")
            lines.append("")

        return "\n".join(lines)

    def apply_caddy_config(self) -> Tuple[Dict[str, Any], int]:
        """Writes Caddyfile, validates syntax, and reloads Caddy."""
        cfg = self._cert_cfg()
        ok, err = self._validate_cert_config(cfg)
        if not ok:
            return {"status": "error", "error": err}, 400

        caddyfile_path = cfg.get("caddyfile", "/etc/caddy/Caddyfile")
        content = self.render_caddyfile(cfg)

        try:
            proc = subprocess.run(
                ["sudo", "tee", caddyfile_path],
                input=content,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0:
                return {"status": "error", "error": f"Failed writing {caddyfile_path}: {proc.stderr.strip()}"}, 500

            val = subprocess.run(
                ["sudo", "caddy", "validate", "--config", caddyfile_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
            )
            if val.returncode != 0:
                return {"status": "error", "error": f"Caddyfile validation failed: {val.stderr.strip()}"}, 400

            rel = subprocess.run(
                ["sudo", "systemctl", "reload-or-restart", "caddy"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            if rel.returncode != 0:
                return {"status": "error", "error": f"Failed reloading caddy: {rel.stderr.strip()}"}, 500

            return {"status": "success", "message": "Caddyfile updated, validated, and Caddy reloaded.", "caddyfile": content}, 200
        except Exception as e:
            return {"status": "error", "error": str(e)}, 500

    def generate_certificate(self, force: bool = False, client_ip: str = "127.0.0.1") -> Tuple[Dict[str, Any], int]:
        """Issues or renews TLS certificate via acme.sh and installs it for Caddy."""
        cfg = self._cert_cfg()
        ok, err = self._validate_cert_config(cfg)
        if not ok:
            return {"status": "error", "error": err}, 400

        base_domain = cfg["base_domain"].strip().lower()
        domains = self.get_desired_domains(cfg)
        if not domains:
            return {"status": "error", "error": "No domains configured for certificate generation"}, 400

        acme_home = Path(cfg.get("acme_home") or (Path.home() / ".acme.sh"))
        acme_bin = acme_home / "acme.sh"
        if not acme_bin.is_file():
            return {"status": "error", "error": f"acme.sh not found at {acme_bin}. Run sudo ./setup_ca.sh first."}, 400

        provider = cfg.get("acme_provider", "dns_acmedns")
        ca_server = cfg.get("ca_server", "letsencrypt")
        ssl_dir = Path(cfg.get("ssl_dir", "/etc/ssl/lab"))
        os.makedirs(ssl_dir, exist_ok=True)

        env = os.environ.copy()
        if provider == "dns_acmedns":
            conf_path = self._resolve_acme_dns_conf(cfg)
            if not conf_path:
                return {"status": "error", "error": "acme-dns credentials JSON not found. Run sudo ./setup_ca.sh first."}, 400
            dns_check = self.check_dns_delegation()
            if not dns_check.get("ready"):
                self._log_audit("issue", client_ip, "acme.sh", ",".join(domains), False, "CNAME delegation not resolved")
                return {
                    "status": "error",
                    "error": (
                        f"DNS CNAME not ready: {dns_check.get('challenge_host')} should point to "
                        f"{dns_check.get('expected_cname')} (resolved: {dns_check.get('resolved_cname') or 'none'})"
                    ),
                }, 400
            creds = json.loads(conf_path.read_text(encoding="utf-8"))
            env["ACMEDNS_BASE_URL"] = "https://auth.acme-dns.io"
            env["ACMEDNS_USERNAME"] = creds["username"]
            env["ACMEDNS_PASSWORD"] = creds["password"]
            env["ACMEDNS_SUBDOMAIN"] = creds["subdomain"]

        issue_cmd = [str(acme_bin), "--home", str(acme_home), "--issue", "--dns", provider, "--server", ca_server]
        for dom in domains:
            issue_cmd.extend(["-d", dom])
        if force:
            issue_cmd.append("--force")

        try:
            proc = subprocess.run(issue_cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=180)
            # Exit code 2 from acme.sh means cert already valid and not due for renewal
            if proc.returncode not in (0, 2):
                self._log_audit("issue", client_ip, "acme.sh", ",".join(domains), False, proc.stdout[-500:])
                return {"status": "error", "error": "Certificate issuance failed", "output": proc.stdout[-2000:]}, 500

            fullchain_out = ssl_dir / "fullchain.pem"
            privkey_out = ssl_dir / "privkey.pem"
            reload_cmd = f"chmod 640 {privkey_out} && sudo chgrp caddy {privkey_out} && sudo systemctl reload-or-restart caddy"

            inst_cmd = [
                str(acme_bin),
                "--home",
                str(acme_home),
                "--install-cert",
                "-d",
                base_domain,
                "--fullchain-file",
                str(fullchain_out),
                "--key-file",
                str(privkey_out),
                "--reloadcmd",
                reload_cmd,
            ]
            inst = subprocess.run(inst_cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
            if inst.returncode != 0:
                self._log_audit("issue", client_ip, "acme.sh", ",".join(domains), False, inst.stdout[-500:])
                return {"status": "error", "error": "Certificate install failed", "output": inst.stdout[-2000:]}, 500

            caddy_res, caddy_code = self.apply_caddy_config()
            if caddy_code != 200:
                self._log_audit("issue", client_ip, "acme.sh", ",".join(domains), False, caddy_res.get("error", ""))
                return caddy_res, caddy_code

            msg = "Certificate already valid (skipped renewal) and Caddy synced." if proc.returncode == 2 else "Certificate issued/renewed and installed successfully."
            self._log_audit("issue", client_ip, "acme.sh", ",".join(domains), True, msg)
            sync_res = self.deploy_to_all_apps(client_ip=client_ip)
            return {
                "status": "success",
                "message": msg,
                "domains": domains,
                "certificate": self._inspect_x509(fullchain_out),
                "enrolled_sync": sync_res,
            }, 200
        except Exception as e:
            self._log_audit("issue", client_ip, "acme.sh", ",".join(domains), False, str(e))
            return {"status": "error", "error": str(e)}, 500

    def _build_tar_bytes(self) -> Tuple[Optional[bytes], Optional[str]]:
        """Packages fullchain.pem, privkey.pem, and metadata.json into an in-memory tar.gz."""
        cfg = self._cert_cfg()
        ssl_dir = Path(cfg.get("ssl_dir", "/etc/ssl/lab"))
        fullchain = ssl_dir / "fullchain.pem"
        privkey = ssl_dir / "privkey.pem"
        if not fullchain.is_file() or not privkey.is_file():
            return None, "Certificate files (fullchain.pem / privkey.pem) do not exist yet."

        cert_info = self._inspect_x509(fullchain)
        meta = {
            "base_domain": cfg.get("base_domain"),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "certificate": cert_info,
        }

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for arcname, src_path, mode in (
                ("fullchain.pem", fullchain, 0o644),
                ("privkey.pem", privkey, 0o600),
            ):
                data = src_path.read_bytes()
                ti = tarfile.TarInfo(name=arcname)
                ti.size = len(data)
                ti.mode = mode
                ti.mtime = int(time.time())
                tf.addfile(ti, io.BytesIO(data))

            meta_bytes = json.dumps(meta, indent=2).encode("utf-8")
            ti_m = tarfile.TarInfo(name="metadata.json")
            ti_m.size = len(meta_bytes)
            ti_m.mode = 0o644
            ti_m.mtime = int(time.time())
            tf.addfile(ti_m, io.BytesIO(meta_bytes))

        return buf.getvalue(), None

    def _cleanup_expired_tokens(self):
        """Removes expired or exhausted tokens and any associated encrypted bundle files."""
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT token_hash, bundle_path FROM ca.cert_distribution_tokens
                        WHERE expires_at <= CURRENT_TIMESTAMP OR uses_count >= max_uses;
                    """)
                    rows = cur.fetchall()
                    for _, bpath in rows:
                        if bpath and Path(bpath).is_file():
                            try:
                                Path(bpath).unlink()
                            except Exception:
                                pass
                    if rows:
                        cur.execute("""
                            DELETE FROM ca.cert_distribution_tokens
                            WHERE expires_at <= CURRENT_TIMESTAMP OR uses_count >= max_uses;
                        """)
                        conn.commit()
        except Exception as e:
            logger.debug(f"Token cleanup error: {e}")

    def create_distribution_token(
        self,
        label: str,
        ttl_seconds: int = 600,
        max_uses: int = 1,
        passphrase: str = "",
        client_ip: str = "127.0.0.1",
    ) -> Tuple[Dict[str, Any], int]:
        """Creates a short-lived, optional AES-256 encrypted key distribution token."""
        label = (label or "homelab-node").strip()[:120]
        ttl_seconds = max(60, min(int(ttl_seconds or 600), 86400))
        max_uses = max(1, min(int(max_uses or 1), 20))
        passphrase = (passphrase or "").strip()

        raw_tar, err = self._build_tar_bytes()
        if err:
            return {"status": "error", "error": err}, 400

        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)

        encrypted = False
        bundle_path = ""
        if passphrase:
            encrypted = True
            target_file = self.bundle_dir / f"{token_hash}.tar.gz.enc"
            env_enc = os.environ.copy()
            env_enc["BUNDLE_PASSPHRASE"] = passphrase
            proc = subprocess.run(
                ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt", "-pass", "env:BUNDLE_PASSPHRASE", "-out", str(target_file)],
                input=raw_tar,
                env=env_enc,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
            )
            if proc.returncode != 0:
                return {"status": "error", "error": f"Encryption failed: {proc.stderr.decode(errors='ignore')}"}, 500
            os.chmod(target_file, 0o600)
            bundle_path = str(target_file)

        cfg = self._cert_cfg()
        domains = self.get_desired_domains(cfg)

        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO ca.cert_distribution_tokens
                        (token_hash, label, domains_json, encrypted, bundle_path, expires_at, max_uses, created_by_ip)
                        VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s);
                        """,
                        (token_hash, label, json.dumps(domains), encrypted, bundle_path, expires_at, max_uses, client_ip),
                    )
                    conn.commit()
        except Exception as e:
            if bundle_path and Path(bundle_path).is_file():
                Path(bundle_path).unlink()
            return {"status": "error", "error": f"Database error creating token: {e}"}, 500

        self._log_audit("token_created", client_ip, label, ",".join(domains), True, f"ttl={ttl_seconds}s, encrypted={encrypted}")
        return {
            "status": "success",
            "token": token,
            "token_hash": token_hash,
            "label": label,
            "encrypted": encrypted,
            "expires_at": expires_at.isoformat(),
            "max_uses": max_uses,
            "domains": domains,
        }, 200

    def revoke_token(self, token_hash: str, client_ip: str = "127.0.0.1") -> Tuple[Dict[str, Any], int]:
        """Revokes a distribution token immediately and removes its encrypted bundle."""
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT bundle_path, label FROM ca.cert_distribution_tokens WHERE token_hash = %s;", (token_hash,))
                    row = cur.fetchone()
                    if not row:
                        return {"status": "error", "error": "Token not found"}, 404
                    bpath, label = row
                    if bpath and Path(bpath).is_file():
                        Path(bpath).unlink()
                    cur.execute("DELETE FROM ca.cert_distribution_tokens WHERE token_hash = %s;", (token_hash,))
                    conn.commit()
            self._log_audit("token_revoked", client_ip, label or "", "", True, "Revoked manually")
            return {"status": "success", "message": "Token revoked"}, 200
        except Exception as e:
            return {"status": "error", "error": str(e)}, 500

    def consume_bundle_token(self, token: str, client_ip: str) -> Tuple[Optional[bytes], Dict[str, Any], int]:
        """Validates and consumes a one-time distribution token, returning bundle bytes."""
        if not self.is_ip_allowed_for_keys(client_ip):
            self._log_audit("bundle_denied", client_ip, "token", "", False, "Client IP outside certificates.allowed_cidrs")
            return None, {"status": "error", "error": f"Access denied: {client_ip} is not in certificates.allowed_cidrs"}, 403

        self._cleanup_expired_tokens()
        token_hash = hashlib.sha256((token or "").encode("utf-8")).hexdigest()

        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT label, domains_json, encrypted, bundle_path, expires_at, max_uses, uses_count
                        FROM ca.cert_distribution_tokens
                        WHERE token_hash = %s FOR UPDATE;
                        """,
                        (token_hash,),
                    )
                    row = cur.fetchone()
                    if not row:
                        self._log_audit("bundle_denied", client_ip, "invalid_token", "", False, "Invalid or expired token")
                        return None, {"status": "error", "error": "Invalid, expired, or already used distribution token"}, 404

                    label, domains_json, encrypted, bundle_path, expires_at, max_uses, uses_count = row
                    if uses_count >= max_uses or expires_at <= datetime.now(timezone.utc):
                        return None, {"status": "error", "error": "Distribution token expired or exhausted"}, 410

                    if encrypted:
                        bp = Path(bundle_path)
                        if not bp.is_file():
                            return None, {"status": "error", "error": "Encrypted bundle file missing"}, 404
                        payload = bp.read_bytes()
                    else:
                        payload, err = self._build_tar_bytes()
                        if err or payload is None:
                            return None, {"status": "error", "error": err or "Bundle build failed"}, 500

                    new_uses = uses_count + 1
                    if new_uses >= max_uses:
                        cur.execute("DELETE FROM ca.cert_distribution_tokens WHERE token_hash = %s;", (token_hash,))
                        if encrypted and bundle_path and Path(bundle_path).is_file():
                            Path(bundle_path).unlink()
                    else:
                        cur.execute(
                            "UPDATE ca.cert_distribution_tokens SET uses_count = %s WHERE token_hash = %s;",
                            (new_uses, token_hash),
                        )
                    conn.commit()

            domains_str = ",".join(domains_json or [])
            self._log_audit("bundle_downloaded", client_ip, label, domains_str, True, f"encrypted={encrypted}")
            return payload, {"encrypted": bool(encrypted), "label": label}, 200
        except Exception as e:
            return None, {"status": "error", "error": str(e)}, 500

    def pull_with_bearer(self, auth_header: str, client_ip: str, fmt: str = "targz",
                         app_name: Optional[str] = None) -> Tuple[Any, int]:
        """Automated pulls from allowed CIDRs, with CERT_DISTRIBUTION_TOKEN or as an app whose API key was already checked."""
        if not self.is_ip_allowed_for_keys(client_ip):
            self._log_audit("bearer_denied", client_ip, "bearer_pull", "", False, "Client IP outside certificates.allowed_cidrs")
            return {"status": "error", "error": f"Access denied: {client_ip} is not in certificates.allowed_cidrs"}, 403

        if not app_name:
            expected = os.getenv("CERT_DISTRIBUTION_TOKEN", "").strip()
            if not expected:
                return {"status": "error", "error": "CERT_DISTRIBUTION_TOKEN is not configured in .env"}, 503

            provided = ""
            if auth_header and auth_header.lower().startswith("bearer "):
                provided = auth_header[7:].strip()

            if not provided or not hmac.compare_digest(provided, expected):
                self._log_audit("bearer_denied", client_ip, "bearer_pull", "", False, "Invalid Bearer token")
                return {"status": "error", "error": "Unauthorized: Invalid Bearer token"}, 401

        cfg = self._cert_cfg()
        domains_str = ",".join(self.get_desired_domains(cfg))

        if fmt == "json":
            ssl_dir = Path(cfg.get("ssl_dir", "/etc/ssl/lab"))
            fullchain = ssl_dir / "fullchain.pem"
            privkey = ssl_dir / "privkey.pem"
            if not fullchain.is_file() or not privkey.is_file():
                return {"status": "error", "error": "Certificate files not found"}, 404
            self._log_audit("bearer_pull", client_ip, app_name or "cron-node", domains_str, True, "format=json")
            return {
                "status": "success",
                "base_domain": cfg.get("base_domain"),
                "fullchain_pem": fullchain.read_text(encoding="utf-8"),
                "privkey_pem": privkey.read_text(encoding="utf-8"),
            }, 200

        payload, err = self._build_tar_bytes()
        if err or payload is None:
            return {"status": "error", "error": err or "Bundle build failed"}, 404

        self._log_audit("bearer_pull", client_ip, app_name or "cron-node", domains_str, True, "format=targz")
        return payload, 200

    # ==========================================================================
    # App Enrollment & Keyless SSH SSL Deployment
    # ==========================================================================
    def get_ssh_public_key(self) -> str:
        """Returns the host's public SSH key (for authorizing keyless SSH on app nodes)."""
        ssh_dir = Path.home() / ".ssh"
        for name in ("id_ed25519.pub", "id_rsa.pub", "id_ecdsa.pub"):
            p = ssh_dir / name
            if p.is_file():
                try:
                    return p.read_text(encoding="utf-8").strip()
                except Exception:
                    pass
        return ""

    def list_enrolled_apps(self) -> List[Dict[str, Any]]:
        """Lists all enrolled apps from PostgreSQL."""
        base_domain = (self._cert_cfg().get("base_domain") or "").strip().lower()
        apps: List[Dict[str, Any]] = []
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT id, app_name, subdomain, ssh_host, ssh_port, ssh_user, app_type,
                               remote_ssl_dir, app_port, reload_cmd, auto_sync,
                               last_deployed_at, last_status, last_message, created_at
                        FROM ca.enrolled_apps ORDER BY id ASC;
                    """)
                    for r in cur.fetchall():
                        sub = r[2]
                        fqdn = self._service_fqdn(base_domain, sub) if base_domain else sub
                        apps.append({
                            "id": r[0],
                            "app_name": r[1],
                            "subdomain": sub,
                            "fqdn": fqdn,
                            "ssh_host": r[3],
                            "ssh_port": r[4],
                            "ssh_user": r[5],
                            "app_type": r[6],
                            "remote_ssl_dir": r[7],
                            "app_port": r[8],
                            "reload_cmd": r[9] or "",
                            "auto_sync": bool(r[10]),
                            "last_deployed_at": r[11].isoformat() if r[11] else None,
                            "last_status": r[12] or "pending",
                            "last_message": r[13] or "",
                            "created_at": r[14].isoformat() if r[14] else None,
                        })
        except Exception as e:
            logger.debug(f"Failed listing enrolled apps: {e}")
        return apps

    def _get_enrolled_app(self, app_id: int) -> Optional[Dict[str, Any]]:
        for app in self.list_enrolled_apps():
            if app["id"] == int(app_id):
                return app
        return None

    def enroll_app(self, data: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
        """Creates or updates an enrolled application target."""
        app_id = data.get("id")
        app_name = str(data.get("app_name", "")).strip()
        subdomain = str(data.get("subdomain", "")).strip().lower()
        ssh_host = str(data.get("ssh_host", "")).strip()
        ssh_port = int(data.get("ssh_port", 22) or 22)
        ssh_user = str(data.get("ssh_user", "")).strip()
        app_type = str(data.get("app_type", "flask")).strip().lower()
        default_ssl_dir = f"~/.ssl/{app_name or 'app'}"
        remote_ssl_dir = str(data.get("remote_ssl_dir") or default_ssl_dir).strip()
        app_port = int(data.get("app_port", 5000) or 5000)
        reload_cmd = str(data.get("reload_cmd", "")).strip()
        auto_sync = bool(data.get("auto_sync", True))

        if not _APP_NAME_RE.match(app_name):
            return {"status": "error", "error": "Invalid app_name (use letters, digits, ., _, -)"}, 400
        if not _SUBDOMAIN_RE.match(subdomain):
            return {"status": "error", "error": "Invalid subdomain (e.g. 'app', 'api', or '@')"}, 400
        if not _SSH_HOST_RE.match(ssh_host):
            return {"status": "error", "error": "Invalid ssh_host (hostname or IP)"}, 400
        if not (1 <= ssh_port <= 65535):
            return {"status": "error", "error": "ssh_port must be 1..65535"}, 400
        if not _SSH_USER_RE.match(ssh_user):
            return {"status": "error", "error": "Invalid ssh_user"}, 400
        if app_type not in {"flask", "gunicorn", "uvicorn", "nginx", "caddy", "custom"}:
            return {"status": "error", "error": "Unsupported app_type"}, 400
        if not _SSL_PATH_RE.match(remote_ssl_dir):
            return {"status": "error", "error": "Invalid remote_ssl_dir path"}, 400

        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    if app_id:
                        cur.execute(
                            """
                            UPDATE ca.enrolled_apps
                            SET app_name=%s, subdomain=%s, ssh_host=%s, ssh_port=%s, ssh_user=%s,
                                app_type=%s, remote_ssl_dir=%s, app_port=%s, reload_cmd=%s, auto_sync=%s
                            WHERE id=%s RETURNING id;
                            """,
                            (app_name, subdomain, ssh_host, ssh_port, ssh_user, app_type, remote_ssl_dir, app_port, reload_cmd, auto_sync, int(app_id)),
                        )
                        row = cur.fetchone()
                        if not row:
                            return {"status": "error", "error": f"Enrolled app ID {app_id} not found"}, 404
                        target_id = row[0]
                    else:
                        cur.execute(
                            """
                            INSERT INTO ca.enrolled_apps
                            (app_name, subdomain, ssh_host, ssh_port, ssh_user, app_type, remote_ssl_dir, app_port, reload_cmd, auto_sync)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (app_name) DO UPDATE SET
                                subdomain=EXCLUDED.subdomain, ssh_host=EXCLUDED.ssh_host, ssh_port=EXCLUDED.ssh_port,
                                ssh_user=EXCLUDED.ssh_user, app_type=EXCLUDED.app_type, remote_ssl_dir=EXCLUDED.remote_ssl_dir,
                                app_port=EXCLUDED.app_port, reload_cmd=EXCLUDED.reload_cmd, auto_sync=EXCLUDED.auto_sync
                            RETURNING id;
                            """,
                            (app_name, subdomain, ssh_host, ssh_port, ssh_user, app_type, remote_ssl_dir, app_port, reload_cmd, auto_sync),
                        )
                        target_id = cur.fetchone()[0]
                    conn.commit()
            return {"status": "success", "app": self._get_enrolled_app(target_id)}, 200
        except Exception as e:
            return {"status": "error", "error": str(e)}, 500

    def delete_enrolled_app(self, app_id: int) -> Tuple[Dict[str, Any], int]:
        """Removes an enrolled app registration."""
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM ca.enrolled_apps WHERE id = %s RETURNING app_name;", (int(app_id),))
                    row = cur.fetchone()
                    conn.commit()
                    if not row:
                        return {"status": "error", "error": "App not found"}, 404
            return {"status": "success", "deleted": row[0]}, 200
        except Exception as e:
            return {"status": "error", "error": str(e)}, 500

    def _run_ssh_script(self, app: Dict[str, Any], script_body: str, timeout: int = 20) -> Tuple[bool, str]:
        """Executes a script over keyless SSH (BatchMode=yes) via stdin."""
        cmd = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=6",
            "-p", str(app["ssh_port"]),
            f"{app['ssh_user']}@{app['ssh_host']}",
            "bash -s",
        ]
        try:
            proc = subprocess.run(cmd, input=script_body, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout)
            output = (proc.stdout or "").strip()
            return proc.returncode == 0, output
        except subprocess.TimeoutExpired:
            return False, "SSH connection timed out"
        except Exception as e:
            return False, str(e)

    def test_app_ssh(self, app_id: int) -> Tuple[Dict[str, Any], int]:
        """Tests keyless SSH login and remote SSL directory writeability."""
        app = self._get_enrolled_app(app_id)
        if not app:
            return {"status": "error", "error": "Enrolled app not found"}, 404

        ssl_dir_expr = app["remote_ssl_dir"]
        if ssl_dir_expr.startswith("~/"):
            dir_assign = f'TARGET_DIR="$HOME/{shlex.quote(ssl_dir_expr[2:])}"'
        elif ssl_dir_expr == "~":
            dir_assign = 'TARGET_DIR="$HOME"'
        else:
            dir_assign = f"TARGET_DIR={shlex.quote(ssl_dir_expr)}"

        script = f"""set -e
{dir_assign}
mkdir -p "$TARGET_DIR" 2>/dev/null || sudo -n mkdir -p "$TARGET_DIR"
if [ ! -w "$TARGET_DIR" ]; then
    sudo -n chown "$(id -un)" "$TARGET_DIR"
fi
test -w "$TARGET_DIR"
echo "SSH_OK user=$(id -un) host=$(hostname) dir=$TARGET_DIR"
"""
        ok, out = self._run_ssh_script(app, script, timeout=15)
        code = 200 if ok else 400
        return {"status": "success" if ok else "error", "reachable": ok, "output": out, "app": app}, code

    def deploy_to_app(self, app_id: int, client_ip: str = "127.0.0.1") -> Tuple[Dict[str, Any], int]:
        """Pushes fullchain.pem + privkey.pem atomically over keyless SSH and runs reload_cmd."""
        app = self._get_enrolled_app(app_id)
        if not app:
            return {"status": "error", "error": "Enrolled app not found"}, 404

        cfg = self._cert_cfg()
        ssl_dir = Path(cfg.get("ssl_dir", "/etc/ssl/lab"))
        fullchain = ssl_dir / "fullchain.pem"
        privkey = ssl_dir / "privkey.pem"
        if not fullchain.is_file() or not privkey.is_file():
            return {"status": "error", "error": "Server certificate files do not exist yet. Generate a certificate first."}, 400

        cert_b64 = base64.b64encode(fullchain.read_bytes()).decode("ascii")
        key_b64 = base64.b64encode(privkey.read_bytes()).decode("ascii")

        ssl_dir_expr = app["remote_ssl_dir"]
        if ssl_dir_expr.startswith("~/"):
            dir_assign = f'TARGET_DIR="$HOME/{shlex.quote(ssl_dir_expr[2:])}"'
        elif ssl_dir_expr == "~":
            dir_assign = 'TARGET_DIR="$HOME"'
        else:
            dir_assign = f"TARGET_DIR={shlex.quote(ssl_dir_expr)}"

        reload_section = ""
        if app["reload_cmd"]:
            reload_section = f"\n{app['reload_cmd']}\n"

        script = f"""set -e
{dir_assign}
mkdir -p "$TARGET_DIR" 2>/dev/null || sudo -n mkdir -p "$TARGET_DIR"
if [ ! -w "$TARGET_DIR" ]; then
    sudo -n chown "$(id -un)" "$TARGET_DIR"
fi
umask 077
printf '%s' {shlex.quote(key_b64)} | base64 -d > "${{TARGET_DIR}}/privkey.pem.tmp"
mv -f "${{TARGET_DIR}}/privkey.pem.tmp" "${{TARGET_DIR}}/privkey.pem"
chmod 600 "${{TARGET_DIR}}/privkey.pem"
umask 022
printf '%s' {shlex.quote(cert_b64)} | base64 -d > "${{TARGET_DIR}}/fullchain.pem.tmp"
mv -f "${{TARGET_DIR}}/fullchain.pem.tmp" "${{TARGET_DIR}}/fullchain.pem"
chmod 644 "${{TARGET_DIR}}/fullchain.pem"
{reload_section}echo "DEPLOY_OK dir=$TARGET_DIR"
"""
        ok, out = self._run_ssh_script(app, script, timeout=30)
        status_str = "deployed" if ok else "failed"
        msg = out[-500:] if out else ("Deployed successfully" if ok else "SSH deployment failed")

        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE ca.enrolled_apps
                        SET last_deployed_at = CURRENT_TIMESTAMP, last_status = %s, last_message = %s
                        WHERE id = %s;
                        """,
                        (status_str, msg, int(app_id)),
                    )
                    conn.commit()
        except Exception as e:
            logger.debug(f"Failed updating app sync status: {e}")

        self._log_audit("ssh_deploy", client_ip, f"{app['app_name']} ({app['ssh_user']}@{app['ssh_host']})", app["fqdn"], ok, msg)
        code = 200 if ok else 500
        return {
            "status": "success" if ok else "error",
            "message": msg,
            "app": self._get_enrolled_app(app_id),
        }, code

    def deploy_to_all_apps(self, client_ip: str = "127.0.0.1") -> Dict[str, Any]:
        """Deploys SSL certificates to all auto_sync=TRUE enrolled apps."""
        apps = [a for a in self.list_enrolled_apps() if a.get("auto_sync")]
        results = []
        succeeded = 0
        for a in apps:
            res, code = self.deploy_to_app(a["id"], client_ip=client_ip)
            ok = code == 200
            if ok:
                succeeded += 1
            results.append({
                "id": a["id"],
                "app_name": a["app_name"],
                "fqdn": a["fqdn"],
                "success": ok,
                "message": res.get("message"),
            })
        return {
            "total": len(apps),
            "succeeded": succeeded,
            "failed": len(apps) - succeeded,
            "results": results,
        }

    # --------------------------------------------------------------------------
    # Local Internal CA (PostgreSQL mTLS, App-to-App Auth, Browser .p12, Client Install)
    # --------------------------------------------------------------------------
    _LOCAL_CA_PROFILES = {
        "postgres-client",
        "postgres-server",
        "app-auth",
        "browser-client",
        "internal-server",
    }

    def _local_ca_files(self) -> Dict[str, Path]:
        return {
            "dir": self.local_ca_dir,
            "key": self.local_ca_dir / "ca.key",
            "crt": self.local_ca_dir / "ca.crt",
            "crl": self.local_ca_dir / "crl.pem",
            "cnf": self.local_ca_dir / "openssl.cnf",
            "index": self.local_ca_dir / "index.txt",
            "index_attr": self.local_ca_dir / "index.txt.attr",
            "serial": self.local_ca_dir / "serial",
            "crlnumber": self.local_ca_dir / "crlnumber",
            "issued_raw": self.local_ca_dir / "issued_raw",
            "certs": self.local_ca_dir / "certs",
        }

    def _sync_local_ca_public_copy(self, ca_crt: Path):
        """Copies public local-ca.crt into configured ssl_dir if writable."""
        if not ca_crt.is_file():
            return
        try:
            ssl_dir = Path(self._cert_cfg().get("ssl_dir", "/etc/ssl/lab"))
            if ssl_dir.is_dir():
                target = ssl_dir / "local-ca.crt"
                shutil.copy2(ca_crt, target)
                os.chmod(target, 0o644)
        except Exception as e:
            logger.debug(f"Optional copy of local-ca.crt to ssl_dir skipped: {e}")

    def _write_local_ca_openssl_cnf(self, common_name: str):
        f = self._local_ca_files()
        os.makedirs(f["issued_raw"], exist_ok=True)
        os.makedirs(f["certs"], exist_ok=True)
        if not f["index"].exists():
            f["index"].write_text("", encoding="utf-8")
        f["index_attr"].write_text("unique_subject = no\n", encoding="utf-8")
        if not f["serial"].exists():
            f["serial"].write_text("1000\n", encoding="utf-8")
        if not f["crlnumber"].exists():
            f["crlnumber"].write_text("1000\n", encoding="utf-8")

        safe_cn = re.sub(r"[\r\n=]", "", common_name).strip() or "HomeLab Local Root CA"
        cnf_text = f"""[ ca ]
default_ca = CA_default

[ CA_default ]
dir               = {f['dir']}
certs             = {f['certs']}
crl_dir           = {f['dir']}
new_certs_dir     = {f['issued_raw']}
database          = {f['index']}
serial            = {f['serial']}
crlnumber         = {f['crlnumber']}
crl               = {f['crl']}
certificate       = {f['crt']}
private_key       = {f['key']}
default_days      = 825
default_crl_days  = 30
default_md        = sha256
preserve          = no
policy            = policy_loose
copy_extensions   = copy
unique_subject    = no

[ policy_loose ]
countryName            = optional
stateOrProvinceName    = optional
organizationName       = optional
organizationalUnitName = optional
commonName             = supplied
emailAddress           = optional

[ req ]
distinguished_name = req_distinguished_name
x509_extensions    = v3_ca
prompt             = no

[ req_distinguished_name ]
O  = HomeLab Local CA
CN = {safe_cn}

[ v3_ca ]
subjectKeyIdentifier   = hash
authorityKeyIdentifier = keyid:always,issuer
basicConstraints       = critical, CA:true, pathlen:0
keyUsage               = critical, digitalSignature, cRLSign, keyCertSign

[ crl_ext ]
authorityKeyIdentifier = keyid:always
"""
        f["cnf"].write_text(cnf_text, encoding="utf-8")
        try:
            os.chmod(f["cnf"], 0o600)
        except Exception:
            pass

    def _generate_private_key(self, key_path: Path, key_type: str = "ecdsa-p256") -> None:
        if key_type == "rsa-4096":
            cmd = ["openssl", "genrsa", "-out", str(key_path), "4096"]
        elif key_type == "rsa-2048":
            cmd = ["openssl", "genrsa", "-out", str(key_path), "2048"]
        else:
            cmd = ["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(key_path)]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or "Failed generating private key")
        os.chmod(key_path, 0o600)

    def _regenerate_crl(self) -> None:
        f = self._local_ca_files()
        if not (f["key"].is_file() and f["crt"].is_file() and f["cnf"].is_file()):
            return
        proc = subprocess.run(
            ["openssl", "ca", "-batch", "-config", str(f["cnf"]), "-gencrl", "-out", str(f["crl"])],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0 and f["crl"].is_file():
            try:
                os.chmod(f["crl"], 0o644)
            except Exception:
                pass

    def init_local_ca(
        self,
        common_name: Optional[str] = None,
        valid_days: int = 3650,
        key_type: str = "ecdsa-p256",
        force: bool = False,
        client_ip: str = "127.0.0.1",
    ) -> Tuple[Dict[str, Any], int]:
        """Initializes or rotates the internal Local Root CA (never Let's Encrypt)."""
        f = self._local_ca_files()
        if not force and f["key"].is_file() and f["crt"].is_file():
            self._sync_local_ca_public_copy(f["crt"])
            return {"status": "success", "message": "Local CA is already initialized.", "ca": self._inspect_x509(f["crt"])}, 200

        base_domain = (self._cert_cfg().get("base_domain") or "lab.local").strip().lower()
        cn = (common_name or f"{base_domain} Local Root CA").strip()[:120]
        valid_days = max(30, min(7300, int(valid_days or 3650)))
        if key_type not in {"ecdsa-p256", "rsa-4096", "rsa-2048"}:
            key_type = "ecdsa-p256"

        try:
            if force:
                for p in (f["index"], f["serial"], f["crlnumber"], f["crl"], f["key"], f["crt"]):
                    if p.exists():
                        p.unlink()
                if f["issued_raw"].is_dir():
                    shutil.rmtree(f["issued_raw"], ignore_errors=True)
            self._write_local_ca_openssl_cnf(cn)
            self._generate_private_key(f["key"], key_type=key_type)
            proc = subprocess.run(
                [
                    "openssl",
                    "req",
                    "-new",
                    "-x509",
                    "-days",
                    str(valid_days),
                    "-key",
                    str(f["key"]),
                    "-out",
                    str(f["crt"]),
                    "-config",
                    str(f["cnf"]),
                    "-extensions",
                    "v3_ca",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.strip() or "Failed creating Root CA certificate")
            os.chmod(f["crt"], 0o644)
            self._regenerate_crl()
            self._sync_local_ca_public_copy(f["crt"])
            self._log_audit("local_ca_init", client_ip, cn, "", True, f"key_type={key_type}, days={valid_days}")
            return {
                "status": "success",
                "message": f"Initialized Local Root CA '{cn}'",
                "ca": self._inspect_x509(f["crt"]),
            }, 200
        except Exception as e:
            self._log_audit("local_ca_init", client_ip, cn, "", False, str(e))
            return {"status": "error", "error": str(e)}, 500

    def _normalize_sans(self, raw_sans: Any, common_name: str, profile: str) -> List[str]:
        items: List[str] = []
        if isinstance(raw_sans, list):
            parts = [str(x).strip() for x in raw_sans]
        else:
            parts = re.split(r"[\s,;]+", str(raw_sans or "").strip())
        for part in parts:
            if not part:
                continue
            if part.startswith("DNS:") or part.startswith("IP:"):
                items.append(part)
                continue
            try:
                ipaddress.ip_address(part)
                items.append(f"IP:{part}")
            except ValueError:
                if _DOMAIN_RE.match(part.lower()) or part.lower() == "localhost":
                    items.append(f"DNS:{part.lower()}")
        if profile in {"postgres-server", "internal-server"}:
            try:
                ipaddress.ip_address(common_name)
                entry = f"IP:{common_name}"
                if entry not in items:
                    items.insert(0, entry)
            except ValueError:
                if _DOMAIN_RE.match(common_name.lower()) or common_name.lower() == "localhost":
                    entry = f"DNS:{common_name.lower()}"
                    if entry not in items:
                        items.insert(0, entry)
            if profile == "postgres-server":
                for req in ("DNS:localhost", "IP:127.0.0.1"):
                    if req not in items:
                        items.append(req)
        return items

    def list_local_ca_certs(self) -> List[Dict[str, Any]]:
        """Lists all issued Local CA certificates from PostgreSQL."""
        rows: List[Dict[str, Any]] = []
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id, name, profile, common_name, sans_json, key_type, valid_days,
                               cert_path, key_path, p12_path, serial_hex, sha256_fingerprint,
                               not_before, not_after, revoked, revoked_at, install_dir, created_at
                        FROM ca.local_ca_certs
                        ORDER BY id DESC;
                        """
                    )
                    for r in cur.fetchall():
                        rows.append({
                            "id": r[0],
                            "name": r[1],
                            "profile": r[2],
                            "common_name": r[3],
                            "sans": r[4] or [],
                            "key_type": r[5],
                            "valid_days": r[6],
                            "cert_path": r[7],
                            "key_path": r[8],
                            "has_p12": bool(r[9] and Path(r[9]).is_file()),
                            "serial_hex": r[10],
                            "sha256_fingerprint": r[11],
                            "not_before": r[12],
                            "not_after": r[13],
                            "revoked": bool(r[14]),
                            "revoked_at": r[15].isoformat() if r[15] else None,
                            "install_dir": r[16] or f"~/.ssl/{r[1]}",
                            "created_at": r[17].isoformat() if r[17] else None,
                        })
        except Exception as e:
            logger.debug(f"Failed listing local CA certs: {e}")
        return rows

    def _get_local_ca_cert(self, cert_id: int) -> Optional[Dict[str, Any]]:
        for c in self.list_local_ca_certs():
            if c["id"] == int(cert_id):
                return c
        return None

    def get_local_ca_status(self, client_ip: str = "127.0.0.1") -> Dict[str, Any]:
        """Returns Local Root CA status, issued certs, and client IP CIDR status."""
        f = self._local_ca_files()
        ca_info = self._inspect_x509(f["crt"])
        ca_info["initialized"] = bool(f["key"].is_file() and f["crt"].is_file())
        ca_info["ca_crt_path"] = str(f["crt"])
        ca_info["crl_present"] = f["crl"].is_file()

        cfg = self._cert_cfg()
        return {
            "status": "success",
            "ca": ca_info,
            "base_domain": (cfg.get("base_domain") or "lab.holz.one").strip().lower(),
            "allowed_cidrs": cfg.get("allowed_cidrs", []),
            "client_ip": client_ip,
            "client_ip_allowed": self.is_ip_allowed_for_keys(client_ip),
            "certs": self.list_local_ca_certs(),
        }

    def issue_local_ca_cert(self, data: Dict[str, Any], client_ip: str = "127.0.0.1") -> Tuple[Dict[str, Any], int]:
        """Issues a leaf key + cert (and optional .p12) signed by the Local Root CA."""
        f = self._local_ca_files()
        if not (f["key"].is_file() and f["crt"].is_file()):
            _, code = self.init_local_ca(client_ip=client_ip)
            if code != 200:
                return {"status": "error", "error": "Failed to auto-initialize Local CA"}, 500
        elif not f["cnf"].is_file():
            self._write_local_ca_openssl_cnf("HomeLab Local Root CA")

        profile = str(data.get("profile", "app-auth")).strip().lower()
        if profile not in self._LOCAL_CA_PROFILES:
            return {"status": "error", "error": f"Unsupported profile '{profile}'"}, 400

        name = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(data.get("name", "")).strip()).strip("-.")
        if not name or not _APP_NAME_RE.match(name):
            return {"status": "error", "error": "Valid slug name is required (letters, digits, ., _, -)"}, 400

        common_name = str(data.get("common_name", "")).strip()
        if not common_name or len(common_name) > 128 or any(ch in common_name for ch in "\r\n/\\"):
            return {"status": "error", "error": "Valid Common Name (CN) is required"}, 400

        key_type = str(data.get("key_type", "ecdsa-p256")).strip().lower()
        if key_type not in {"ecdsa-p256", "rsa-2048", "rsa-4096"}:
            key_type = "ecdsa-p256"
        valid_days = max(1, min(3650, int(data.get("valid_days", 825) or 825)))
        sans = self._normalize_sans(data.get("sans", ""), common_name, profile)
        default_dir = "~/.postgresql" if profile == "postgres-client" else f"~/.ssl/{name}"
        install_dir = str(data.get("install_dir") or default_dir).strip()
        if not _SSL_PATH_RE.match(install_dir):
            return {"status": "error", "error": "Invalid install_dir path"}, 400
        p12_passphrase = str(data.get("p12_passphrase", "") or "")

        leaf_dir = f["certs"] / name
        os.makedirs(leaf_dir, exist_ok=True)
        os.chmod(leaf_dir, 0o700)

        key_path = leaf_dir / "privkey.pem"
        csr_path = leaf_dir / "request.csr"
        cert_path = leaf_dir / "cert.pem"
        fullchain_path = leaf_dir / "fullchain.pem"
        ext_path = leaf_dir / "ext.cnf"
        req_cnf_path = leaf_dir / "req.cnf"
        p12_path = leaf_dir / "bundle.p12"

        try:
            self._generate_private_key(key_path, key_type=key_type)

            req_cnf_path.write_text(
                f"[ req ]\ndistinguished_name = dn\nprompt = no\n\n[ dn ]\nO = HomeLab Local CA\nCN = {common_name}\n",
                encoding="utf-8",
            )
            proc_csr = subprocess.run(
                ["openssl", "req", "-new", "-key", str(key_path), "-out", str(csr_path), "-config", str(req_cnf_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            if proc_csr.returncode != 0:
                raise RuntimeError(proc_csr.stderr.strip() or "Failed generating CSR")

            if profile == "postgres-server" or profile == "internal-server":
                ku = "critical, digitalSignature, keyEncipherment"
                eku = "serverAuth"
            elif profile == "app-auth":
                ku = "critical, digitalSignature, keyEncipherment"
                eku = "clientAuth, serverAuth"
            else:  # postgres-client, browser-client
                ku = "critical, digitalSignature"
                eku = "clientAuth"

            ext_lines = [
                "[ leaf_ext ]",
                "basicConstraints = CA:FALSE",
                "subjectKeyIdentifier = hash",
                "authorityKeyIdentifier = keyid,issuer",
                f"keyUsage = {ku}",
                f"extendedKeyUsage = {eku}",
            ]
            if sans:
                ext_lines.append(f"subjectAltName = {','.join(sans)}")
            ext_path.write_text("\n".join(ext_lines) + "\n", encoding="utf-8")

            proc_sign = subprocess.run(
                [
                    "openssl",
                    "ca",
                    "-batch",
                    "-notext",
                    "-config",
                    str(f["cnf"]),
                    "-days",
                    str(valid_days),
                    "-in",
                    str(csr_path),
                    "-out",
                    str(cert_path),
                    "-extfile",
                    str(ext_path),
                    "-extensions",
                    "leaf_ext",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=20,
            )
            if proc_sign.returncode != 0:
                raise RuntimeError(proc_sign.stderr.strip() or "Failed signing certificate with Local CA")
            os.chmod(cert_path, 0o644)

            fullchain_path.write_text(
                cert_path.read_text(encoding="utf-8").strip() + "\n" + f["crt"].read_text(encoding="utf-8").strip() + "\n",
                encoding="utf-8",
            )
            os.chmod(fullchain_path, 0o644)

            p12_str = ""
            if profile == "browser-client" or bool(data.get("create_p12", False)):
                env = os.environ.copy()
                env["P12_PASS"] = p12_passphrase
                proc_p12 = subprocess.run(
                    [
                        "openssl",
                        "pkcs12",
                        "-export",
                        "-out",
                        str(p12_path),
                        "-inkey",
                        str(key_path),
                        "-in",
                        str(cert_path),
                        "-certfile",
                        str(f["crt"]),
                        "-name",
                        name,
                        "-passout",
                        "env:P12_PASS",
                    ],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=15,
                )
                if proc_p12.returncode != 0:
                    raise RuntimeError(proc_p12.stderr.strip() or "Failed exporting .p12 bundle")
                os.chmod(p12_path, 0o600)
                p12_str = str(p12_path)
            elif p12_path.exists():
                p12_path.unlink()

            for tmp_p in (csr_path, ext_path, req_cnf_path):
                if tmp_p.exists():
                    tmp_p.unlink()

            meta = self._inspect_x509(cert_path)
            serial_proc = subprocess.run(
                ["openssl", "x509", "-in", str(cert_path), "-noout", "-serial"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5,
            )
            serial_hex = serial_proc.stdout.strip().split("=", 1)[1] if "=" in serial_proc.stdout else ""

            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO ca.local_ca_certs
                            (name, profile, common_name, sans_json, key_type, valid_days,
                             cert_path, key_path, p12_path, serial_hex, sha256_fingerprint,
                             not_before, not_after, revoked, revoked_at, install_dir)
                        VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE, NULL, %s)
                        ON CONFLICT (name) DO UPDATE SET
                            profile=EXCLUDED.profile,
                            common_name=EXCLUDED.common_name,
                            sans_json=EXCLUDED.sans_json,
                            key_type=EXCLUDED.key_type,
                            valid_days=EXCLUDED.valid_days,
                            cert_path=EXCLUDED.cert_path,
                            key_path=EXCLUDED.key_path,
                            p12_path=EXCLUDED.p12_path,
                            serial_hex=EXCLUDED.serial_hex,
                            sha256_fingerprint=EXCLUDED.sha256_fingerprint,
                            not_before=EXCLUDED.not_before,
                            not_after=EXCLUDED.not_after,
                            revoked=FALSE,
                            revoked_at=NULL,
                            install_dir=EXCLUDED.install_dir
                        RETURNING id;
                        """,
                        (
                            name,
                            profile,
                            common_name,
                            json.dumps(sans),
                            key_type,
                            valid_days,
                            str(cert_path),
                            str(key_path),
                            p12_str,
                            serial_hex,
                            meta.get("sha256_fingerprint", ""),
                            meta.get("not_before", ""),
                            meta.get("not_after", ""),
                            install_dir,
                        ),
                    )
                    cert_id = cur.fetchone()[0]
                    conn.commit()

            self._log_audit("local_ca_issue", client_ip, f"{name} ({profile})", common_name, True, ",".join(sans))
            return {"status": "success", "cert": self._get_local_ca_cert(cert_id)}, 200
        except Exception as e:
            self._log_audit("local_ca_issue", client_ip, f"{name} ({profile})", common_name, False, str(e))
            return {"status": "error", "error": str(e)}, 500

    def revoke_local_ca_cert(self, cert_id: int, client_ip: str = "127.0.0.1") -> Tuple[Dict[str, Any], int]:
        """Revokes an issued Local CA certificate and regenerates CRL."""
        cert = self._get_local_ca_cert(cert_id)
        if not cert:
            return {"status": "error", "error": "Certificate not found"}, 404
        f = self._local_ca_files()
        try:
            cert_path = Path(cert["cert_path"])
            if cert_path.is_file() and f["cnf"].is_file():
                subprocess.run(
                    ["openssl", "ca", "-batch", "-config", str(f["cnf"]), "-revoke", str(cert_path)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=15,
                )
                self._regenerate_crl()
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE ca.local_ca_certs SET revoked=TRUE, revoked_at=CURRENT_TIMESTAMP WHERE id=%s;",
                        (int(cert_id),),
                    )
                    conn.commit()
            self._log_audit("local_ca_revoke", client_ip, cert["name"], cert["common_name"], True, "")
            return {"status": "success", "cert": self._get_local_ca_cert(cert_id)}, 200
        except Exception as e:
            return {"status": "error", "error": str(e)}, 500

    def delete_local_ca_cert(self, cert_id: int, client_ip: str = "127.0.0.1") -> Tuple[Dict[str, Any], int]:
        """Revokes (if active) and deletes a Local CA certificate record and files."""
        cert = self._get_local_ca_cert(cert_id)
        if not cert:
            return {"status": "error", "error": "Certificate not found"}, 404
        if not cert.get("revoked"):
            self.revoke_local_ca_cert(cert_id, client_ip=client_ip)
        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM ca.local_ca_certs WHERE id=%s;", (int(cert_id),))
                    conn.commit()
            leaf_dir = self._local_ca_files()["certs"] / cert["name"]
            if leaf_dir.is_dir():
                shutil.rmtree(leaf_dir, ignore_errors=True)
            self._log_audit("local_ca_delete", client_ip, cert["name"], cert["common_name"], True, "")
            return {"status": "success", "deleted": cert["name"]}, 200
        except Exception as e:
            return {"status": "error", "error": str(e)}, 500

    def get_local_ca_bundle(self, cert_id: int, fmt: str = "targz", client_ip: str = "127.0.0.1") -> Tuple[Optional[bytes], Dict[str, Any], int]:
        """Builds a CIDR-gated download archive (.tar.gz or .p12) for an issued Local CA cert."""
        if not self.is_ip_allowed_for_keys(client_ip):
            self._log_audit("local_ca_denied", client_ip, f"cert#{cert_id}", "", False, "Client IP outside certificates.allowed_cidrs")
            return None, {"status": "error", "error": f"Client IP ({client_ip}) outside certificates.allowed_cidrs"}, 403

        cert = self._get_local_ca_cert(cert_id)
        if not cert:
            return None, {"status": "error", "error": "Certificate not found"}, 404

        f = self._local_ca_files()
        leaf_dir = f["certs"] / cert["name"]
        if fmt == "p12":
            p12_file = leaf_dir / "bundle.p12"
            if not p12_file.is_file():
                return None, {"status": "error", "error": "No .p12 bundle generated for this certificate"}, 404
            self._log_audit("local_ca_download", client_ip, cert["name"], cert["common_name"], True, "format=p12")
            return p12_file.read_bytes(), {"filename": f"{cert['name']}.p12", "mime": "application/x-pkcs12"}, 200

        cert_path = Path(cert["cert_path"])
        key_path = Path(cert["key_path"])
        fullchain_path = leaf_dir / "fullchain.pem"
        if not (cert_path.is_file() and key_path.is_file() and f["crt"].is_file()):
            return None, {"status": "error", "error": "Certificate files missing on disk"}, 404

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for arc_name, src_path, mode in (
                ("ca.crt", f["crt"], 0o644),
                ("cert.pem", cert_path, 0o644),
                ("fullchain.pem", fullchain_path if fullchain_path.is_file() else cert_path, 0o644),
                ("privkey.pem", key_path, 0o600),
            ):
                data_bytes = src_path.read_bytes()
                ti = tarfile.TarInfo(name=arc_name)
                ti.size = len(data_bytes)
                ti.mode = mode
                ti.mtime = int(time.time())
                tar.addfile(ti, io.BytesIO(data_bytes))

        self._log_audit("local_ca_download", client_ip, cert["name"], cert["common_name"], True, "format=targz")
        return buf.getvalue(), {"filename": f"{cert['name']}-localca.tar.gz", "mime": "application/gzip"}, 200

    def create_local_ca_install_token(
        self,
        cert_id: int,
        install_dir: str = "",
        ttl_seconds: int = 600,
        max_uses: int = 3,
        client_ip: str = "127.0.0.1",
    ) -> Tuple[Dict[str, Any], int]:
        """Creates a short-lived install token for `curl <url>/local-ca/install.sh?token=... | bash`."""
        cert = self._get_local_ca_cert(cert_id)
        if not cert:
            return {"status": "error", "error": "Certificate not found"}, 404
        if cert.get("revoked"):
            return {"status": "error", "error": "Cannot create install command for a revoked certificate"}, 400

        ttl_seconds = max(60, min(86400, int(ttl_seconds or 600)))
        max_uses = max(1, min(20, int(max_uses or 3)))
        target_dir = (install_dir or cert.get("install_dir") or f"~/.ssl/{cert['name']}").strip()
        if not _SSL_PATH_RE.match(target_dir):
            return {"status": "error", "error": "Invalid install_dir path"}, 400

        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)

        try:
            with self.get_pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM ca.local_ca_install_tokens WHERE expires_at <= CURRENT_TIMESTAMP OR uses_count >= max_uses;")
                    cur.execute(
                        """
                        INSERT INTO ca.local_ca_install_tokens
                            (token_hash, cert_id, install_dir, expires_at, max_uses, created_by_ip)
                        VALUES (%s, %s, %s, %s, %s, %s);
                        """,
                        (token_hash, int(cert_id), target_dir, expires_at, max_uses, client_ip[:64]),
                    )
                    conn.commit()
            self._log_audit("local_ca_token", client_ip, cert["name"], cert["common_name"], True, f"ttl={ttl_seconds}s")
            return {
                "status": "success",
                "token": raw_token,
                "install_dir": target_dir,
                "expires_at": expires_at.isoformat(),
                "cert": cert,
            }, 200
        except Exception as e:
            return {"status": "error", "error": str(e)}, 500

    def render_client_install_script(
        self,
        server_base_url: str,
        token: str = "",
        client_ip: str = "127.0.0.1",
    ) -> Tuple[str, int]:
        """Renders a self-contained bash installer for `curl <url> | bash`."""
        f = self._local_ca_files()
        if not f["crt"].is_file():
            return "#!/usr/bin/env bash\necho '[ERROR] Local CA is not initialized on the server yet.' >&2\nexit 1\n", 404

        ca_b64 = base64.b64encode(f["crt"].read_bytes()).decode("ascii")
        cert_meta: Optional[Dict[str, Any]] = None
        cert_b64 = ""
        fullchain_b64 = ""
        key_b64 = ""
        default_dir = "~/.ssl/local-ca"
        cert_profile = "ca-only"
        cert_name = "local-ca"
        cert_cn = ""

        tok = (token or "").strip()
        if tok:
            if not self.is_ip_allowed_for_keys(client_ip):
                self._log_audit("local_ca_install_denied", client_ip, "install.sh", "", False, "Outside certificates.allowed_cidrs")
                return (
                    f"#!/usr/bin/env bash\necho '[ERROR] Client IP ({client_ip}) is outside certificates.allowed_cidrs.' >&2\nexit 1\n",
                    403,
                )
            token_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()
            try:
                with self.get_pg_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            SELECT cert_id, install_dir, expires_at, max_uses, uses_count
                            FROM ca.local_ca_install_tokens
                            WHERE token_hash = %s;
                            """,
                            (token_hash,),
                        )
                        row = cur.fetchone()
                        if not row:
                            return "#!/usr/bin/env bash\necho '[ERROR] Invalid or expired install token.' >&2\nexit 1\n", 404
                        cert_id, tok_dir, expires_at, max_uses, uses_count = row
                        if expires_at <= datetime.now(timezone.utc) or uses_count >= max_uses:
                            return "#!/usr/bin/env bash\necho '[ERROR] Install token expired or already consumed.' >&2\nexit 1\n", 410
                        cert_meta = self._get_local_ca_cert(cert_id)
                        if not cert_meta or cert_meta.get("revoked"):
                            return "#!/usr/bin/env bash\necho '[ERROR] Target certificate missing or revoked.' >&2\nexit 1\n", 404
                        cur.execute(
                            "UPDATE ca.local_ca_install_tokens SET uses_count = uses_count + 1 WHERE token_hash = %s;",
                            (token_hash,),
                        )
                        conn.commit()
            except Exception as e:
                return f"#!/usr/bin/env bash\necho '[ERROR] Server token lookup failed: {shlex.quote(str(e))}' >&2\nexit 1\n", 500

            leaf_dir = f["certs"] / cert_meta["name"]
            cert_path = Path(cert_meta["cert_path"])
            key_path = Path(cert_meta["key_path"])
            fullchain_path = leaf_dir / "fullchain.pem"
            if not (cert_path.is_file() and key_path.is_file()):
                return "#!/usr/bin/env bash\necho '[ERROR] Certificate files missing on CA host.' >&2\nexit 1\n", 404

            cert_b64 = base64.b64encode(cert_path.read_bytes()).decode("ascii")
            fullchain_b64 = base64.b64encode((fullchain_path if fullchain_path.is_file() else cert_path).read_bytes()).decode("ascii")
            key_b64 = base64.b64encode(key_path.read_bytes()).decode("ascii")
            default_dir = tok_dir or cert_meta.get("install_dir") or f"~/.ssl/{cert_meta['name']}"
            cert_profile = cert_meta["profile"]
            cert_name = cert_meta["name"]
            cert_cn = cert_meta["common_name"]
            self._log_audit("local_ca_install", client_ip, cert_name, cert_cn, True, f"profile={cert_profile}")

        has_bundle = "1" if tok else "0"
        auto_pg = "1" if cert_profile == "postgres-client" else "0"
        script = f"""#!/usr/bin/env bash
set -euo pipefail

# DuckLake Local CA Client Installer
# Generated by: {server_base_url}
# Profile     : {cert_profile} ({cert_name})

TARGET_DIR={shlex.quote(default_dir)}
INSTALL_SYSTEM=0
INSTALL_POSTGRES={auto_pg}
HAS_BUNDLE={has_bundle}
CERT_NAME={shlex.quote(cert_name)}
CERT_PROFILE={shlex.quote(cert_profile)}
CERT_CN={shlex.quote(cert_cn)}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dir)      TARGET_DIR="$2"; shift 2 ;;
        --system)   INSTALL_SYSTEM=1; shift ;;
        --postgres) INSTALL_POSTGRES=1; shift ;;
        -h|--help)
            echo "Usage: curl -fsSL {server_base_url}/local-ca/install.sh | bash -s -- [--dir ~/.ssl/app] [--system] [--postgres]"
            exit 0
            ;;
        *) echo "[WARN] Ignoring unknown option: $1" >&2; shift ;;
    esac
done

expand_dir() {{
    local p="$1"
    case "$p" in
        "~/"*) printf '%s/%s' "$HOME" "${{p#'~/'}}" ;;
        "~")   printf '%s' "$HOME" ;;
        *)     printf '%s' "$p" ;;
    esac
}}

DEST="$(expand_dir "$TARGET_DIR")"
mkdir -p "$DEST"
chmod 700 "$DEST" || true

CA_B64={shlex.quote(ca_b64)}
printf '%s' "$CA_B64" | base64 -d > "${{DEST}}/ca.crt"
chmod 644 "${{DEST}}/ca.crt"
echo "[OK] Installed Local Root CA certificate -> ${{DEST}}/ca.crt"

if [[ "$HAS_BUNDLE" == "1" ]]; then
    umask 077
    printf '%s' {shlex.quote(key_b64)} | base64 -d > "${{DEST}}/privkey.pem.tmp"
    mv -f "${{DEST}}/privkey.pem.tmp" "${{DEST}}/privkey.pem"
    chmod 600 "${{DEST}}/privkey.pem"
    umask 022
    printf '%s' {shlex.quote(cert_b64)} | base64 -d > "${{DEST}}/cert.pem"
    chmod 644 "${{DEST}}/cert.pem"
    printf '%s' {shlex.quote(fullchain_b64)} | base64 -d > "${{DEST}}/fullchain.pem"
    chmod 644 "${{DEST}}/fullchain.pem"
    echo "[OK] Installed certificate & private key (0600) -> ${{DEST}}/"
fi

if [[ "$INSTALL_POSTGRES" == "1" ]]; then
    PG_DIR="$HOME/.postgresql"
    mkdir -p "$PG_DIR"
    chmod 700 "$PG_DIR"
    cp -f "${{DEST}}/ca.crt" "${{PG_DIR}}/root.crt"
    chmod 644 "${{PG_DIR}}/root.crt"
    if [[ "$HAS_BUNDLE" == "1" ]]; then
        cp -f "${{DEST}}/cert.pem" "${{PG_DIR}}/postgresql.crt"
        chmod 644 "${{PG_DIR}}/postgresql.crt"
        umask 077
        cp -f "${{DEST}}/privkey.pem" "${{PG_DIR}}/postgresql.key"
        chmod 600 "${{PG_DIR}}/postgresql.key"
        umask 022
        echo "[OK] Linked PostgreSQL libpq mTLS client files -> $PG_DIR/{{root.crt,postgresql.crt,postgresql.key}}"
    else
        echo "[OK] Installed PostgreSQL root CA -> $PG_DIR/root.crt"
    fi
fi

if [[ "$INSTALL_SYSTEM" == "1" ]]; then
    install_sys_ca() {{
        if [[ -d /usr/local/share/ca-certificates ]]; then
            cp -f "${{DEST}}/ca.crt" /usr/local/share/ca-certificates/homelab-local-ca.crt
            update-ca-certificates
        elif [[ -d /etc/pki/ca-trust/source/anchors ]]; then
            cp -f "${{DEST}}/ca.crt" /etc/pki/ca-trust/source/anchors/homelab-local-ca.crt
            update-ca-trust extract
        else
            echo "[WARN] Unsupported system CA store directory; ca.crt remains in ${{DEST}}/ca.crt" >&2
        fi
    }}
    if [[ "$(id -u)" -eq 0 ]]; then
        install_sys_ca
        echo "[OK] Added Local Root CA to system trust store."
    elif command -v sudo >/dev/null 2>&1 && [[ -r /dev/tty ]]; then
        sudo bash -c "$(declare -f install_sys_ca); DEST=\\"\\$1\\"; install_sys_ca" _ "$DEST" < /dev/tty
        echo "[OK] Added Local Root CA to system trust store."
    else
        echo "[INFO] Run as root to trust system-wide: sudo cp ${{DEST}}/ca.crt /usr/local/share/ca-certificates/homelab-local-ca.crt && sudo update-ca-certificates"
    fi
fi
"""
        return script, 200

