"""Manual listing additions: sources.EXTRA_LISTINGS -> make_record -> universe.csv."""

from __future__ import annotations

import pandas as pd
import pytest

from pricedb.universe import add, sources
from pricedb.universe.build import make_record

ETP = {
    "composite_figi": "BBG0032423S3",
    "figi": "BBG0032423T2",
    "share_class_figi": "BBG003242134",
    "security_type": "ETP",
    "name": "VANG FTSE AW USDD",
}


def test_an_lse_etf_keeps_major_units_against_the_venue_default():
    """XLON defaults to `minor` because ordinary shares quote in pence. An LSE-listed
    ETF quotes GBP, and taking the venue default would store every price 100x small."""
    rec, rej = make_record(
        ticker="VWRL", mic="XLON", name="Vanguard FTSE All-World UCITS ETF",
        isin="IE00B3RBWM25", currency="GBP", source_list="manual",
        price_unit="major", info=ETP,
    )
    assert rej is None
    assert rec["price_unit"] == "major"
    assert rec["currency"] == "GBP"


def test_without_an_override_xlon_still_defaults_to_pence():
    """The override is opt-in: ordinary LSE shares must keep the venue convention."""
    rec, _ = make_record(
        ticker="ULVR", mic="XLON", name="Unilever", isin=None, currency=None,
        source_list="manual", info={"composite_figi": "BBG00KX1F0T8",
                                    "security_type": "Common Stock"},
    )
    assert rec["price_unit"] == "minor"


def test_securitytype_etp_classifies_as_etf_not_the_source_list():
    rec, _ = make_record(
        ticker="VWRL", mic="XLON", name="x", isin=None, currency="GBP",
        source_list="manual", price_unit="major", info=ETP,
    )
    assert rec["type"] == "etf"
    assert rec["slug"] == "bbg0032423s3-xlon"
    assert rec["yahoo_symbol"] == "VWRL.L"


def test_a_cross_listing_carries_the_share_class_of_its_siblings():
    """share_class_figi is what links VWRL on London to VGWL on Xetra (rule 4)."""
    rec, _ = make_record(
        ticker="VWRL", mic="XLON", name="x", isin="IE00B3RBWM25", currency="GBP",
        source_list="manual", price_unit="major", info=ETP,
    )
    assert rec["share_class_figi"] == "BBG003242134"
    assert rec["composite_figi"] != "BBG003BKXN63"  # distinct from the Xetra line


def test_an_invalid_isin_is_dropped_rather_than_stored():
    rec, rej = make_record(
        ticker="VWRL", mic="XLON", name="x", isin="IE00B3RBWM26", currency="GBP",
        source_list="manual", price_unit="major", info=ETP,
    )
    assert rec is not None and rec["isin"] is None
    assert rej["reason"].startswith("isin_invalid")


def test_an_unresolved_figi_refuses_rather_than_guessing():
    rec, rej = make_record(
        ticker="NOPE", mic="XLON", name="x", isin=None, currency=None,
        source_list="manual", info={},
    )
    assert rec is None and rej["reason"] == "no_figi"


def test_every_extra_listing_names_a_known_venue_and_parses():
    from pricedb.universe.mics import EXCHANGES
    for row in sources.EXTRA_LISTINGS:
        assert row["mic"] in EXCHANGES, row
        assert row["ticker"] and row["source_list"]
        assert row.get("price_unit") in (None, "major", "minor"), row


def test_pending_narrows_by_ticker_and_mic():
    assert len(add.pending("VWRL", "XLON")) == 1
    assert len(add.pending("VWRL", "XETR")) == 0
    assert len(add.pending("NOSUCH", None)) == 0


def test_add_is_idempotent_against_a_seed_that_already_has_the_slug(tmp_path, monkeypatch):
    """Re-running an add must not duplicate the row."""
    seed = tmp_path / "universe.csv"
    pd.DataFrame([{
        "slug": "bbg0032423s3-xlon", "composite_figi": "BBG0032423S3", "mic": "XLON",
        "figi": "BBG0032423T2", "share_class_figi": "BBG003242134", "mic_segment": "",
        "isin": "IE00B3RBWM25", "symbol": "VWRL", "name": "Vanguard FTSE All-World",
        "type": "etf", "country": "GB", "currency": "GBP", "price_unit": "major",
        "timezone": "Europe/London", "calendar": "XLON", "yahoo_symbol": "VWRL.L",
        "stooq_symbol": "vwrl.uk", "source_list": "manual",
    }]).to_csv(seed, index=False)
    monkeypatch.setattr(add, "SEED", seed)
    monkeypatch.setattr(add.figi, "resolve", lambda pairs, **kw: {p: ETP for p in pairs})
    before = seed.read_text()
    assert add.add("VWRL", "XLON", apply=True) == 0
    assert seed.read_text() == before


