"""Minor-unit normalisation and row validation — rules 6 and 7.

Rule 7 is the most dangerous rule in the system: LSE quotes ordinary shares in pence
(GBp) but LSE-listed ETFs often quote in pounds (GBP). Measured 10 Dec 2026: SHEL.L and
ULVR.L report `GBp`, while VUSA.L reports `GBP`. Treating a venue as uniformly pence makes
every affected price 100x wrong in every converted currency variant, so the unit comes
from the *source's own currency string*, never from the exchange.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .models import DailyBar, SourceCurrency

# Provider strings denoting a hundredth of a currency, mapped to that currency's ISO code.
# Keyed upper-case; `parse_source_currency` decides minor-vs-major from the original case
# for the GBp/GBP pair, and treats these spellings as unambiguously minor.
MINOR_UNIT_TO_MAJOR: dict[str, str] = {"GBP": "GBP", "GBX": "GBP", "ZAC": "ZAR", "ILA": "ILS"}
ALWAYS_MINOR = {"GBX", "ILA", "ZAC"}

MINOR_DIVISOR = Decimal(100)


def parse_source_currency(raw: str | None) -> SourceCurrency | None:
    """Interpret a provider currency string, e.g. 'USD', 'GBp', 'GBX', 'ZAc', 'ILA'.

    Case is significant: 'GBp' is pence, 'GBP' is pounds. This single distinction is what
    keeps LSE ETFs from being divided by 100.
    """
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None

    # 'GBp' / 'ZAc' — trailing lowercase letter marks the minor unit.
    if len(s) == 3 and s[:2].isupper() and s[2].islower():
        major = MINOR_UNIT_TO_MAJOR.get(s.upper())
        if major:
            return SourceCurrency(major, "minor")

    upper = s.upper()
    if upper in ALWAYS_MINOR:
        return SourceCurrency(MINOR_UNIT_TO_MAJOR[upper], "minor")
    if len(upper) != 3 or not upper.isalpha():
        return None
    return SourceCurrency(upper, "major")


def to_major(value: Decimal | None, unit: str) -> Decimal | None:
    """Convert a quoted price to the major currency unit. MUST precede any FX conversion."""
    if value is None:
        return None
    return value / MINOR_DIVISOR if unit == "minor" else value


def normalise_bar(bar: DailyBar, unit: str) -> DailyBar:
    """Return `bar` with every price field expressed in the major unit."""
    if unit != "minor":
        return bar
    from dataclasses import replace

    return replace(
        bar,
        open=to_major(bar.open, unit),
        high=to_major(bar.high, unit),
        low=to_major(bar.low, unit),
        close=to_major(bar.close, unit),
        adj_close=to_major(bar.adj_close, unit),
    )


# --------------------------------------------------------------------------- validation


@dataclass(frozen=True, slots=True)
class Rejection:
    trade_date: object
    kind: str
    detail: str


JUMP_THRESHOLD = Decimal("0.5")   # rule 6: flag >50% day-over-day moves


def validate_series(bars: list[DailyBar]) -> tuple[list[DailyBar], list[Rejection]]:
    """Drop unusable rows and flag suspicious ones (rule 6).

    Dropped: non-positive close, high < low, negative volume. These can never be written.
    Flagged but KEPT: day-over-day moves above 50%. A real move must not be silently
    discarded, so it is surfaced for review instead (`data_flags.jump_gt_50pct`).
    """
    kept: list[DailyBar] = []
    rejected: list[Rejection] = []
    prev: Decimal | None = None

    for bar in bars:
        if bar.close is None or bar.close <= 0:
            rejected.append(Rejection(bar.trade_date, "zero_price", f"close={bar.close}"))
            continue
        if any(v is not None and v <= 0 for v in (bar.open, bar.high, bar.low)):
            rejected.append(Rejection(bar.trade_date, "zero_price", "non-positive o/h/l"))
            continue
        if bar.high is not None and bar.low is not None and bar.high < bar.low:
            rejected.append(
                Rejection(bar.trade_date, "negative_price", f"high {bar.high} < low {bar.low}")
            )
            continue
        if bar.volume is not None and bar.volume < 0:
            rejected.append(Rejection(bar.trade_date, "zero_volume", f"volume={bar.volume}"))
            continue

        if prev is not None and prev > 0:
            move = abs(bar.close - prev) / prev
            if move > JUMP_THRESHOLD:
                rejected.append(
                    Rejection(bar.trade_date, "jump_gt_50pct", f"{prev} -> {bar.close}")
                )
        kept.append(bar)
        prev = bar.close

    return kept, rejected


def is_fatal(kind: str) -> bool:
    """True when a rejection means the row was dropped, not merely flagged."""
    return kind != "jump_gt_50pct"
