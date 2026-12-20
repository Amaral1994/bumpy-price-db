"""Delete R2 history for slugs the universe no longer contains.

A slug is an R2 object path and is immutable (rule 4), so the normal state of affairs is
that nothing here ever runs. It exists because 15 seeded rows were keyed on the wrong
security -- `BA` on XLON held Boeing's FIGI while Yahoo's `BA.L` served BAE Systems --
and correcting an identity means retiring a slug and writing a new one. The old prefixes
are then orphans: real price data under a name that claims to be a company it is not.

**Derived, never typed.** The set to delete is computed as (slugs with history in R2)
minus (slugs in the seed), so this tool cannot be pointed at an arbitrary prefix and
cannot touch `jobs/` or `backups/`. A typo in a slug list is exactly the kind of mistake
that deletes the wrong decade of prices; there is no slug list to mistype.

It also cleans up **superseded parts**: `--superseded` deletes `*.ndjson.gz` objects
left behind by the 20 Dec 2026 move to deflate fragments. Derived the same way, and with
a stronger guarantee -- a `.gz` is deleted only where its `.z` replacement already sits
beside it, so the data has provably been rewritten before anything is removed.

Dry run by default. `--apply` is required to delete anything.
"""

from __future__ import annotations

import argparse
import sys

from .backfill import load_universe
from .storage import make_store
from .storage.base import ObjectStore

HISTORY_PREFIX = "history/"
# Standalone gzip members, as written before schema 2.
LEGACY_SUFFIX = ".ndjson.gz"
# Raw deflate fragments, as written since.
FRAGMENT_SUFFIX = ".ndjson.z"


def slugs_in_store(store: ObjectStore) -> dict[str, list[str]]:
    """Every slug with any object under `history/`, mapped to its keys.

    Enumerated from the object keys rather than from manifests on purpose: an instrument
    interrupted mid-backfill has data files and no manifest, and deriving the set from
    manifests would class it as an orphan and delete work in progress.
    """
    found: dict[str, list[str]] = {}
    for obj in store.list(HISTORY_PREFIX):
        rest = obj.key[len(HISTORY_PREFIX):]
        slug, _, tail = rest.partition("/")
        if not slug or not tail:
            continue
        found.setdefault(slug, []).append(obj.key)
    return found


def orphans(store: ObjectStore, known: set[str]) -> dict[str, list[str]]:
    return {s: keys for s, keys in slugs_in_store(store).items() if s not in known}


def superseded(store: ObjectStore) -> list[str]:
    """Legacy `.gz` parts whose `.z` replacement is already in the bucket.

    The pairing is the safety property: an instrument the re-backfill has not reached yet
    has no `.z`, so its `.gz` is not a candidate and its history keeps serving. Nothing
    here can delete the only copy of a series.
    """
    keys = {obj.key for obj in store.list(HISTORY_PREFIX)}
    return sorted(
        key for key in keys
        if key.endswith(LEGACY_SUFFIX)
        and key[: -len(LEGACY_SUFFIX)] + FRAGMENT_SUFFIX in keys
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pricedb.retire")
    ap.add_argument("--store", default="r2",
                    help='filesystem path, or "r2" for the bucket in the environment')
    ap.add_argument("--apply", action="store_true",
                    help="actually delete; without it nothing is removed")
    ap.add_argument("--superseded", action="store_true",
                    help="delete legacy .ndjson.gz parts that already have a .ndjson.z")
    args = ap.parse_args(argv)

    store = make_store(args.store)
    if args.superseded:
        return _clean_superseded(store, apply=args.apply)
    known = {r["slug"] for r in load_universe()}
    print(f"universe: {len(known)} slug(s)")
    found = slugs_in_store(store)
    print(f"r2:       {len(found)} slug(s) with history")

    extra = {s: k for s, k in found.items() if s not in known}
    if not extra:
        print("nothing to retire -- every stored slug is in the universe")
        return 0

    total = sum(len(k) for k in extra.values())
    print(f"\n{len(extra)} orphaned slug(s), {total} object(s):")
    for slug in sorted(extra):
        print(f"  {slug}  ({len(extra[slug])} objects)")

    if not args.apply:
        print("\nDRY RUN -- pass --apply to delete")
        return 0

    # A missing slug in the universe is the one thing that makes deletion safe, so refuse
    # if the universe failed to load rather than treating an empty set as "delete all".
    if not known:
        print("refusing: the universe loaded as empty", file=sys.stderr)
        return 1

    deleted = 0
    for slug in sorted(extra):
        for key in extra[slug]:
            if store.delete(key):
                deleted += 1
        print(f"  retired {slug}")
    print(f"\ndeleted {deleted}/{total} object(s)")
    return 0


def _clean_superseded(store: ObjectStore, *, apply: bool) -> int:
    stale = superseded(store)
    if not stale:
        print("nothing superseded -- no legacy part has a replacement beside it")
        return 0

    slugs = {k[len(HISTORY_PREFIX):].partition("/")[0] for k in stale}
    print(f"{len(stale)} superseded object(s) across {len(slugs)} slug(s)")
    for key in stale[:5]:
        print(f"  {key}")
    if len(stale) > 5:
        print(f"  ... and {len(stale) - 5} more")

    if not apply:
        print("\nDRY RUN -- pass --apply to delete")
        return 0

    deleted = sum(1 for key in stale if store.delete(key))
    print(f"\ndeleted {deleted}/{len(stale)} object(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
