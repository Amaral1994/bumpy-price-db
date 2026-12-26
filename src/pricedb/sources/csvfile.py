"""A `PriceSource` over a hand-exported CSV (rule 3).

Some instruments cannot be fetched from any source we can reach. A delisted listing is
the clearest case: OpenFIGI withdraws the composite FIGI and Yahoo either 404s or quietly
downgrades the series to monthly bars, so the history exists in the world but not on any
free API. This adapter lets such a series enter the pipeline the same way every other
one does -- normalised, validated, FX-converted, and written to R2 with `source`
recorded on every row (rules 3 and 5) -- instead of being hand-written into the store.

It is deliberately not wired into the EOD or intraday jobs. A file on disk has no "today",
and an instrument imported this way is dead: there is nothing to refresh.

**Date format is inferred, never assumed.** A spreadsheet export carries the exporting
machine's locale, so `02/01/2020` is 2 January in Lisbon and 1 February in New York, and
guessing wrong silently reorders a whole series into a plausible-looking lie. The parser
tries both readings and keeps the one that lands every row on a weekday; if both work or
neither does, it refuses rather than picking. An ISO date needs no such test.
"""

from __future__ import annotations

import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ..models import CorporateAction, DailyBar, IntradayBar, Quote, SourceCurrency
from .base import SourceError

#: Date orderings tried, in order, when a column is not ISO-8601.
_AMBIGUOUS_FORMATS = ("%d/%m/%Y", "%m/%d/%Y")
_ISO_FORMATS = ("%Y-%m-%d",)

#: Column names accepted for each field, lowercased. Spreadsheet exports vary.
_FIELDS = {
    "trade_date": ("date", "trade_date", "datetime", "timestamp"),
    "open": ("open",),
    "high": ("high",),
    "low": ("low",),
    "close": ("close", "close/last", "adj close**"),
    "volume": ("volume", "vol"),
}


def _pick(header: list[str], names: tuple[str, ...]) -> str | None:
    lower = {h.strip().lower(): h for h in header}
    for n in names:
        if n in lower:
            return lower[n]
    return None


def _strip_time(value: str) -> str:
    """Google Sheets writes `02/01/2020 16:00:00`; only the date part is meaningful."""
    return value.strip().split(" ")[0]


def _try_format(values: list[str], fmt: str) -> list[date] | None:
    out = []
    for v in values:
        try:
            out.append(datetime.strptime(_strip_time(v), fmt).date())
        except ValueError:
            return None
    return out


def infer_dates(values: list[str]) -> list[date]:
    """Parse a date column, resolving DD/MM vs MM/DD by which reading avoids weekends.

    Raises `SourceError` when the two readings are indistinguishable, because a daily
    equity series that silently has its days and months transposed is far worse than a
    refused import.
    """
    if not values:
        raise SourceError("no rows in CSV")

    for fmt in _ISO_FORMATS:
        parsed = _try_format(values, fmt)
        if parsed is not None:
            return parsed

    viable = []
    for fmt in _AMBIGUOUS_FORMATS:
        parsed = _try_format(values, fmt)
        if parsed is None:
            continue
        weekend = sum(1 for d in parsed if d.weekday() >= 5)
        viable.append((fmt, parsed, weekend))

    if not viable:
        raise SourceError(f"unparseable date column, first value {values[0]!r}")

    clean = [v for v in viable if v[2] == 0]
    if len(clean) == 1:
        return clean[0][1]
    if not clean:
        best = min(viable, key=lambda v: v[2])
        raise SourceError(
            f"every date reading puts rows on a weekend (best: {best[0]} with "
            f"{best[2]} of {len(values)}); refusing to guess"
        )
    raise SourceError(
        "date column is ambiguous: both "
        + " and ".join(v[0] for v in clean)
        + " give weekday-only dates; re-export with ISO-8601 dates"
    )


def _dec(value: str | None) -> Decimal | None:
    if value is None:
        return None
    v = value.strip().replace(",", "").replace("$", "")
    if not v or v in {"#N/A", "-", "null", "NaN"}:
        return None
    try:
        return Decimal(v)
    except InvalidOperation:
        return None


class CsvSource:
    """Reads `{directory}/{symbol}.csv`. One file per instrument.

    `code` is `manual_csv` for every file, so a row's provenance is visible in
    `daily_prices.source` and in the manifest, and `sources.redistribution_ok` is false
    for it -- an import is only ever as redistributable as wherever the file came from.
    """

    code = "manual_csv"

    #: The seed column naming the file: `{symbol}.csv`, not the Yahoo mapping column.
    symbol_column = "symbol"

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)

    def _path(self, symbol: str) -> Path:
        p = self.directory / f"{symbol}.csv"
        if not p.exists():
            raise SourceError(f"no CSV for {symbol} at {p}")
        return p

    def get_daily_history(
        self, symbol: str, *, start: date | None = None, end: date | None = None
    ) -> list[DailyBar]:
        with self._path(symbol).open(newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        if not rows:
            raise SourceError(f"{symbol}.csv has a header but no rows")

        header = list(rows[0].keys())
        cols = {k: _pick(header, names) for k, names in _FIELDS.items()}
        for required in ("trade_date", "close"):
            if cols[required] is None:
                raise SourceError(
                    f"{symbol}.csv has no {required} column; saw {header}"
                )

        dates = infer_dates([r[cols["trade_date"]] or "" for r in rows])

        bars = []
        for d, r in zip(dates, rows, strict=True):
            close = _dec(r.get(cols["close"]))
            if close is None:
                continue          # rule 6: a missing close is not a row
            vol = _dec(r.get(cols["volume"])) if cols["volume"] else None
            bars.append(
                DailyBar(
                    trade_date=d,
                    close=close,
                    open=_dec(r.get(cols["open"])) if cols["open"] else None,
                    high=_dec(r.get(cols["high"])) if cols["high"] else None,
                    low=_dec(r.get(cols["low"])) if cols["low"] else None,
                    # The export carries one close and says nothing about dividend
                    # adjustment. Copying it into adj_close would assert an adjustment
                    # nobody made, so it stays null and the pipeline flags no_adj_close.
                    adj_close=None,
                    volume=int(vol) if vol is not None else None,
                    source=self.code,
                )
            )

        if len(set(b.trade_date for b in bars)) != len(bars):
            raise SourceError(f"{symbol}.csv has duplicate trade dates")

        bars.sort(key=lambda b: b.trade_date)
        if start:
            bars = [b for b in bars if b.trade_date >= start]
        if end:
            bars = [b for b in bars if b.trade_date <= end]
        return bars

    # --- the rest of the protocol: a file has no live side ------------------------

    def get_corporate_actions(self, symbol: str) -> list[CorporateAction]:
        return []

    def get_source_currency(self, symbol: str) -> SourceCurrency | None:
        """Unknowable from a bare CSV, so the seed's value stands (rule 7)."""
        return None

    def get_daily_bars(self, symbols: list[str], on: date) -> dict[str, DailyBar]:
        raise SourceError("manual_csv is an import-only source: no EOD")

    def get_intraday_bars(self, symbols: list[str]) -> dict[str, list[IntradayBar]]:
        raise SourceError("manual_csv is an import-only source: no intraday")

    def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        raise SourceError("manual_csv is an import-only source: no quotes")
