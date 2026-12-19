"""Filesystem-backed ObjectStore, used for development and tests."""

from __future__ import annotations

from pathlib import Path

from .base import StoredObject


class LocalStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        if key.startswith("/") or ".." in key.split("/"):
            raise ValueError(f"unsafe object key: {key!r}")
        return self.root / key

    def put(
        self, key: str, body: bytes, *, content_type: str, content_encoding: str | None = None
    ) -> StoredObject:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return StoredObject(key=key, size=len(body))

    def get(self, key: str) -> bytes | None:
        path = self._path(key)
        return path.read_bytes() if path.is_file() else None

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> bool:
        path = self._path(key)
        if not path.is_file():
            return False
        path.unlink()
        return True

    def list(self, prefix: str) -> list[StoredObject]:
        base = self._path(prefix)
        root = base if base.is_dir() else base.parent
        if not root.exists():
            return []
        out = []
        for p in sorted(root.rglob("*")):
            if p.is_file():
                key = str(p.relative_to(self.root))
                if key.startswith(prefix):
                    out.append(StoredObject(key=key, size=p.stat().st_size))
        return out
