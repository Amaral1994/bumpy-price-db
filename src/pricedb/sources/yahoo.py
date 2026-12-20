"""Yahoo Finance adapter (primary source).

Pinned to yfinance >=1.8 with curl_cffi >=0.17: the 429s are mostly Yahoo fingerprinting
`python-requests`, not request volume, and curl_cffi's Chrome impersonation is the actual
fix. Jittered backoff is kept anyway because throttling does still happen under load.

`history(auto_adjust=False, actions=True)` returns Close *and* Adj Close plus dividends
and splits in one request, so one call covers history and corporate actions.

`auto_adjust=False` does NOT mean an unadjusted close. Measured 20 Dec 2026: AAPL's
2020-08-28 close, $499.23 at the time, comes back as 124.807503 -- 499.23/4, the 4-for-1
of 2020-08-31 applied backwards. Yahoo back-adjusts the whole series for splits and has
no raw close to serve. `auto_adjust` only governs the *dividend* adjustment, which is the
difference between Close and Adj Close. So:

    Close      split-adjusted, not dividend-adjusted
    Adj Close  split-adjusted and dividend-adjusted

This matters beyond labelling: a new split silently rewrites every past row, so stored
history goes stale at the moment one happens. See `eod.restated` for the detection.
"""

from __future__ import annotations

import random
import time
import warnings
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext

from ..models import CorporateAction, DailyBar, IntradayBar, Quote, SourceCurrency
from ..normalise import parse_source_currency
from .base import PriceSource, SourceError, TemporarySourceError

# 30 minutes matches the job's cadence: a finer interval would store rows nothing reads,
# and a coarser one would miss the <=60 min freshness goal when a cron firing is skipped.
INTRADAY_INTERVAL = "30m"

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


