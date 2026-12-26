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
from pricedb.universe import sources
from pricedb.universe.mics import EXCHANGES, yahoo_symbol

SEED = Path("seed/universe.csv")

REQUIRED = [
    "slug", "composite_figi", "mic", "figi", "share_class_figi", "mic_segment", "isin",
    "symbol", "name", "type", "country", "currency", "price_unit", "timezone",
    "calendar", "yahoo_symbol", "stooq_symbol", "source_list",
]
NOT_NULL = ["slug", "mic", "symbol", "name", "type", "currency",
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
    """slug is '{key}-{mic}', where the key is normally the composite FIGI.

    Two documented exceptions, in order of preference. A row whose composite OpenFIGI has
    withdrawn keys on its **share class** (0009). A row where both have been withdrawn --
    measured on ASTR, and the only such row -- keys on its **ticker** (0014), which is
    weaker because exchanges reassign tickers; the slug stays immutable either way.
    """
    assert uni["slug"].is_unique
    key = (
        uni["composite_figi"]
        .fillna(uni["share_class_figi"])
        .fillna(uni["symbol"])
    )
    expected = (key + "-" + uni["mic"]).str.lower()
    mismatched = uni[uni["slug"] != expected]
    assert mismatched.empty, mismatched.head(3).to_dict("records")
    assert (uni["slug"] == uni["slug"].str.lower()).all()


def test_a_row_without_a_figi_is_keyed_on_a_unique_ticker_and_venue(uni):
    """Rule 4 as amended twice: every row carries an identity, even a withdrawn one.

    `slug` is an R2 object path, so a row needs something unique behind it. Where neither
    FIGI exists the key is `(symbol, mic)`, which Postgres already makes unique -- so the
    identity is exactly as unique as the slug it produces, and no weaker. What it is not
    is *stable*: a reassigned ticker would point a live listing at a dead series, which is
    why the set is expected to stay tiny and is listed by `check_db.py` on every run.
    """
    figiless = uni[uni["composite_figi"].isna() & uni["share_class_figi"].isna()]
    pairs = list(zip(figiless["symbol"], figiless["mic"], strict=True))
    assert len(set(pairs)) == len(pairs), "a FIGI-less row must key on a unique pair"
    # Deliberately pinned: widening this is a product decision, not a refactor.
    assert set(figiless["slug"]) == {"astr-xnas"}, sorted(figiless["slug"])


def test_natural_key_is_unique(uni):
    present = uni[uni["composite_figi"].notna()]
    assert not present.duplicated(subset=["composite_figi", "mic"]).any()


def test_composite_figi_is_structurally_valid(uni):
    bad = [f for f in uni["composite_figi"].dropna() if not figi_valid(f)]
    assert not bad, bad[:5]


def test_every_share_class_figi_present_is_structurally_valid(uni):
    """It carries a slug for the withdrawn-composite rows, so it cannot be junk."""
    bad = [f for f in uni["share_class_figi"].dropna() if not figi_valid(f)]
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
        key = grp["composite_figi"].fillna(grp["share_class_figi"])
        assert key.is_unique, f"{isin}/{mic} repeats a FIGI"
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


def test_lse_units_are_measured_per_instrument(uni):
    """Rule 7, and the one venue where the unit is a property of neither venue nor type.

    This assertion has now been wrong twice, each time by generalising from whatever the
    seed happened to contain:

      * ``minor`` for all of XLON -- true only while the seed held no LSE-listed ETF.
        Adding VWRL (GBP) broke it, exactly as CLAUDE.md predicted it would.
      * ``major`` for every XLON ETF -- generalised from VWRL *alone*. Measured 24 Dec
        2026 across 24 further London ETF lines: 14 quote GBP and **8 quote GBp**
        (SEMG, COMG, LSPX, CEUR, ISF, NASL, MSED, HMWO, JMRE), two quote USD.

    So there is no rule to assert beyond the real one: the unit comes from the source's
    own currency string, per instrument. What this test pins is that nothing *invented*
    it -- every XLON ETF must carry an explicit measured declaration in EXTRA_LISTINGS,
    never a venue default, because `price_unit` is served to the app and a wrong `minor`
    stores every price 100x small.
    """
    lse = uni[uni["mic"] == "XLON"]
    if lse.empty:
        pytest.skip("no LSE rows in seed")

    # Ordinary LSE shares really are pence, all 246 of them.
    shares = lse[lse["type"] == "stock"]
    assert (shares["price_unit"] == "minor").all(), \
        shares[shares["price_unit"] != "minor"]["symbol"].tolist()

    # Every LSE ETF's unit must be an explicit measurement, not a default.
    declared = {
        r["ticker"]: r["price_unit"]
        for r in sources.EXTRA_LISTINGS
        if r["mic"] == "XLON" and r.get("price_unit")
    }
    etfs = lse[lse["type"] == "etf"]
    undeclared = sorted(set(etfs["symbol"]) - set(declared))
    assert not undeclared, (
        f"LSE ETF(s) took the venue default instead of a measured unit: {undeclared}"
    )
    wrong = [
        s for s, u in zip(etfs["symbol"], etfs["price_unit"], strict=True)
        if u != declared[s]
    ]
    assert not wrong, f"seed unit disagrees with the measured declaration: {wrong}"

    # A minor unit only ever means pence here, whatever the row's type.
    minor = lse[lse["price_unit"] == "minor"]
    assert (minor["currency"] == "GBP").all(), \
        minor[minor["currency"] != "GBP"]["symbol"].tolist()

    # Pence remains an LSE-only convention in this universe.
    non_lse_minor = uni[(uni["mic"] != "XLON") & (uni["price_unit"] == "minor")]
    assert non_lse_minor.empty, non_lse_minor["mic"].unique().tolist()


def test_exchange_metadata_matches_the_mic(uni):
    for row in uni.itertuples(index=False):
        ex = EXCHANGES[row.mic]
        assert row.timezone == ex.timezone, row.slug
        assert row.country == ex.country, row.slug


def test_yahoo_symbol_is_consistent_with_ticker_and_mic(uni):
    """Where a Yahoo mapping exists it must be the generated one -- an edited CSV would
    be reverted by the next `universe.build` (the YAHOO_OVERRIDES lesson).

    A **blank** mapping is a different statement: Yahoo has no usable series for this
    listing, so EOD and intraday must not fetch it. Only a manually imported instrument
    may say that, and it still needs a `symbol`, which is what the import is keyed on.
    """
    present = uni[uni["yahoo_symbol"].notna()]
    mismatched = [
        (r.symbol, r.mic, r.yahoo_symbol)
        for r in present.itertuples(index=False)
        if r.yahoo_symbol != yahoo_symbol(r.symbol, r.mic)
    ]
    assert not mismatched, mismatched[:5]

    blank = uni[uni["yahoo_symbol"].isna()]
    assert blank["symbol"].notna().all(), blank.head(3).to_dict("records")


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
