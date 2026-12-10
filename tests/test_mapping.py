import pytest

from pricedb.universe.mics import (
    EXCHANGES,
    SUFFIX_MIC,
    YAHOO_SUFFIX,
    split_venue_suffix,
    yahoo_symbol,
)


def test_every_exchange_has_a_yahoo_suffix_entry():
    missing = sorted(set(EXCHANGES) - set(YAHOO_SUFFIX))
    assert not missing, f"no Yahoo suffix mapping for {missing}"


def test_suffix_mic_targets_are_known_exchanges():
    unknown = sorted({m for m in SUFFIX_MIC.values() if m not in EXCHANGES})
    assert not unknown, unknown


def test_lse_defaults_to_minor_units():
    # Rule 7: LSE quotes pence. Getting this wrong makes every LSE price 100x off.
    assert EXCHANGES["XLON"].price_unit == "minor"
    others = [e.mic for e in EXCHANGES.values() if e.price_unit == "minor"]
    assert others == ["XLON"]


@pytest.mark.parametrize(
    ("ticker", "mic", "expected"),
    [
        ("AAPL", "XNAS", "AAPL"),
        ("BRK.B", "XNYS", "BRK-B"),      # US share class -> dash
        ("BT.A", "XLON", "BT-A.L"),      # LSE share class -> dash, keeps venue suffix
        ("EUNL", "XETR", "EUNL.DE"),
        ("SHEL", "XLON", "SHEL.L"),
        ("NESN", "XSWX", "NESN.SW"),
        ("GALP", "XLIS", "GALP.LS"),
    ],
)
def test_yahoo_symbol(ticker, mic, expected):
    assert yahoo_symbol(ticker, mic) == expected


@pytest.mark.parametrize(
    ("raw", "fallback", "expected"),
    [
        ("RHM.DE", "XETR", ("RHM", "XETR")),
        ("AIR.PA", "XETR", ("AIR", "XPAR")),   # DAX page lists Airbus by its Paris line
        ("MT.AS", "XPAR", ("MT", "XAMS")),     # CAC page lists ArcelorMittal in Amsterdam
        ("BT.A", "XLON", ("BT.A", "XLON")),    # share class, not a venue
        ("HWDN", "XLON", ("HWDN", "XLON")),
    ],
)
def test_split_venue_suffix(raw, fallback, expected):
    assert split_venue_suffix(raw, fallback) == expected


def test_venue_suffix_roundtrips_to_the_same_yahoo_symbol():
    for raw, fallback in [("RHM.DE", "XETR"), ("AIR.PA", "XETR"), ("MT.AS", "XPAR")]:
        ticker, mic = split_venue_suffix(raw, fallback)
        assert yahoo_symbol(ticker, mic) == raw