def _utc(ts) -> datetime:
    """Yahoo returns exchange-local tz-aware stamps; the table stores one UTC timeline."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def _newest(bars: list[DailyBar]) -> date:
    """The latest trade date in `bars`; `date.min` when there are none.

    `date.min` makes an empty series compare as older than anything, so "missing" and
    "stale" fall out of one comparison instead of two code paths.
    """
    return max((b.trade_date for b in bars), default=date.min)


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

    def _frame(
        self, symbol: str, period: str = "max", *,
        start: date | None = None, end: date | None = None,
    ):
        """One symbol's frame. Bounded when a window is given, else the full history.

        Asking for `period="max"` and filtering client-side is correct but ruinously
        expensive in the EOD retry path: a full multi-decade download per symbol to
        keep three bars. Yahoo honours start/end, so bound the request itself.
        """
        import yfinance as yf

        if start is not None or end is not None:
            # yfinance treats `end` as exclusive, as yf.download does.
            stop = end + timedelta(days=1) if end is not None else None
            return self._retry(
                f"history({symbol} {start}..{end})",
                lambda: yf.Ticker(symbol).history(
                    start=start, end=stop,
                    auto_adjust=False, actions=True, raise_errors=True,
                ),
            )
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
        frame = self._frame(symbol, start=start, end=end)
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

    @staticmethod
    def _needs_retry(
        out: dict[str, list[DailyBar]], expected_last: dict[str, date] | None,
    ) -> list[str]:
        """Symbols whose series is missing or ends earlier than it should.

        The reference is per symbol when `expected_last` supplies one, else the newest
        date seen anywhere in the batch. Empty symbols are always included; `date.min`
        from `_newest` puts them below every reference without a special case.

        Returns [] when nothing in the batch has any data at all -- with no reference
        there is nothing to be stale against, and retrying every symbol one at a time
        on a total outage would burn the job's whole budget to learn the same thing.
        """
        newest = max((_newest(bars) for bars in out.values()), default=date.min)
        if newest == date.min:
            return []
        want = expected_last or {}
        return [
            symbol for symbol, bars in out.items()
            if _newest(bars) < (want.get(symbol) or newest)
        ]

    def get_daily_window(
        self, symbols: list[str], *, start: date, end: date, chunk: int = 100,
        retry_singles: bool = True,
        expected_last: dict[str, date] | None = None,
    ) -> dict[str, list[DailyBar]]:
        """Daily bars per symbol over [start, end], batched.

        The EOD job fetches a short window rather than a single day on purpose: GitHub
        cron is best-effort and skips firings outright, so re-reading the last few days
        makes a missed run self-healing instead of leaving a permanent hole.

        `expected_last` maps a symbol to the last session its exchange has *closed*, so
        a short series can be told apart from a venue that simply did not trade. Without
        it the newest date anywhere in the batch is used as the reference, which is wrong
        on a market holiday -- every symbol on the shut venue then looks stale. The EOD
        job supplies it from `exchange_calendars`; see `eod.last_closed_session`.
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
        #
        # **Empty is not the only failure.** Until 19 Dec 2026 only symbols with zero
        # bars were retried, so a *short* series — two days where three exist — was
        # accepted silently. That is the failure mode that actually happens: 251 Xetra
        # ETFs took a stale series from a run that reported `ok 1646, failed 0`, because
        # every one of them returned bars, just not the latest. A job that cannot see
        # its own commonest failure reports success through it.
        if retry_singles:
            retry = self._needs_retry(out, expected_last)
        else:
            retry = []
        if retry:
            recovered = 0
            print(f"    retrying {len(retry)} symbol(s) individually "
                  f"({sum(1 for s in retry if not out[s])} empty, "
                  f"{sum(1 for s in retry if out[s])} stale)", flush=True)
            for symbol in retry:
                try:
                    bars = self.get_daily_history(symbol, start=start, end=end)
                except SourceError:
                    continue
                # Only accept a retry that is actually an improvement. A stale symbol
                # already holds real bars; a retry returning fewer must not lose them.
                if bars and _newest(bars) > _newest(out[symbol]):
                    out[symbol] = bars
                    recovered += 1
            if recovered:
                print(f"    recovered {recovered}/{len(retry)} symbols individually",
                      flush=True)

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

    # ------------------------------------------------------------------ P4 surface

    def get_intraday_bars(
        self, symbols: list[str], *, interval: str = INTRADAY_INTERVAL,
        lookback_days: int = 1, chunk: int = 100,
    ) -> dict[str, list[IntradayBar]]:
        """Intraday bars per symbol, batched, newest run wins on overlap.

        Yahoo serves roughly 60 days of 30-minute data; we only ever ask for the last
        day or two. A wider lookback than one day exists for the same reason the EOD job
        reads a window: `*/30` cron firings are skipped routinely, and re-reading
        yesterday makes a gap heal itself rather than persist.

        Timestamps come back tz-aware in the exchange's own zone. They are converted to
        UTC here so that `intraday_bars.ts` is comparable across venues -- the table has
        one primary key across every exchange, and mixing local times would make the
        5-day prune and any cross-venue query silently wrong.
        """
        import pandas as pd
        import yfinance as yf

        out: dict[str, list[IntradayBar]] = {s: [] for s in symbols}
        for i in range(0, len(symbols), chunk):
            batch = symbols[i : i + chunk]
            frame = self._retry(
                f"download({len(batch)} symbols, {interval})",
                lambda b=batch: yf.download(
                    b, period=f"{lookback_days}d", interval=interval,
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
                        field: (frame[(field, symbol)] if multi else frame[field])
                        for field in ("Open", "High", "Low", "Close", "Volume")
                    }
                except KeyError:
                    continue      # absent from this response; rule 12
                for ts in frame.index:
                    close = _dec(cols["Close"].get(ts))
                    if close is None:
                        continue
                    volume = _dec(cols["Volume"].get(ts), quantize=False)
                    out[symbol].append(
                        IntradayBar(
                            ts=_utc(ts),
                            open=_dec(cols["Open"].get(ts)),
                            high=_dec(cols["High"].get(ts)),
                            low=_dec(cols["Low"].get(ts)),
                            close=close,
                            volume=int(volume) if volume is not None else None,
                            source=self.code,
                        )
                    )

        for bars in out.values():
            bars.sort(key=lambda b: b.ts)
        return out

    def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Latest price per symbol, derived from the intraday bars already fetched.

        Deliberately not `Ticker.info`: that is one slow request per symbol and the
        fastest route to a 429 across a universe this size. The last intraday bar is the
        same number for our purposes, and costs nothing extra.

        `market_state` is left 'unknown' here -- the source does not report it reliably,
        and the intraday job decides it from the exchange calendar instead.
        """
        return {
            symbol: Quote(
                price=bars[-1].close, as_of=bars[-1].ts, source=self.code,
            )
            for symbol, bars in self.get_intraday_bars(symbols).items()
            if bars
        }
