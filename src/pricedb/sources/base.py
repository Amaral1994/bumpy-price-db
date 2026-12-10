"""The `PriceSource` adapter boundary (rule 3).

No provider call happens outside an implementation of this protocol. That is what makes a
licensed provider droppable in later without touching the schema, the R2 layout or the
read API — the whole point of rules 3 to 5.

Adapters raise `TemporarySourceError` for anything retryable (throttling, a timeout, a
5xx) and `SourceError` for permanent failures (unknown symbol, malformed payload). The
backfill orchestrator distinguishes the two: rule 12 says one failing ticker never fails a
whole job.
"""

from __future__ import annotations

from datetime import date
from typing import Protocol, runtime_checkable

from ..models import CorporateAction, DailyBar, IntradayBar, Quote, SourceCurrency


class SourceError(Exception):
    """Permanent failure for this instrument: do not retry within the run."""


class TemporarySourceError(SourceError):
    """Retryable failure: throttling, timeout, transient server error."""


@runtime_checkable
class PriceSource(Protocol):
    """A price provider. `code` must match a row in the `sources` table (rule 5)."""

    code: str

    def get_daily_history(
        self, symbol: str, *, start: date | None = None, end: date | None = None
    ) -> list[DailyBar]:
        """Maximum available daily history, ascending by trade date."""
        ...

    def get_corporate_actions(self, symbol: str) -> list[CorporateAction]:
        """Splits and dividends known for this instrument."""
        ...

    def get_source_currency(self, symbol: str) -> SourceCurrency | None:
        """What the provider says its prices are denominated in, for rule 7 reconciliation."""
        ...

    def get_daily_bars(self, symbols: list[str], on: date) -> dict[str, DailyBar]:
        """One day's bars for many symbols. Used by the EOD job (P3)."""
        ...

    def get_intraday_bars(self, symbols: list[str]) -> dict[str, list[IntradayBar]]:
        """Today's intraday bars. Used by the intraday job (P4)."""
        ...

    def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Latest price per symbol. Used by the intraday job (P4)."""
        ...
