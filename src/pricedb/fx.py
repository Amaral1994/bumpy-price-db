"""FX rate lookup and series conversion.

Frankfurter publishes EUR-base reference rates on ECB business days, so a rate must be
carried forward to cover exchange trading days the ECB did not publish on. Crosses are
computed from the EUR base rather than stored.

Rule 7: prices must already be in their major unit before anything here runs.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext

from .models import DailyBar, FxRate

QUANT = Decimal("0.000001")


class RateTable:
    """EUR-base daily rates with as-of (forward-filled) lookup."""

    def __init__(self, rates: list[FxRate]) -> None:
        self._series: dict[str, tuple[list[date], list[Decimal]]] = {}
        by_ccy: dict[str, list[FxRate]] = {}
        for r in rates:
            if r.base != "EUR":
                raise ValueError(f"RateTable expects EUR-base rates, got {r.base}")
            by_ccy.setdefault(r.quote, []).append(r)
        for ccy, rs in by_ccy.items():
            rs.sort(key=lambda r: r.rate_date)
            self._series[ccy] = ([r.rate_date for r in rs], [r.rate for r in rs])

    @property
    def currencies(self) -> set[str]:
        return set(self._series) | {"EUR"}

    def first_date(self, ccy: str) -> date | None:
        if ccy == "EUR":
            return None
        s = self._series.get(ccy)
        return s[0][0] if s else None

    def eur_to(self, ccy: str, on: date) -> Decimal | None:
        """EUR -> ccy on `on`, carrying the last published rate forward."""
        if ccy == "EUR":
            return Decimal(1)
        series = self._series.get(ccy)
        if not series:
            return None
        days, values = series
        idx = bisect_right(days, on)
        return values[idx - 1] if idx else None

    def cross(self, frm: str, to: str, on: date) -> Decimal | None:
        """Rate converting one unit of `frm` into `to`, via the EUR base."""
        if frm == to:
            return Decimal(1)
        a = self.eur_to(frm, on)
        b = self.eur_to(to, on)
        if a is None or b is None or a == 0:
            return None
        with localcontext() as ctx:
            ctx.prec = 28
            return b / a


def convert_series(
    bars: list[DailyBar], table: RateTable, frm: str, to: str
) -> tuple[list[DailyBar], list[date]]:
    """Convert a native-currency series into `to`.

    Returns (converted bars, dates dropped for want of a rate). Converted history is
    therefore shorter than native history whenever the series predates the rate data —
    EUR rates begin 1999-01-04 — which is why every variant carries its own first_date.
    """
    if frm == to:
        return list(bars), []

    out: list[DailyBar] = []
    skipped: list[date] = []
    for bar in bars:
        rate = table.cross(frm, to, bar.trade_date)
        if rate is None:
            skipped.append(bar.trade_date)
            continue
        out.append(
            replace(
                bar,
                open=_mul(bar.open, rate),
                high=_mul(bar.high, rate),
                low=_mul(bar.low, rate),
                close=_mul(bar.close, rate),
                adj_close=_mul(bar.adj_close, rate),
            )
        )
    return out, skipped


def _mul(value: Decimal | None, rate: Decimal) -> Decimal | None:
    if value is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        return (value * rate).quantize(QUANT)
