"""R2 history object layout.

    history/{slug}/{currency}.full.ndjson.gz     everything before the current year
    history/{slug}/{currency}.recent.ndjson.gz   the current year
    history/{slug}/manifest.json

currency is 'native' plus each converted variant. The split exists so an EOD run rewrites
roughly 2 KB instead of the whole series.

Concatenated gzip members form a single valid gzip stream (RFC 1952), so the read path
streams `full` and `recent` back to back with **zero decompression** — which is what keeps
the edge function inside its 10 ms CPU budget (rules 10, 11).

Rows are compact JSON arrays, built as text so Decimal values are written exactly and
never pass through a float:

    ["2024-01-02",185.64,186.95,185.01,185.64,185.64,42000000]
     date         open   high   low    close  adj     volume
"""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from .models import DailyBar
from .storage.base import ObjectStore

NATIVE = "native"
CONTENT_TYPE = "application/x-ndjson"
MANIFEST_TYPE = "application/json"
SCHEMA_VERSION = 1


def key_series(slug: str, currency: str, part: str) -> str:
    return f"history/{slug}/{currency}.{part}.ndjson.gz"


def key_manifest(slug: str) -> str:
    return f"history/{slug}/manifest.json"


def _num(value: Decimal | int | None) -> str:
    if value is None:
        return "null"
    if isinstance(value, int):
        return str(value)
    return format(value, "f")


def encode_rows(bars: list[DailyBar]) -> bytes:
    """NDJSON body for a series. One array per line, ascending by trade date."""
    lines = [
        "[" + ",".join(
            [
                f'"{b.trade_date.isoformat()}"',
                _num(b.open), _num(b.high), _num(b.low),
                _num(b.close), _num(b.adj_close), _num(b.volume),
            ]
        ) + "]"
        for b in bars
    ]
    return ("\n".join(lines) + "\n").encode() if lines else b""


def decode_rows(body: bytes) -> list[list[object]]:
    """Parse an NDJSON body. Used by the EOD merge and tests, never at the edge.

    `parse_float=Decimal` matters: plain json.loads would turn exactly-written decimals
    back into binary floats, so a read-modify-write cycle would corrupt stored prices.
    """
    return [
        json.loads(line, parse_float=Decimal)
        for line in body.decode().splitlines()
        if line.strip()
    ]


def rows_to_bars(rows: list[list[object]], *, source: str = "") -> list[DailyBar]:
    """Inverse of encode_rows, for the EOD read-modify-write of the recent member."""
    out = []
    for r in rows:
        out.append(
            DailyBar(
                trade_date=date.fromisoformat(str(r[0])),
                open=_as_dec(r[1]), high=_as_dec(r[2]), low=_as_dec(r[3]),
                close=_as_dec(r[4]), adj_close=_as_dec(r[5]),
                volume=int(r[6]) if r[6] is not None else None,
                source=source,
            )
        )
    return out


def _as_dec(value: object) -> Decimal | None:
    if value is None:
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def gzip_bytes(data: bytes) -> bytes:
    """Deterministic gzip: mtime=0 so identical content yields identical bytes.

    Without this every run would produce new bytes and burn R2 Class A writes on
    unchanged objects.
    """
    return gzip.compress(data, compresslevel=9, mtime=0)


def split_by_year(bars: list[DailyBar], boundary: int) -> tuple[list[DailyBar], list[DailyBar]]:
    """(before `boundary`, from `boundary` onward)."""
    full = [b for b in bars if b.trade_date.year < boundary]
    recent = [b for b in bars if b.trade_date.year >= boundary]
    return full, recent


@dataclass(frozen=True, slots=True)
class VariantSummary:
    currency: str
    rows: int
    first_date: date | None
    last_date: date | None
    full_bytes: int
    recent_bytes: int


def write_variant(
    store: ObjectStore, slug: str, currency: str, bars: list[DailyBar], *, boundary: int
) -> VariantSummary:
    """Write one currency variant's full/recent pair."""
    full, recent = split_by_year(bars, boundary)
    full_body = gzip_bytes(encode_rows(full))
    recent_body = gzip_bytes(encode_rows(recent))

    store.put(
        key_series(slug, currency, "full"), full_body,
        content_type=CONTENT_TYPE, content_encoding="gzip",
    )
    store.put(
        key_series(slug, currency, "recent"), recent_body,
        content_type=CONTENT_TYPE, content_encoding="gzip",
    )
    return VariantSummary(
        currency=currency,
        rows=len(bars),
        first_date=bars[0].trade_date if bars else None,
        last_date=bars[-1].trade_date if bars else None,
        full_bytes=len(full_body),
        recent_bytes=len(recent_body),
    )


def write_manifest(
    store: ObjectStore,
    slug: str,
    *,
    symbol: str,
    native_currency: str,
    price_unit: str,
    source: str,
    variants: dict[str, VariantSummary],
) -> dict:
    """Per-instrument manifest.

    Each variant records its own first_date: converted series start no earlier than the
    FX data (EUR rates begin 1999-01-04), so a stock with history from 1962 has decades
    less history once converted. API.md must surface this or charts silently truncate.
    """
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "slug": slug,
        "symbol": symbol,
        "native_currency": native_currency,
        "price_unit": price_unit,
        "source": source,
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "variants": {
            name: {
                "currency": v.currency,
                "rows": v.rows,
                "first_date": v.first_date.isoformat() if v.first_date else None,
                "last_date": v.last_date.isoformat() if v.last_date else None,
                "full": {"key": key_series(slug, name, "full"), "bytes": v.full_bytes},
                "recent": {"key": key_series(slug, name, "recent"), "bytes": v.recent_bytes},
            }
            for name, v in sorted(variants.items())
        },
    }
    # `updated_at` moves every run, so a byte comparison would never match. Compare
    # everything else: when an instrument's series did not change, neither did its
    # manifest in any way a reader can observe, and the PUT is a Class A write bought
    # for a changed timestamp nobody reads. One per instrument per run is ~1,650 a day.
    if not _manifest_differs(store, slug, manifest):
        return manifest

    store.put(
        key_manifest(slug),
        json.dumps(manifest, indent=1).encode(),
        content_type=MANIFEST_TYPE,
    )
    return manifest


def _manifest_differs(store: ObjectStore, slug: str, manifest: dict) -> bool:
    """Whether `manifest` says anything new, ignoring `updated_at`.

    Returns True when no manifest is stored yet -- a missing manifest must always be
    written, because its absence is exactly what marks an instrument as needing a retry
    (it is written last, after every variant).
    """
    body = store.get(key_manifest(slug))
    if body is None:
        return True
    try:
        stored = json.loads(body)
    except (ValueError, TypeError):
        return True
    return {k: v for k, v in stored.items() if k != "updated_at"} != {
        k: v for k, v in manifest.items() if k != "updated_at"
    }


def read_series(store: ObjectStore, slug: str, currency: str) -> list[list[object]]:
    """Read a full series by concatenating both members, mirroring the read path."""
    full = store.get(key_series(slug, currency, "full")) or b""
    recent = store.get(key_series(slug, currency, "recent")) or b""
    if not full and not recent:
        return []
    return decode_rows(gzip.decompress(full + recent))
