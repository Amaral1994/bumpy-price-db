"""Value types crossing the adapter boundary.

Every price-bearing record carries `source`, so mixed-source data stays traceable
(rule 5). Prices are Decimal, not float: they are written to numeric(18,6) columns and
run through FX conversion chains where binary rounding would accumulate.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class DailyBar:
    trade_date: date
    close: Decimal
    open: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None
    adj_close: Decimal | None = None
    volume: int | None = None
    source: str = ""


@dataclass(frozen=True, slots=True)
class IntradayBar:
    ts: datetime
    close: Decimal
    open: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None
    volume: int | None = None
    source: str = ""


@dataclass(frozen=True, slots=True)
class Quote:
    price: Decimal
    as_of: datetime
    prev_close: Decimal | None = None
    market_state: str = "unknown"
    source: str = ""


@dataclass(frozen=True, slots=True)
class CorporateAction:
    kind: str                  # 'split' | 'dividend'
    ex_date: date
    ratio: Decimal | None = None      # splits: new/old
    amount: Decimal | None = None     # dividends: per share
    currency: str | None = None
    source: str = ""


@dataclass(frozen=True, slots=True)
class FxRate:
    base: str
    quote: str
    rate_date: date
    rate: Decimal
    source: str = ""


@dataclass(frozen=True, slots=True)
class SourceCurrency:
    """What the price source says its own numbers are denominated in.

    Yahoo reports 'GBp' for pence-quoted LSE lines, which is the signal rule 7 needs:
    `unit` is 'minor' when the source quotes a hundredth of `currency`.
    """

    currency: str
    unit: str                  # 'major' | 'minor'
