"""Frankfurter FX adapter.

Needed in P2, not P3: the R2 layout precomputes USD/EUR/GBP history variants, and
converting a 40-year series needs the full daily rate history up front.

Frankfurter publishes EUR-base reference rates, so crosses are computed rather than
stored. Commercial use is permitted, there is no key and no quota.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

from ..models import FxRate
from ..universe.net import fetch
from .base import SourceError

BASE_URL = "https://api.frankfurter.dev/v1"
CODE = "frankfurter"

# Frankfurter's own earliest date. Converted history cannot start before the rate series
# does, which is why each currency variant carries its own first_date.
EARLIEST = date(1999, 1, 4)


class FrankfurterFx:
    code = CODE

    def __init__(self, base: str = "EUR") -> None:
        self.base = base.upper()

    def get_history(
        self, quote: str, *, start: date = EARLIEST, end: date | None = None
    ) -> list[FxRate]:
        """Daily `base`->`quote` rates. Weekends and holidays are simply absent."""
        quote = quote.upper()
        if quote == self.base:
            return []
        tail = f"{start.isoformat()}..{(end or date.today()).isoformat()}"
        url = f"{BASE_URL}/{tail}?base={self.base}&symbols={quote}"
        payload = json.loads(fetch(url, max_age=43_200))
        rates = payload.get("rates") or {}
        if not rates:
            raise SourceError(f"no FX history for {self.base}->{quote}")

        out = [
            FxRate(self.base, quote, date.fromisoformat(day), Decimal(str(vals[quote])), CODE)
            for day, vals in sorted(rates.items())
            if quote in vals
        ]
        return out

    def get_latest(self, quotes: list[str]) -> list[FxRate]:
        syms = ",".join(sorted({q.upper() for q in quotes if q.upper() != self.base}))
        if not syms:
            return []
        payload = json.loads(
            fetch(f"{BASE_URL}/latest?base={self.base}&symbols={syms}", max_age=600)
        )
        day = date.fromisoformat(payload["date"])
        return [
            FxRate(self.base, q, day, Decimal(str(r)), CODE)
            for q, r in sorted(payload.get("rates", {}).items())
        ]
