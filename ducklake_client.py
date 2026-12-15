"""Compatibility shim: the client now lives in the ducklakehouse package.

    pip install ducklakehouse
    from ducklakehouse import DuckLakeClient
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from ducklakehouse.client import *  # noqa: E402,F401,F403
from ducklakehouse.client import DuckLakeClient, DuckLakeQueryResult  # noqa: E402,F401
