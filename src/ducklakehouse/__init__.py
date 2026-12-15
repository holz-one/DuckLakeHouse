"""DuckLakeHouse: DuckLake lakehouse server, warehouse, certificates and local AI for small clusters.

The base install only contains the zero-dependency REST client:

    from ducklakehouse import DuckLakeClient

Server roles are optional extras, e.g. ``pip install "ducklakehouse[server]"``.
"""

from ducklakehouse.client import DuckLakeClient, DuckLakeQueryResult

try:
    from importlib.metadata import PackageNotFoundError, version

    __version__ = version("ducklakehouse")
except PackageNotFoundError:  # running from a source checkout
    __version__ = "0.0.0.dev0"

__all__ = ["DuckLakeClient", "DuckLakeQueryResult", "__version__"]
