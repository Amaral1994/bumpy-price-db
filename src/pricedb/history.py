"""R2 history object layout.

    history/{slug}/{currency}.full.ndjson.z      everything before the current year
    history/{slug}/{currency}.recent.ndjson.z    the current year
    history/{slug}/manifest.json

currency is 'native' plus each converted variant. The split exists so an EOD run rewrites
roughly 20 KB instead of the whole series.

Each part is a **raw deflate fragment**, not a standalone gzip file. It ends at a
Z_SYNC_FLUSH boundary — byte-aligned, with no final block — so the fragments concatenate
at the deflate level and the edge can frame them as **one gzip member**: a fixed 10-byte
header, the fragments, a 2-byte final block, and an 8-byte trailer taken from the
manifest. Still zero decompression at the edge (rules 10, 11), still a ~20 KB daily
rewrite, and the reader sees a single member.

That last part is why the format changed on 20 Dec 2026. The parts used to be two
standalone gzip members, which RFC 1952 does make a valid stream — but HTTP transport
decoders disagree about it. Measured on MSFT (10,272 rows): Node returned all of them,
**Chromium returned 10,029 and raised nothing**, curl returned 10,029 and exited 23. The
243 rows dropped were the current year. A format whose correctness depends on the
client's decoder looping over members is not a format a public API can serve.

The trailer's CRC is accumulated, not recomputed: `zlib.crc32(recent, crc_of_full)` is
the CRC of the concatenation, so an EOD run that rewrites `recent` never has to read
`full` to produce a correct trailer.

Rows are compact JSON arrays, built as text so Decimal values are written exactly and
never pass through a float:

    ["2024-01-02",185.64,186.95,185.01,185.64,185.64,42000000]
     date         open   high   low    close  adj     volume
"""

from __future__ import annotations

import json
import struct
import zlib
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from .models import DailyBar
from .storage.base import ObjectStore

NATIVE = "native"
CONTENT_TYPE = "application/x-ndjson"
MANIFEST_TYPE = "application/json"
# 2: deflate fragments framed as one gzip member (was: two standalone gzip members).
SCHEMA_VERSION = 2

# A gzip header with no name, no mtime and OS=unknown(3) -- the same ten bytes for every
# series, so the edge emits a constant rather than computing anything.
GZIP_HEADER = bytes([0x1F, 0x8B, 8, 0, 0, 0, 0, 0, 0, 3])
# BFINAL=1 with a fixed-Huffman end-of-block and nothing else: terminates the stream.
FINAL_BLOCK = b"\x03\x00"


def key_series(slug: str, currency: str, part: str) -> str:
    # `.z` rather than `.gz`: these are deflate fragments and are not gunzippable alone.
    return f"history/{slug}/{currency}.{part}.ndjson.z"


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


def deflate_fragment(data: bytes) -> bytes:
    """Compress to a raw deflate fragment that another fragment can be appended to.

    Z_SYNC_FLUSH closes the current block and pads to a byte boundary without emitting a
    final block, which is exactly what makes concatenation legal. Deterministic by
    construction -- raw deflate carries no timestamp at all, so unchanged bars compress
    to identical bytes and `eod.update_variant` can skip the PUT by comparison.
    """
    co = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    return co.compress(data) + co.flush(zlib.Z_SYNC_FLUSH)


def inflate_fragments(*fragments: bytes | None) -> bytes:
    """Decompress one or more concatenated fragments. Never runs at the edge."""
    joined = b"".join(f for f in fragments if f)
    if not joined:
        return b""
    # Raw window, and `eof` is deliberately not checked: a fragment has no final block,
    # so a well-formed one never reports the stream as finished.
    return zlib.decompressobj(-zlib.MAX_WBITS).decompress(joined)


def gzip_stream(fragments: bytes, crc32: int, isize: int) -> bytes:
    """Frame fragments as a single gzip member -- what the edge assembles, in Python.

    Only tests and local verification call this; the edge concatenates the same pieces
    as a stream without ever holding them.
    """
    return GZIP_HEADER + fragments + FINAL_BLOCK + struct.pack("<II", crc32, isize & 0xFFFFFFFF)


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
    # The gzip trailer the edge needs, and the running CRC an EOD run extends.
    crc32: int = 0
    isize: int = 0
    full_crc32: int = 0
    full_isize: int = 0
    full_rows: int = 0


def write_variant(
    store: ObjectStore, slug: str, currency: str, bars: list[DailyBar], *, boundary: int
) -> VariantSummary:
    """Write one currency variant's full/recent pair."""
    full, recent = split_by_year(bars, boundary)
    full_text, recent_text = encode_rows(full), encode_rows(recent)
    full_body = deflate_fragment(full_text)
    recent_body = deflate_fragment(recent_text)

    full_crc = zlib.crc32(full_text)
    store.put(key_series(slug, currency, "full"), full_body, content_type=CONTENT_TYPE)
    store.put(key_series(slug, currency, "recent"), recent_body, content_type=CONTENT_TYPE)
    return VariantSummary(
        currency=currency,
        rows=len(bars),
        first_date=bars[0].trade_date if bars else None,
        last_date=bars[-1].trade_date if bars else None,
        full_bytes=len(full_body),
        recent_bytes=len(recent_body),
        crc32=zlib.crc32(recent_text, full_crc),
        isize=len(full_text) + len(recent_text),
        full_crc32=full_crc,
        full_isize=len(full_text),
        full_rows=len(full),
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
                # The gzip trailer for full+recent. The edge appends these eight bytes
                # verbatim; its presence is also how a reader tells v2 from v1.
                "crc32": v.crc32,
                "isize": v.isize,
                "full": {
                    "key": key_series(slug, name, "full"),
                    "bytes": v.full_bytes,
                    "rows": v.full_rows,
                    # Lets an EOD run extend the CRC without reading `full` back.
                    "crc32": v.full_crc32,
                    "isize": v.full_isize,
                },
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
    full = store.get(key_series(slug, currency, "full"))
    recent = store.get(key_series(slug, currency, "recent"))
    if not full and not recent:
        return []
    return decode_rows(inflate_fragments(full, recent))
