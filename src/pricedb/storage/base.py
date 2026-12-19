"""Object-store seam.

R2 is the system of record (rule 8), but nothing above this interface knows that. The
local implementation is what lets the whole backfill run and be verified without
credentials, and it is the same code path R2 takes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class StoredObject:
    key: str
    size: int
    etag: str | None = None


class ObjectStore(Protocol):
    def put(
        self, key: str, body: bytes, *, content_type: str, content_encoding: str | None = None
    ) -> StoredObject: ...

    def get(self, key: str) -> bytes | None: ...

    def exists(self, key: str) -> bool: ...

    def list(self, prefix: str) -> list[StoredObject]: ...

    # Only housekeeping deletes anything. History is append-and-rewrite; nothing in
    # the price path ever removes an object.
    def delete(self, key: str) -> bool: ...
