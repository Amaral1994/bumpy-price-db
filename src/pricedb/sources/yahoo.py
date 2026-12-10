"""Yahoo Finance adapter (primary source).

Pinned to yfinance >=1.8 with curl_cffi >=0.17: the 429s are mostly Yahoo fingerprinting
`python-requests`, not request volume, and curl_cffi's Chrome impersonation is the actual
fix. Jittered backoff is kept anyway because throttling does still happen under load.

`history(auto_adjust=False, actions=True)` returns raw Close *and* Adj Close plus
dividends and splits in one request, so one call covers history and corporate actions.
"""

from __future__ import annotations

import random
import time
import warnings
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, localcontext

from ..models import CorporateAction, DailyBar, IntradayBar, Quote, SourceCurrency
from ..normalise import parse_source_currency
from .base import PriceSource, SourceError, TemporarySourceError

_THROTTLE_HINTS = ("429", "too many requests", "rate limit", "timed out", "temporarily")


PRICE_PLACES = Decimal("0.000001")   # matches numeric(18,6) in the schema

# No listed instrument trades at 1e12 per share. Yahoo's adjusted close can explode on
# long pre-redenomination series: MB.MI (Mediobanca) returns Adj Close between -4.2e19 and
# +1.8e22 across 2,487 rows. Those are not prices, so they are read as missing (rule 6)
# rather than crashing the run or being stored.
PRICE_MAX = Decimal("1e12")


def _dec(value: object, *, quantize: bool = True) -> Decimal | None:
    """Convert a pandas cell to Decimal, treating NaN/None/non-finite as missing.

    Yahoo returns float32-backed values, so a raw str() yields noise like
    104.57250213623047. Quantizing to the schema's 6 decimal places and dropping trailing
    zeros keeps the stored value honest and the NDJSON small.
    """
    if value is None:
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not d.is_finite():
        return None
    if not quantize:
        return d
    if d <= 0 or d >= PRICE_MAX:
        return None
    try:
        with localcontext() as ctx:
            ctx.prec = 40
            quantized = d.quantize(PRICE_PLACES)
    except (InvalidOperation, ArithmeticError):
        return None
    text = format(quantized, "f").rstrip("0").rstrip(".")
    return Decimal(text or "0")


