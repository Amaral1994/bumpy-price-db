"""Private archive for source data that must never be served.

Kibot forbids redistribution — *"the price data itself may not be sent to visitors or app
users"* — which is a description of `/v1/history`, and paying does not lift it. So a Kibot
series cannot travel the normal path: `backfill` writes into the bucket the read API is
bound to, and from there it is one handler away from being public.

This module is the other path. It fetches a symbol's three variants and writes the bytes
Kibot sent, plus a `meta.json`, into a **separate bucket with no Pages binding**. A
separate bucket and not a prefix, on purpose: the `HISTORY` binding grants a whole bucket,
so a `private/` prefix inside the served bucket would be a convention, and `assert_private`
below is a guarantee. That is the right strength for the only data here that is
contractually unservable.

It also solves a problem the normal path cannot. `ASTR` and `CBSX` have **no composite
FIGI and no share-class FIGI** (measured 26 Dec 2026), so rule 4 has nothing to key on and
0009's exception does not reach them — they cannot have a `slug`, and `slug` is the R2
object path. Archiving by **symbol** needs no identity at all, which is why this works
today while a served import does not. See `docs/KIBOT_DESIGN.md` §6.

Nothing here is wired into a scheduled workflow: the licence scope is two computers and CI
runners are neither.

    python -m pricedb.archive --symbol ASTR --symbol CBSX --store .data/kibot
    python -m pricedb.archive --symbol ASTR --store r2-raw
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from .sources.base import SourceError
from .sources.kibot import (
    VARIANTS,
    KibotSource,
    derive_splits,
    ratio_anomalies,
    ratio_series,
)
from .storage import ObjectStore, make_store

#: Object layout. `symbol`, not `slug`: an archived series has no identity to key on.
PREFIX = "kibot"
SCHEMA_VERSION = 1


def key_variant(symbol: str, variant: str) -> str:
    return f"{PREFIX}/{symbol.upper()}/{variant}.csv.gz"


def key_meta(symbol: str) -> str:
    return f"{PREFIX}/{symbol.upper()}/meta.json"


def assert_private(store: ObjectStore) -> None:
    """Refuse to archive into the bucket the read API can reach.

    The whole licence posture rests on these bytes being unreachable from the edge, and a
    misconfigured `R2_RAW_BUCKET` would quietly undo it while every test still passed.
    A `LocalStore` is fine: it is a directory on one of the two licensed machines.
    """
    bucket = getattr(store, "bucket", None)
    if bucket is None:
        return
    served = os.environ.get("R2_BUCKET")
    if served and bucket == served:
        raise RuntimeError(
            f"refusing to archive into {bucket!r}: that is R2_BUCKET, which the Pages "
            "function is bound to. Kibot data must not be reachable from the read API "
            "(docs/KIBOT_DESIGN.md §2). Set R2_RAW_BUCKET to a different bucket."
        )


def _gzip(data: bytes) -> bytes:
    """Deterministic gzip, so re-archiving an unchanged series produces identical bytes."""
    return gzip.compress(data, mtime=0)


@dataclass
class ArchiveResult:
    symbol: str
    status: str = "failed"
    error: str | None = None
    variants: dict[str, dict[str, object]] = field(default_factory=dict)
    splits: list[dict[str, str]] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    bytes_written: int = 0


def archive_symbol(
    source: KibotSource, store: ObjectStore, symbol: str
) -> ArchiveResult:
    """Fetch and archive one symbol's three variants. Three requests."""
    assert_private(store)
    symbol = symbol.upper()
    res = ArchiveResult(symbol=symbol)

    rows = source.fetch_all_variants(symbol)

    written = 0
    for variant in VARIANTS:
        body = source.raw.get((symbol, variant))
        if body is None:                     # pragma: no cover - fetch_all populates it
            raise SourceError(f"{symbol} [{variant}]: body not retained")
        payload = _gzip(body.encode("utf-8"))
        store.put(
            key_variant(symbol, variant),
            payload,
            content_type="text/csv",
            content_encoding="gzip",
        )
        written += len(payload)
        series = rows[variant]
        res.variants[variant] = {
            "rows": len(series),
            "first_date": series[0]["date"].isoformat(),
            "last_date": series[-1]["date"].isoformat(),
            "bytes": len(payload),
            # Because errors are HTTP 200, the body prefix is the forensic record of what
            # actually came back (handover §6).
            "body_prefix": body[:100],
        }

    # Splits from the split-only variant against unadjusted: exact, and unaffected by
    # dividends. See `derive_splits` for why the handover's fully-adjusted pairing is not
    # used here.
    splits = derive_splits(rows["split"], rows["unadjusted"], source=source.code)
    res.splits = [
        {"ex_date": a.ex_date.isoformat(), "ratio": str(a.ratio)} for a in splits
    ]
    res.checks = ratio_anomalies(ratio_series(rows["split"], rows["unadjusted"]))

    # Variant row counts are reported, never interpreted. A short variant usually means a
    # predecessor entity -- for ASTR the fully adjusted series begins at the merger while
    # the other two carry the pre-merger SPAC shell -- but asserting that in general is
    # the mistake `CLAUDE.md` records as "max(frame.index) is not evidence that a close
    # exists". The check compares every variant against the longest, because which one is
    # short is exactly what the handover got the wrong way round.
    longest = max(VARIANTS, key=lambda v: len(rows[v]))
    for variant in VARIANTS:
        delta = len(rows[longest]) - len(rows[variant])
        if not delta:
            continue
        res.checks.append(
            f"{variant} is {delta} row(s) shorter than {longest} and starts "
            f"{rows[variant][0]['date']} against {rows[longest][0]['date']}; "
            "check for a predecessor entity before trusting the deep end -- a served "
            "instrument would need a HISTORY_FLOOR entry"
        )

    meta = {
        "schema": SCHEMA_VERSION,
        "symbol": symbol,
        "source": source.code,
        "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "served": False,
        "licence": (
            "Kibot: internal use only. Redistribution forbidden -- these bytes must not "
            "reach the read API or any app user. See docs/KIBOT_DESIGN.md."
        ),
        "variants": res.variants,
        "splits": res.splits,
        "checks": res.checks,
    }
    payload = json.dumps(meta, indent=2, sort_keys=True).encode()
    store.put(key_meta(symbol), payload, content_type="application/json")
    written += len(payload)

    res.status = "ok"
    res.bytes_written = written
    return res


