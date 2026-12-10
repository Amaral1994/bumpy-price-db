import gzip
import json
from datetime import date
from decimal import Decimal as D

from pricedb.history import (
    NATIVE,
    decode_rows,
    encode_rows,
    gzip_bytes,
    key_series,
    read_series,
    split_by_year,
    write_manifest,
    write_variant,
)
from pricedb.models import DailyBar
from pricedb.storage.local import LocalStore


def series(years) -> list[DailyBar]:
    return [
        DailyBar(date(y, 1, 2), close=D(f"{100 + i}.5"), open=D("99"), high=D("101"),
                 low=D("98"), adj_close=D("100"), volume=1000 + i)
        for i, y in enumerate(years)
    ]


def test_rows_round_trip_without_touching_a_float():
    bars = series([2023, 2024])
    rows = decode_rows(encode_rows(bars))
    assert rows[0][0] == "2023-01-02"
    # Re-reading as Decimal from the text must be exact.
    assert D(str(rows[0][4])) == bars[0].close


def test_encode_emits_nulls_for_missing_fields():
    bars = [DailyBar(date(2024, 1, 2), close=D("10"))]
    line = encode_rows(bars).decode().strip()
    assert line == '["2024-01-02",null,null,null,10,null,null]'


def test_encode_is_empty_for_no_bars():
    assert encode_rows([]) == b""


def test_gzip_is_deterministic():
    """Identical content must produce identical bytes, or every EOD run burns R2 writes."""
    assert gzip_bytes(b"same") == gzip_bytes(b"same")


def test_concatenated_gzip_members_form_one_stream():
    """RFC 1952. This is what lets the edge stream full+recent with zero decompression."""
    a, b = gzip_bytes(b"first\n"), gzip_bytes(b"second\n")
    assert gzip.decompress(a + b) == b"first\nsecond\n"


def test_split_by_year():
    bars = series([2022, 2023, 2024, 2025])
    full, recent = split_by_year(bars, 2024)
    assert [b.trade_date.year for b in full] == [2022, 2023]
    assert [b.trade_date.year for b in recent] == [2024, 2025]


def test_write_variant_and_read_back_through_concatenation(tmp_path):
    store = LocalStore(tmp_path)
    bars = series([2022, 2023, 2024])
    summary = write_variant(store, "slug-x", NATIVE, bars, boundary=2024)

    assert summary.rows == 3
    assert summary.first_date == date(2022, 1, 2)
    assert summary.last_date == date(2024, 1, 2)
    assert store.exists(key_series("slug-x", NATIVE, "full"))
    assert store.exists(key_series("slug-x", NATIVE, "recent"))

    rows = read_series(store, "slug-x", NATIVE)
    assert [r[0] for r in rows] == ["2022-01-02", "2023-01-02", "2024-01-02"]


def test_empty_variant_still_writes_both_parts(tmp_path):
    store = LocalStore(tmp_path)
    summary = write_variant(store, "slug-y", NATIVE, [], boundary=2024)
    assert summary.rows == 0 and summary.first_date is None
    assert read_series(store, "slug-y", NATIVE) == []


def test_manifest_records_a_first_date_per_variant(tmp_path):
    """Converted variants start later than native, and the app must be able to see that."""
    store = LocalStore(tmp_path)
    native = write_variant(store, "s", NATIVE, series([1990, 2024]), boundary=2024)
    usd = write_variant(store, "s", "USD", series([1999, 2024]), boundary=2024)

    manifest = write_manifest(
        store, "s", symbol="X", native_currency="GBP", price_unit="minor",
        source="yahoo", variants={NATIVE: native, "USD": usd},
    )
    assert manifest["variants"][NATIVE]["first_date"] == "1990-01-02"
    assert manifest["variants"]["USD"]["first_date"] == "1999-01-02"
    assert manifest["price_unit"] == "minor"

    stored = json.loads(store.get("history/s/manifest.json"))
    assert stored == manifest
