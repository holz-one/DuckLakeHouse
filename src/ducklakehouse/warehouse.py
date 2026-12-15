"""
Raw-data warehouse spread over one or more stores (drives).

The warehouse is the bronze layer: raw files land here once and are read by the
lake. Each store is a directory, usually the mount point of one drive:

    warehouse:
      stores:
        - {name: fast,    path: /srv/nvme/Warehouse, default: true}
        - {name: bulk,    path: /srv/hdd1/Warehouse, require_mount: true}
        - {name: archive, path: /srv/hdd2/Warehouse, read_only: true, require_mount: true}
      project_stores:          # optional: where new files for a project go
        maildata: bulk

Without a ``warehouse.stores`` list, ``storage.warehouse_dir`` is used as a
single store named ``default`` (the previous behaviour).

``require_mount: true`` marks a store as unavailable when its path is on the
root filesystem, so an unmounted drive is never filled through its empty mount
point and its files are not pruned from the catalog while it is missing.
"""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

SKIP_SUFFIXES = (".tmp", ".part")


class WarehouseError(ValueError):
    """Raised for an unknown, read-only or unavailable store, or an unsafe path."""


def safe_join(base: Path, relative: str) -> Optional[Path]:
    """Join `relative` onto `base`, refusing anything that escapes `base`."""
    if relative is None:
        return None
    try:
        base_resolved = base.resolve()
        candidate = (base_resolved / str(relative).lstrip("/\\")).resolve()
        candidate.relative_to(base_resolved)
        return candidate
    except (ValueError, OSError):
        return None


@dataclass
class WarehouseStore:
    name: str
    path: Path
    read_only: bool = False
    default: bool = False
    require_mount: bool = False
    description: str = ""

    def available(self) -> bool:
        """True when the store directory exists (and is on its own drive if require_mount)."""
        if not self.path.is_dir():
            return False
        if self.require_mount:
            try:
                return os.stat(self.path).st_dev != os.stat("/").st_dev
            except OSError:
                return False
        return True

    def contains(self, path: Path) -> bool:
        try:
            Path(path).resolve().relative_to(self.path)
            return True
        except ValueError:
            return False

    def relative(self, path: Path) -> str:
        return str(Path(path).resolve().relative_to(self.path))

    def info(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "name": self.name,
            "path": str(self.path),
            "read_only": self.read_only,
            "default": self.default,
            "require_mount": self.require_mount,
            "description": self.description,
            "available": self.available(),
        }
        if data["available"]:
            usage = shutil.disk_usage(self.path)
            data.update(
                disk_total_bytes=usage.total,
                disk_free_bytes=usage.free,
                disk_used_bytes=usage.used,
            )
        return data