class YahooSource(PriceSource):
    code = "yahoo"

    def __init__(self, *, attempts: int = 4, base_delay: float = 2.0) -> None:
        self.attempts = attempts
        self.base_delay = base_delay

    # ------------------------------------------------------------------ internals

    def _retry(self, what: str, fn):
        last: Exception | None = None
        for attempt in range(self.attempts):
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    return fn()
            except Exception as exc:  # yfinance raises a wide variety of types
                last = exc
                text = f"{type(exc).__name__}: {exc}".lower()
                retryable = any(h in text for h in _THROTTLE_HINTS)
                if not retryable or attempt == self.attempts - 1:
                    break
                delay = self.base_delay * (2**attempt) * random.uniform(0.6, 1.4)
                time.sleep(delay)
        msg = f"{what}: {type(last).__name__}: {last}"
        if last is not None and any(h in str(last).lower() for h in _THROTTLE_HINTS):
            raise TemporarySourceError(msg) from last
        raise SourceError(msg) from last

    def _frame(self, symbol: str, period: str = "max"):
        import yfinance as yf

        return self._retry(
            f"history({symbol})",
            lambda: yf.Ticker(symbol).history(
                period=period, auto_adjust=False, actions=True, raise_errors=True
            ),
        )

    # ------------------------------------------------------------------ P2 surface

    def get_daily_history(
        self, symbol: str, *, start: date | None = None, end: date | None = None
    ) -> list[DailyBar]:
        frame = self._frame(symbol)
        if frame is None or frame.empty:
            raise SourceError(f"no history for {symbol}")

        bars: list[DailyBar] = []
        for ts, row in frame.iterrows():
            trade_date = ts.date() if hasattr(ts, "date") else ts
            if start and trade_date < start:
                continue
            if end and trade_date > end:
                continue
            close = _dec(row.get("Close"))
            if close is None:
                continue          # rule 6: a missing close is not a row
            volume = _dec(row.get("Volume"), quantize=False)
            bars.append(
                DailyBar(
                    trade_date=trade_date,
                    open=_dec(row.get("Open")),
                    high=_dec(row.get("High")),
                    low=_dec(row.get("Low")),
                    close=close,
                    adj_close=_dec(row.get("Adj Close")),
                    volume=int(volume) if volume is not None else None,
                    source=self.code,
                )
            )
        bars.sort(key=lambda b: b.trade_date)
        return bars

    def get_corporate_actions(self, symbol: str) -> list[CorporateAction]:
        frame = self._frame(symbol)
        if frame is None or frame.empty:
            return []

        out: list[CorporateAction] = []
        for ts, row in frame.iterrows():
            ex_date = ts.date() if hasattr(ts, "date") else ts
            div = _dec(row.get("Dividends"))
            if div is not None and div > 0:
                out.append(
                    CorporateAction("dividend", ex_date, amount=div, source=self.code)
                )
            split = _dec(row.get("Stock Splits"))
            if split is not None and split > 0:
                out.append(CorporateAction("split", ex_date, ratio=split, source=self.code))
        return out

    def get_source_currency(self, symbol: str) -> SourceCurrency | None:
        """Yahoo's own currency string. 'GBp' here is what keeps rule 7 honest."""
        import yfinance as yf

        def read() -> str | None:
            info = yf.Ticker(symbol).fast_info
            return info.get("currency")

        try:
            return parse_source_currency(self._retry(f"currency({symbol})", read))
        except SourceError:
            return None

    # ------------------------------------------------------------------ P3 surface

    def get_daily_window(
        self, symbols: list[str], *, start: date, end: date, chunk: int = 100,
        retry_singles: bool = True,
    ) -> dict[str, list[DailyBar]]:
        """Daily bars per symbol over [start, end], batched.

        The EOD job fetches a short window rather than a single day on purpose: GitHub
        cron is best-effort and skips firings outright, so re-reading the last few days
        makes a missed run self-healing instead of leaving a permanent hole.
        """
        import pandas as pd
        import yfinance as yf

        out: dict[str, list[DailyBar]] = {s: [] for s in symbols}
        for i in range(0, len(symbols), chunk):
            batch = symbols[i : i + chunk]
            frame = self._retry(
                f"download({len(batch)} symbols)",
                lambda b=batch: yf.download(
                    b, start=start, end=end + timedelta(days=1), interval="1d",
                    auto_adjust=False, actions=False, progress=False, threads=True,
                    group_by="column",
                ),
            )
            if frame is None or frame.empty:
                continue

            multi = isinstance(frame.columns, pd.MultiIndex)
            for symbol in batch:
                try:
                    cols = {
                        field: (
                            frame[(field, symbol)] if multi else frame[field]
                        )
                        for field in ("Open", "High", "Low", "Close", "Adj Close", "Volume")
                    }
                except KeyError:
                    continue      # symbol absent from this response; rule 12
                for ts in frame.index:
                    close = _dec(cols["Close"].get(ts))
                    if close is None:
                        continue
                    volume = _dec(cols["Volume"].get(ts), quantize=False)
                    out[symbol].append(
                        DailyBar(
                            trade_date=ts.date() if hasattr(ts, "date") else ts,
                            open=_dec(cols["Open"].get(ts)),
                            high=_dec(cols["High"].get(ts)),
                            low=_dec(cols["Low"].get(ts)),
                            close=close,
                            adj_close=_dec(cols["Adj Close"].get(ts)),
                            volume=int(volume) if volume is not None else None,
                            source=self.code,
                        )
                    )
        # yf.download intermittently omits symbols that fetch fine on their own —
        # GALP.LS was dropped from a mixed batch, then returned 6 bars on retry. The
        # window re-read would heal it next run, but one cheap retry completes today.
        missing = [s for s, bars in out.items() if not bars]
        if missing and retry_singles:
            recovered = 0
            for symbol in missing:
                try:
                    bars = self.get_daily_history(symbol, start=start, end=end)
                except SourceError:
                    continue
                if bars:
                    out[symbol] = bars
                    recovered += 1
            if recovered:
                print(f"    recovered {recovered}/{len(missing)} symbols individually")

        for bars in out.values():
            bars.sort(key=lambda b: b.trade_date)
        return out

    def get_daily_bars(self, symbols: list[str], on: date) -> dict[str, DailyBar]:
        """One specific trade date per symbol. Symbols whose exchange was shut are absent."""
        window = self.get_daily_window(symbols, start=on, end=on)
        return {
            symbol: bars[-1]
            for symbol, bars in window.items()
            if bars and bars[-1].trade_date == on
        }

    # ------------------------------------------------- P4, deliberately absent

    def get_intraday_bars(self, symbols: list[str]) -> dict[str, list[IntradayBar]]:
        raise NotImplementedError("intraday lands in P4")

    def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        raise NotImplementedError("quotes land in P4")
