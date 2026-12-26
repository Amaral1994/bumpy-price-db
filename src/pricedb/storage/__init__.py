"""Object-store selection.

`make_store("r2")` builds the R2 client from environment variables; anything else is
treated as a filesystem path. The two are interchangeable behind `ObjectStore`, which is
what lets the jobs be exercised end to end without credentials.

`make_store("r2-raw")` is a **different bucket**, for source data that must never be
served: Kibot forbids redistribution, so those bytes cannot sit in the bucket the Pages
function is bound to. A separate bucket rather than a prefix, because the binding grants a
whole bucket -- see `pricedb.archive` and `docs/KIBOT_DESIGN.md` §4.1.
"""

from __future__ import annotations

from .base import ObjectStore, StoredObject
from .local import LocalStore

__all__ = ["LocalStore", "ObjectStore", "StoredObject", "make_store"]


def make_store(target: str) -> ObjectStore:
    if target == "r2":
        from .r2 import R2Store

        return R2Store()
    if target == "r2-raw":
        import os

        from .r2 import R2Store

        bucket = os.environ.get("R2_RAW_BUCKET")
        if not bucket:
            raise RuntimeError(
                "R2_RAW_BUCKET is not set. The private archive needs a bucket of its "
                "own, separate from R2_BUCKET, which the read API is bound to."
            )
        return R2Store(bucket)
    return LocalStore(target)