def test_add_refuses_a_symbol_mic_pair_held_by_another_slug(tmp_path, monkeypatch):
    """`instruments` is unique on (symbol, mic); an add that clashes would blow up at
    load time with a UniqueViolation, so it is refused here instead."""
    seed = tmp_path / "universe.csv"
    pd.DataFrame([{
        "slug": "bbg000different-xlon", "composite_figi": "BBG000DIFFERENT",
        "mic": "XLON", "figi": "", "share_class_figi": "", "mic_segment": "",
        "isin": "", "symbol": "VWRL", "name": "something else", "type": "etf",
        "country": "GB", "currency": "GBP", "price_unit": "major",
        "timezone": "Europe/London", "calendar": "XLON", "yahoo_symbol": "VWRL.L",
        "stooq_symbol": "vwrl.uk", "source_list": "manual",
    }]).to_csv(seed, index=False)
    monkeypatch.setattr(add, "SEED", seed)
    monkeypatch.setattr(add.figi, "resolve", lambda pairs, **kw: {p: ETP for p in pairs})
    before = seed.read_text()
    assert add.add("VWRL", "XLON", apply=True) == 1
    assert seed.read_text() == before


def test_a_dry_run_writes_nothing(tmp_path, monkeypatch):
    seed = tmp_path / "universe.csv"
    pd.DataFrame([{c: "" for c in (
        "slug,composite_figi,mic,figi,share_class_figi,mic_segment,isin,symbol,name,type,"
        "country,currency,price_unit,timezone,calendar,yahoo_symbol,stooq_symbol,"
        "source_list").split(",")}]).to_csv(seed, index=False)
    monkeypatch.setattr(add, "SEED", seed)
    monkeypatch.setattr(add.figi, "resolve", lambda pairs, **kw: {p: ETP for p in pairs})
    before = seed.read_text()
    add.add("VWRL", "XLON", apply=False)
    assert seed.read_text() == before


@pytest.mark.parametrize("row", sources.EXTRA_LISTINGS, ids=lambda r: f"{r['ticker']}.{r['mic']}")
def test_extra_listings_are_not_already_in_the_seed_under_another_identity(row):
    """A manual row must be a genuinely new listing, not a second copy of one the
    collectors already produced for the same venue."""
    uni = pd.read_csv("seed/universe.csv", dtype=str, keep_default_na=False)
    dupes = uni[(uni["symbol"].str.upper() == row["ticker"].upper())
                & (uni["mic"].str.upper() == row["mic"].upper())]
    assert len(dupes) <= 1, f"{row['ticker']}.{row['mic']} appears {len(dupes)} times"


HEADER = ("slug,composite_figi,mic,figi,share_class_figi,mic_segment,isin,symbol,name,"
          "type,country,currency,price_unit,timezone,calendar,yahoo_symbol,stooq_symbol,"
          "source_list")
EXISTING = ("bbg000b9xry4-xnas,BBG000B9XRY4,XNAS,BBG000B9XRY4,BBG001S5N8V8,,,AAPL,"
            "Apple Inc.,stock,US,USD,major,America/New_York,XNAS,AAPL,aapl.us,sp500")


@pytest.mark.parametrize("terminator", ["\r\n", "\n"])
def test_append_leaves_every_existing_byte_untouched(tmp_path, monkeypatch, terminator):
    """Rewriting the frame with to_csv re-emitted all 1,646 rows with a different line
    terminator, turning a one-row addition into a whole-file diff. The existing bytes
    must survive exactly, whichever terminator the seed uses."""
    seed = tmp_path / "universe.csv"
    original = (HEADER + terminator + EXISTING + terminator).encode()
    seed.write_bytes(original)
    monkeypatch.setattr(add, "SEED", seed)
    monkeypatch.setattr(add.figi, "resolve", lambda pairs, **kw: {p: ETP for p in pairs})

    assert add.add("VWRL", "XLON", apply=True) == 0

    written = seed.read_bytes()
    assert written.startswith(original), "existing bytes were rewritten"
    tail = written[len(original):]
    assert tail.endswith(terminator.encode())
    assert tail.count(terminator.encode()) == 1, "appended more than one line"
    assert b"VWRL" in tail and b"GBP,major" in tail

    after = pd.read_csv(seed, dtype=str, keep_default_na=False)
    assert len(after) == 2
    row = after[after["symbol"] == "VWRL"].iloc[0]
    assert row["price_unit"] == "major" and row["slug"] == "bbg0032423s3-xlon"


def test_append_adds_a_terminator_when_the_file_lacks_a_trailing_newline(
    tmp_path, monkeypatch
):
    seed = tmp_path / "universe.csv"
    seed.write_bytes((HEADER + "\r\n" + EXISTING).encode())  # no trailing newline
    monkeypatch.setattr(add, "SEED", seed)
    monkeypatch.setattr(add.figi, "resolve", lambda pairs, **kw: {p: ETP for p in pairs})
    add.add("VWRL", "XLON", apply=True)
    after = pd.read_csv(seed, dtype=str, keep_default_na=False)
    assert len(after) == 2, "the new row was glued onto the last existing one"
