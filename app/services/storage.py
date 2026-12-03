"""File storage abstraction. Keys are tenant-prefixed; callers never build filesystem paths."""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from sqlalchemy import select

from app.config import Settings, get_settings
from app.core.errors import NotFound
from app.database import session_scope
from app.models import FileBlob


class Storage(ABC):
    @abstractmethod
    def put(self, org_id: str, name: str, data: bytes) -> str: ...
    @abstractmethod
    def get(self, org_id: str, key: str) -> bytes: ...
    @abstractmethod
    def delete(self, org_id: str, key: str) -> None: ...


def _check_key(org_id: str, key: str) -> None:
    if not key.startswith(f"{org_id}/") or ".." in key or "\\" in key:
        raise NotFound("File not found.")  # cross-tenant or traversal attempt


class LocalStorage(Storage):
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, org_id: str, key: str) -> Path:
        _check_key(org_id, key)
        p = (self.root / key).resolve()
        if self.root not in p.parents:
            raise NotFound("File not found.")
        return p

    def put(self, org_id: str, name: str, data: bytes) -> str:
        key = f"{org_id}/{name}"
        p = self._path(org_id, key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return key

    def get(self, org_id: str, key: str) -> bytes:
        p = self._path(org_id, key)
        if not p.is_file():
            raise NotFound("File not found.")
        return p.read_bytes()

    def delete(self, org_id: str, key: str) -> None:
        p = self._path(org_id, key)
        p.unlink(missing_ok=True)


class DatabaseStorage(Storage):
    """Stores bytes in the app database: durable on platforms with ephemeral disks."""

    def put(self, org_id: str, name: str, data: bytes) -> str:
        key = f"{org_id}/{name}"
        with session_scope() as s:
            existing = s.scalar(select(FileBlob).where(FileBlob.key == key))
            if existing:
                existing.data = data
            else:
                s.add(FileBlob(org_id=org_id, key=key, data=data))
        return key

    def get(self, org_id: str, key: str) -> bytes:
        _check_key(org_id, key)
        with session_scope() as s:
            blob = s.scalar(select(FileBlob).where(FileBlob.key == key, FileBlob.org_id == org_id))
            if blob is None:
                raise NotFound("File not found.")
            return bytes(blob.data)

    def delete(self, org_id: str, key: str) -> None:
        _check_key(org_id, key)
        with session_scope() as s:
            blob = s.scalar(select(FileBlob).where(FileBlob.key == key, FileBlob.org_id == org_id))
            if blob:
                s.delete(blob)


def get_storage(settings: Settings | None = None) -> Storage:
    s = settings or get_settings()
    if s.STORAGE_BACKEND == "database":
        return DatabaseStorage()
    assert s.UPLOAD_DIR is not None
    return LocalStorage(s.UPLOAD_DIR)
