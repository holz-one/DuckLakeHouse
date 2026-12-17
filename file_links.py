"""
Signed links to Warehouse files.

Media players and <video> tags can't send an API key. A link names one file and a time after which it
stops working, and is signed with a secret that only this server has.
"""

import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote, urlencode

MAX_HOURS = 7 * 24


def _secret(config: Dict[str, Any]) -> bytes:
    path = Path(config["storage"]["db_cache_dir"]) / "file_links.key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
        with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            f.write(secrets.token_hex(32))
        try:
            os.link(tmp, path)  # both servers may get here at once: the first one wins
        except FileExistsError:
            pass
        finally:
            os.remove(tmp)
    return path.read_text().strip().encode()


def _sign(config: Dict[str, Any], store: str, path: str, expires: int, kind: str = "warehouse-file") -> str:
    message = "\n".join((kind, str(expires), store, path))
    return hmac.new(_secret(config), message.encode("utf-8", "surrogateescape"), hashlib.sha256).hexdigest()


def sign(config: Dict[str, Any], store: str, name: str, hours: float, kind: str) -> Tuple[int, str]:
    """(expires, signature). A signature for one kind of link does not work for another."""
    expires = int(time.time() + hours * 3600)
    return expires, _sign(config, store, name, expires, kind)


def make_link(config: Dict[str, Any], store: str, path: str, hours: float, download: bool = False) -> str:
    """The path and query of a link to a file of a store."""
    expires = int(time.time() + hours * 3600)
    query = {"store": store, "expires": expires, "signature": _sign(config, store, path, expires)}
    if download:
        query["download"] = 1
    return f"/warehouse/files/{quote(path, errors='surrogateescape')}?{urlencode(query)}"


def link_is_valid(config: Dict[str, Any], store: Optional[str], path: str, expires: Optional[str], signature: str,
                  kind: str = "warehouse-file") -> bool:
    if not store or not (expires or "").isascii() or not (expires or "").isdigit() or len(expires) > 12:
        return False
    expected = _sign(config, store, path, int(expires), kind)
    return hmac.compare_digest(expected.encode(), signature.encode("utf-8", "replace")) and int(expires) > time.time()