class Warehouse:
    """The set of configured stores plus the rules for choosing and finding files."""

    def __init__(self, stores: List[WarehouseStore], project_stores: Optional[Dict[str, str]] = None):
        if not stores:
            raise WarehouseError("At least one warehouse store is required")
        names = [s.name for s in stores]
        if len(names) != len(set(names)):
            raise WarehouseError(f"Duplicate warehouse store names: {names}")
        if not any(s.default for s in stores):
            stores[0].default = True
        self.stores = stores
        self.project_stores = {k: v for k, v in (project_stores or {}).items()}
        for project, store_name in self.project_stores.items():
            if store_name not in names:
                raise WarehouseError(f"project_stores[{project!r}] names unknown store {store_name!r}")

    # ------------------------------------------------------------------ setup
    @classmethod
    def from_config(cls, config: Dict[str, Any], create: bool = True) -> "Warehouse":
        wh_cfg = config.get("warehouse") or {}
        raw_stores = wh_cfg.get("stores") or []
        stores: List[WarehouseStore] = []
        if raw_stores:
            for entry in raw_stores:
                if not entry.get("name") or not entry.get("path"):
                    raise WarehouseError(f"Warehouse store needs a name and a path: {entry}")
                stores.append(
                    WarehouseStore(
                        name=str(entry["name"]),
                        path=Path(entry["path"]).expanduser().resolve(),
                        read_only=bool(entry.get("read_only", False)),
                        default=bool(entry.get("default", False)),
                        require_mount=bool(entry.get("require_mount", False)),
                        description=str(entry.get("description", "")),
                    )
                )
        else:
            legacy = config.get("storage", {}).get("warehouse_dir", "/srv/Warehouse")
            stores.append(WarehouseStore(name="default", path=Path(legacy).expanduser().resolve(), default=True))

        if create:
            for store in stores:
                # Never create the directory of a drive that must be mounted.
                if not store.require_mount and not store.read_only:
                    store.path.mkdir(parents=True, exist_ok=True)
        return cls(stores, wh_cfg.get("project_stores"))

    # ------------------------------------------------------------- selection
    @property
    def default(self) -> WarehouseStore:
        return next(s for s in self.stores if s.default)

    @property
    def names(self) -> List[str]:
        return [s.name for s in self.stores]

    def get(self, name: str) -> WarehouseStore:
        for store in self.stores:
            if store.name == name:
                return store
        raise WarehouseError(f"Unknown warehouse store '{name}'. Stores: {self.names}")

    def available_stores(self) -> List[WarehouseStore]:
        return [s for s in self.stores if s.available()]

    def ordered(self) -> List[WarehouseStore]:
        """Default store first, then the rest in configured order."""
        return [self.default] + [s for s in self.stores if not s.default]

    def store_for_project(self, project_id: Optional[str]) -> WarehouseStore:
        if project_id and project_id in self.project_stores:
            return self.get(self.project_stores[project_id])
        return self.default

    def writable_store(self, store_name: Optional[str] = None, project_id: Optional[str] = None) -> WarehouseStore:
        store = self.get(store_name) if store_name else self.store_for_project(project_id)
        if store.read_only:
            raise WarehouseError(f"Warehouse store '{store.name}' is read-only")
        if not store.available():
            raise WarehouseError(f"Warehouse store '{store.name}' is not available (is {store.path} mounted?)")
        return store

    def store_of(self, path: Path) -> Optional[WarehouseStore]:
        # Longest path first, in case one store is nested inside another.
        for store in sorted(self.stores, key=lambda s: len(str(s.path)), reverse=True):
            if store.contains(path):
                return store
        return None

    # ---------------------------------------------------------------- lookup
    def resolve(self, store: WarehouseStore, relative: str) -> Optional[Path]:
        return safe_join(store.path, relative)

    def locate(self, ref: str, store_name: Optional[str] = None) -> Optional[Tuple[WarehouseStore, Path]]:
        """Find an existing file by relative path, then by exact file name.

        With `store_name`, only that store is searched. Names are compared
        literally (no glob patterns), so a caller cannot match arbitrary files.
        """
        stores = [self.get(store_name)] if store_name else self.ordered()
        stores = [s for s in stores if s.available()]
        for store in stores:
            candidate = self.resolve(store, ref)
            if candidate and candidate.is_file():
                return store, candidate
        name = Path(str(ref)).name
        if not name or name != str(ref).strip("/"):
            return None
        for store in stores:
            for path in self._walk(store):
                if path.name == name:
                    return store, path
        return None

    def iter_files(self) -> Iterator[Tuple[WarehouseStore, Path]]:
        for store in self.available_stores():
            for path in self._walk(store):
                yield store, path

    @staticmethod
    def _walk(store: WarehouseStore) -> Iterator[Path]:
        for root, dirs, files in os.walk(store.path):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for fname in sorted(files):
                if fname.startswith(".") and fname != ".env":
                    continue
                if fname.endswith(SKIP_SUFFIXES):
                    continue
                path = Path(root) / fname
                if path.is_file():
                    yield path

    # --------------------------------------------------------------- moving
    def move(self, ref: str, to_store: str, from_store: Optional[str] = None) -> Tuple[Path, Path]:
        """Move a file to the same relative path in another store. Returns (old, new)."""
        found = self.locate(ref, from_store)
        if not found:
            raise WarehouseError(f"File '{ref}' not found in the warehouse")
        src_store, src = found
        if src_store.read_only:
            raise WarehouseError(f"Warehouse store '{src_store.name}' is read-only")
        dst_store = self.writable_store(to_store)
        if dst_store.name == src_store.name:
            raise WarehouseError(f"File is already in store '{to_store}'")
        dst = self.resolve(dst_store, src_store.relative(src))
        if dst is None:
            raise WarehouseError("Invalid destination path")
        if dst.exists():
            raise WarehouseError(f"'{src_store.relative(src)}' already exists in store '{to_store}'")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return src, dst
