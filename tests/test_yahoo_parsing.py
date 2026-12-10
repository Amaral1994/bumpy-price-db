"""Offline tests for the Yahoo adapter's value parsing.

The network-facing parts are exercised by the backfill; these cover the parsing that
turned out to matter, after a real crash on MB.MI (Mediobanca), whose adjusted close
Yahoo returns between -4.2e19 and +1.8e22 across 2,487 rows.
"""

from decimal import Decimal as D

import pytest

from pricedb.sources.yahoo import PRICE_MAX, _dec


def test_quantizes_away_float32_noise():
    """Yahoo returns float-backed values; 104.57250213623047 is noise, not precision."""
    assert _dec(104.57250213623047) == D("104.572502")
    assert _dec(342.8500061035156) == D("342.850006")


def test_strips_trailing_zeros_without_exponent_form():
    assert _dec(100.0) == D("100")
    assert str(_dec(100.0)) == "100"
    assert _dec(0.5) == D("0.5")


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), float("-inf"), "abc", {}])
def test_missing_and_junk_become_none(value):
    assert _dec(value) is None


@pytest.mark.parametrize("value", [0, 0.0, -1, -5.5, -4.247117429568491e19])
def test_non_positive_prices_are_rejected(value):
    """Rule 6: a negative adjusted close is not a price, so it is read as missing."""
    assert _dec(value) is None


@pytest.mark.parametrize("value", [1.8784445365868021e22, 1e12, 1e30])
def test_implausible_magnitudes_are_rejected(value):
    """These crashed the backfill before PRICE_MAX existed (decimal.InvalidOperation)."""
    assert _dec(value) is None
    assert D(str(value)) >= PRICE_MAX


def test_volume_bypasses_quantization():
    """Volume is a count: it must not be rounded to 6 decimal places or bounded as a price."""
    assert _dec(284105, quantize=False) == D("284105")
    assert _dec(0, quantize=False) == D("0")
