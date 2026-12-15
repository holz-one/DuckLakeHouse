"""Locating the DuckLakeHouse configuration directory.

Resolution order for server.yaml:
  1. $DUCKLAKEHOUSE_CONFIG (path to a server.yaml file)
  2. $DUCKLAKEHOUSE_HOME/server.yaml
  3. ./server.yaml in the current working directory (the systemd unit sets this)
  4. /etc/ducklakehouse/server.yaml
The .env file is read from the same directory.
"""

import os
from pathlib import Path

DEFAULT_SYSTEM_DIR = Path("/etc/ducklakehouse")


def config_path() -> Path:
    explicit = os.getenv("DUCKLAKEHOUSE_CONFIG")
    if explicit:
        return Path(explicit).expanduser().resolve()
    home = os.getenv("DUCKLAKEHOUSE_HOME")
    if home:
        return (Path(home).expanduser() / "server.yaml").resolve()
    local = Path.cwd() / "server.yaml"
    if local.exists():
        return local.resolve()
    system = DEFAULT_SYSTEM_DIR / "server.yaml"
    if system.exists():
        return system
    return local.resolve()
