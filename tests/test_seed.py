"""Integrity checks on the generated seed/universe.csv.

These assert the properties the schema enforces, so a bad seed fails here rather than
halfway through a database load.
"""

from __future__ import annotations

import re
from pathlib import Path

import pandas as pd
import pytest

from pricedb.identifiers import figi_valid, isin_valid
from pricedb.universe.mics import EXCHANGES, yahoo_symbol

SEED = Path("seed/universe.csv")

REQUIRED = [
    "slug", "composite_figi", "mic", "figi", "share_class_figi", "mic_segment", "isin",
    "symbol", "name", "type", "country", "currency", "price_unit", "timezone",
    "calendar", "yahoo_symbol", "stooq_symbol", "source_list",
]
NOT_NULL = ["slug", "composite_figi", "mic", "symbol", "name", "type", "currency",
            "price_unit", "timezone"]


@pytest.fixture(scope="module")
def uni() -> pd.DataFrame:
    if not SEED.exists():
        pytest.skip("seed/universe.csv not built yet")
    return pd.read_csv(SEED, dtype=str, keep_default_na=False, na_values=[""])


def test_columns_match_schema(uni):
    assert list(uni.columns) == REQUIRED


def test_not_null_columns_are_populated(uni):
    for col in NOT_NULL:
        missing = uni[uni[col].isna()]
        assert missing.empty, (
            f"{col} null in {len(missing)} rows, e.g. {missing.head(3).to_dict('records')}"
        )


def test_slug_is_unique_and_derived_from_the_natural_key(uni):
    assert uni["slug"].is_unique
    expected = (uni["composite_figi"] + "-" + uni["mic"]).str.lower()
    mismatched = uni[uni["slug"] != expected]
    assert mismatched.empty, mismatched.head(3).to_dict("records")
    assert (uni["slug"] == uni["slug"].str.lower()).all()


def test_natural_key_is_unique(uni):
    assert not uni.duplicated(subset=["composite_figi", "mic"]).any()


def test_composite_figi_is_structurally_valid(uni):
    bad = [f for f in uni["composite_figi"] if not figi_valid(f)]
    assert not bad, bad[:5]


def test_every_isin_present_is_valid(uni):
    present = uni[uni["isin"].notna()]
    bad = [i for i in present["isin"] if not isin_valid(i)]
    assert not bad, bad[:5]


def test_shared_isins_are_distinct_currency_lines(uni):
    """ISIN is not unique per venue: one fund may run two lines on one exchange in
    different trading currencies. Each must still be a distinct FIGI, and the pair must
    differ by currency — anything else is a genuine duplicate."""
    present = uni[uni["isin"].notna()]
    dupes = present[present.duplicated(subset=["isin", "mic"], keep=False)]
    for (isin, mic), grp in dupes.groupby(["isin", "mic"]):
        assert grp["composite_figi"].is_unique, f"{isin}/{mic} repeats a FIGI"
        assert grp["currency"].is_unique, f"{isin}/{mic} has two lines in one currency"


def test_mics_are_known(uni):
    unknown = sorted(set(uni["mic"]) - set(EXCHANGES))
    assert not unknown, unknown


def test_type_and_price_unit_domains(uni):
    assert set(uni["type"]) <= {"stock", "etf"}
    assert set(uni["price_unit"]) <= {"major", "minor"}


def test_currency_is_iso4217_shaped(uni):
    bad = [c for c in uni["currency"] if not re.fullmatch(r"[A-Z]{3}", str(c))]
    assert not bad, bad[:5]


def test_lse_shares_are_pence_and_lse_etfs_are_not(uni):
    """Rule 7, and the one venue where the unit is not a venue property.

    Ordinary LSE shares quote GBp, so `minor` is right for them and getting it wrong
    makes every converted price 100x small. LSE-listed **ETFs** quote GBP: measured on
    VWRL.L, whose close cross-checks to the same EUR value as the Xetra, Amsterdam and
    SIX lines of the same fund. This test used to assert `minor` for all of XLON, which
    was true only because the seed contained no genuine LSE ETF -- exactly the latency
    CLAUDE.md records. The invariant is per instrument type, not per venue."""
    lse = uni[uni["mic"] == "XLON"]
    if lse.empty:
        pytest.skip("no LSE rows in seed")
    shares = lse[lse["type"] == "stock"]
    assert (shares["price_unit"] == "minor").all(), \
        shares[shares["price_unit"] != "minor"]["symbol"].tolist()
    etfs = lse[lse["type"] == "etf"]
    assert (etfs["price_unit"] == "major").all(), \
        etfs[etfs["price_unit"] != "major"]["symbol"].tolist()
    # Pence remains an LSE-only convention in this universe.
    non_lse_minor = uni[(uni["mic"] != "XLON") & (uni["price_unit"] == "minor")]
    assert non_lse_minor.empty, non_lse_minor["mic"].unique().tolist()


def test_exchange_metadata_matches_the_mic(uni):
    for row in uni.itertuples(index=False):
        ex = EXCHANGES[row.mic]
        assert row.timezone == ex.timezone, row.slug
        assert row.country == ex.country, row.slug


def test_yahoo_symbol_is_consistent_with_ticker_and_mic(uni):
    mismatched = [
        (r.symbol, r.mic, r.yahoo_symbol)
        for r in uni.itertuples(index=False)
        if r.yahoo_symbol != yahoo_symbol(r.symbol, r.mic)
    ]
    assert not mismatched, mismatched[:5]


def test_cross_listings_are_linked_by_share_class(uni):
    """The brief's 'one ETF, many listings' case must be resolvable without ISIN."""
    groups = uni[uni["share_class_figi"].notna()].groupby("share_class_figi")
    multi = {k: sorted(v["slug"]) for k, v in groups if len(v) > 1}
    assert multi, "expected at least one cross-listed share class"
    for slugs in multi.values():
        assert len(set(slugs)) == len(slugs)


def test_yahoo_overrides_survive_a_universe_rebuild():
    """The override must live in the generator, not only in the committed CSV --
    otherwise `python -m pricedb.universe.build` silently reverts the fix."""
    from pricedb.universe.mics import YAHOO_OVERRIDES, YAHOO_SUFFIX, yahoo_symbol

    assert yahoo_symbol("NDA", "XCSE") == "NDA-DK.CO"
    # The same ticker on another venue must be untouched (XETR's NDA is Aurubis).
    assert yahoo_symbol("NDA", "XETR") == "NDA.DE"
    # Every override must actually differ from the plain derivation, or it is dead weight.
    for (ticker, mic), symbol in YAHOO_OVERRIDES.items():
        plain = f"{ticker.replace('.', '-')}{YAHOO_SUFFIX.get(mic, '')}"
        assert symbol != plain, f"{ticker}/{mic} override matches the derivation"