def archived_symbols(store: ObjectStore) -> set[str]:
    """Symbols already archived, derived from the store itself.

    `meta.json` is written last, after every variant, so its presence means the symbol
    finished -- the same trick as `backfill.completed_slugs`, and the reason resume works
    without a state file that a runner would discard.
    """
    out = set()
    for obj in store.list(f"{PREFIX}/"):
        parts = obj.key.split("/")
        if len(parts) == 3 and parts[2] == "meta.json":
            out.add(parts[1])
    return out


def run(
    symbols: list[str],
    *,
    store: ObjectStore,
    source: KibotSource | None = None,
    resume: bool = True,
) -> list[ArchiveResult]:
    """Archive each symbol serially, continuing past a failure (rule 12)."""
    assert_private(store)
    src = source or KibotSource()
    done = archived_symbols(store) if resume else set()

    results: list[ArchiveResult] = []
    for symbol in symbols:
        upper = symbol.upper()
        if upper in done:
            print(f"{upper}: already archived, skipping", flush=True)
            continue
        print(f"{upper}: fetching {len(VARIANTS)} variants...", flush=True)
        res = ArchiveResult(symbol=upper)
        try:
            res = archive_symbol(src, store, upper)
        except SourceError as exc:
            res.error = str(exc)
            print(f"{upper}: FAILED {exc}", flush=True)
        else:
            counts = ", ".join(
                f"{v}={res.variants[v]['rows']}" for v in VARIANTS
            )
            print(
                f"{upper}: ok ({counts}), {len(res.splits)} split(s), "
                f"{res.bytes_written:,} bytes",
                flush=True,
            )
            for note in res.checks:
                print(f"{upper}:   note: {note}", flush=True)
        results.append(res)
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--symbol", action="append", required=True, dest="symbols",
        help="Kibot ticker; repeatable. A handful only -- the licence does not cover "
             "bulk pulls (docs/KIBOT_DESIGN.md §2).",
    )
    ap.add_argument(
        "--store", default=".data/kibot",
        help="'r2-raw' for the private bucket, otherwise a local directory.",
    )
    ap.add_argument("--pause", type=float, default=2.0, help="Seconds between requests.")
    ap.add_argument(
        "--no-resume", action="store_true",
        help="Re-archive symbols that already have a meta.json.",
    )
    args = ap.parse_args()

    store = make_store(args.store)
    results = run(
        args.symbols,
        store=store,
        source=KibotSource(pause=args.pause),
        resume=not args.no_resume,
    )

    failed = [r for r in results if r.status != "ok"]
    print(json.dumps([asdict(r) for r in results], indent=2, default=str))
    if failed:
        print(f"\n{len(failed)} of {len(results)} failed", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
