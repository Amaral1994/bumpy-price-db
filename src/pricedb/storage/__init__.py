"""Object-store selection.

`make_store("r2")` builds the R2 client from environment variables; anything else is
treated as a filesystem path. The two are interchangeable behind `ObjectStore`, which is
what lets the jobs be exercised end to end without credentials.
"""

from __future__ import annotations

from .base import ObjectStore, StoredObject
from .local import LocalStore

__all__ = ["LocalStore", "ObjectStore", "StoredObject", "make_store"]


def make_store(target: str) -> ObjectStore:
    if target == "r2":
        from .r2 import R2Store

        return R2Store()
    return LocalStore(target)
