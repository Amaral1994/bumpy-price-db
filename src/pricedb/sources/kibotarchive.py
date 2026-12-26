"""A `PriceSource` over the private Kibot archive, making no network request.

`KibotSource` fetches. This reads what `pricedb.archive` already stored, and exists for
two reasons that are both licence-shaped rather than technical.

**It must not re-fetch.** Kibot's licence scope is two computers, which ephemeral CI
runners are not, so a Kibot *pull* can only ever run locally (CLAUDE.md). Importing a
series that is already on disk is a different act from downloading it, and keeping the two
behind different classes is what stops a backfill from quietly becoming a pull.

**It must not need credentials.** The archive is bytes; reading it needs an object store
and nothing else. So an import can run wherever the store is reachable, without a Kibot
account being present at all.

Everything else -- parsing, the variant join, volume from `unadjusted`, split derivation --
is inherited unchanged, because the archive holds the exact bytes Kibot sent. That is the
point of storing raw bodies rather than parsed rows: the adapter that reads them is the
same adapter that fetched them, so an import cannot drift from a fetch.

The licence still forbids redistribution at every tier. Serving this data is an accepted
risk recorded in `sources.redistribution_ok = false`, not a permission.
"""

from __future__ import annotations

import gzip

from .. import archive
from ..storage.base import ObjectStore
from .base import SourceError
from .kibot import VARIANTS, KibotSource, parse_csv


class KibotArchiveSource(KibotSource):
    """Read-only `KibotSource` backed by `pricedb.archive`, never by the network."""

    code = "kibot"
    symbol_column = "symbol"

    def __init__(self, store: ObjectStore) -> None:
        # Deliberately not calling super().__init__: there are no credentials, no opener
        # and no pacing here, and inheriting them would leave a fetchable object around.
        self.store = store
        self.raw: dict[tuple[str, str], str] = {}
        self._parsed: dict[tuple[str, str], list[dict[str, object]]] = {}

    def _request(self, params):  # pragma: no cover - the whole point is that it cannot
        raise SourceError(
            "KibotArchiveSource never makes a request. Use KibotSource to fetch, and run "
            "it locally only: the licence scope is two computers."
        )

    def login(self) -> None:
        """No session to open. Present so the class satisfies the same shape."""

    def fetch_variant(self, symbol: str, variant: str, *, start=None, end=None):
        if variant not in VARIANTS:
            raise SourceError(f"unknown variant {variant!r}; expected one of {VARIANTS}")
        key = (symbol.upper(), variant)
        if key not in self._parsed:
            blob = self.store.get(archive.key_variant(symbol, variant))
            if blob is None:
                raise SourceError(
                    f"{symbol} has no archived {variant} variant. Archive it first: "
                    f"python -m pricedb.archive --symbol {symbol.upper()}"
                )
            body = gzip.decompress(blob).decode("utf-8", "replace")
            self.raw[key] = body
            self._parsed[key] = parse_csv(body)
        rows = self._parsed[key]
        # A windowed read filters what is stored rather than asking for less, since the
        # archive holds the whole series and there is nobody to ask.
        if start or end:
            rows = [
                r for r in rows
                if (not start or r["date"] >= start) and (not end or r["date"] <= end)
            ]
        return rows

    def get_intraday_bars(self, *args, **kwargs):
        raise SourceError("the Kibot archive holds daily bars only")

    def get_quotes(self, *args, **kwargs):
        raise SourceError("the Kibot archive holds no quotes: an archived series is dead")
