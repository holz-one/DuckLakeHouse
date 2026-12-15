"""Compatibility shim: the server now lives in ducklakehouse.server.app.

Existing systemd units run `gunicorn app:app` from this directory; that keeps working.
New installs use `ducklakehouse serve --gunicorn`.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from ducklakehouse.server.app import app, main  # noqa: E402,F401

if __name__ == "__main__":
    main()
