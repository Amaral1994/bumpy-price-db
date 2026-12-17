#!/usr/bin/env python3
"""Prove the R2 credentials and bucket actually work, before any job depends on them.

    set -a && . ./.env && set +a
    python scripts/check_r2.py

Does a real round trip through the same `R2Store` the jobs use: put, exists, get, list,
delete. The payload is a gzip member written exactly the way `history.py` writes one, so
this also proves the thing the read path depends on -- that the bytes come back byte for
byte, still compressed, rather than being transparently decompressed in transit.

Writes one small object under `_healthcheck/` and deletes it again. Nothing else in the
bucket is touched.
"""

from __future__ import annotations

import gzip
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from pricedb.storage.r2 import REQUIRED_ENV, R2Store  # noqa: E402

PAYLOAD = b'{"d":"2026-12-17","c":"1.23"}\n' * 64


def main() -> int:
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        print("Not configured. These are unset:", file=sys.stderr)
        for name in missing:
            print(f"  - {name}", file=sys.stderr)
        print("\nFill them in .env, then: set -a && . ./.env && set +a", file=sys.stderr)
        return 2

    bucket = os.environ["R2_BUCKET"]
    account = os.environ["R2_ACCOUNT_ID"]
    print(f"account {account[:8]}...  bucket {bucket}")

    body = gzip.compress(PAYLOAD, mtime=0)
    key = f"_healthcheck/{uuid.uuid4().hex}.ndjson.gz"
    failures: list[str] = []

    try:
        store = R2Store()
    except Exception as exc:  # noqa: BLE001
        print(f"\nFAIL  could not build the client: {exc}", file=sys.stderr)
        return 1

    try:
        stored = store.put(
            key, body, content_type="application/x-ndjson", content_encoding="gzip"
        )
        print(f"PASS  write          {stored.size} bytes -> {key}")
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL  write          {exc}", file=sys.stderr)
        print(
            "\nAn AccessDenied here means the API token lacks Object Read & Write, "
            "or is scoped to a different bucket.",
            file=sys.stderr,
        )
        return 1

    try:
        if store.exists(key):
            print("PASS  head")
        else:
            failures.append("head: object not found straight after a successful write")
            print("FAIL  head           not found")

        got = store.get(key)
        if got == body:
            print(f"PASS  read-back      {len(got)} bytes, byte-identical, still gzipped")
        elif got == PAYLOAD:
            failures.append(
                "read-back: the client decompressed the body in transit. The read path "
                "streams stored gzip members untouched (rule 10), so this must be "
                "disabled before P5."
            )
            print("FAIL  read-back      body came back DECOMPRESSED")
        elif got is None:
            failures.append("read-back: got nothing")
            print("FAIL  read-back      got nothing")
        else:
            failures.append(f"read-back: {len(got)} bytes back, expected {len(body)}")
            print(f"FAIL  read-back      {len(got)} bytes, expected {len(body)}")

        listed = [o.key for o in store.list("_healthcheck/")]
        if key in listed:
            print(f"PASS  list           {len(listed)} object(s) under _healthcheck/")
        else:
            failures.append("list: the object just written is not in the listing")
            print("FAIL  list           object not listed")
    finally:
        try:
            store._client.delete_object(Bucket=bucket, Key=key)  # noqa: SLF001
            print("PASS  delete         health-check object removed")
        except Exception as exc:  # noqa: BLE001
            print(f"WARN  delete         could not remove {key}: {exc}", file=sys.stderr)

    existing = store.list("history/")
    total = sum(o.size for o in existing)
    print(f"\nbucket now holds {len(existing)} object(s) under history/, {total / 1e6:.1f} MB")

    if failures:
        print("\nR2 is NOT ready:", file=sys.stderr)
        for line in failures:
            print(f"  - {line}", file=sys.stderr)
        return 1

    print("\nR2 is ready. Add the same four values to GitHub Secrets (docs/SETUP.md step 3).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
