"""Kibot adapter (rule 3) — the fallback source for series no other provider keeps.

Kibot is the first source checked that **retains delisted history** and serves a genuine
**unadjusted** series. Both matter: `CLAUDE.md` records that Yahoo has no raw close at all,
which is why a new split silently restates stored history.

**Licensing — read before widening its use.** Kibot forbids redistribution: *"the price
data itself may not be sent to visitors or app users"*, excluding tables, series and
downloadable price lists. That is a description of `/v1/history`, and **paying does not lift
it** (the bulk-pull clause and the redistribution clause are separate). The posture chosen
on 26 Dec 2026 is **delisted gap-fill, archived privately and never served** — see
`docs/KIBOT_DESIGN.md`. Two mechanical consequences live in code rather than prose:
`sources.redistribution_ok` is false for `kibot`, and `pricedb.archive` refuses to write
into the bucket the read API is bound to. The licence scope is **two computers**, which
ephemeral CI runners blow through, so nothing here is wired into a scheduled workflow.

Three mechanical facts from `KIBOT_HANDOVER.md`, all verified against the live API, that
this module exists to honour:

1. **Errors come back as HTTP 200.** The status line is useless; the error is the body.
   Nothing here branches on an HTTP code. See `response_code`.
2. **Row counts differ between variants, so the join is on date, never index.** ASTR
   returns 765 split-adjusted rows against 934 unadjusted, because unadjusted includes the
   pre-merger SPAC shell.
3. **The variants disagree slightly on close** (ASTR 2021-07-01: 192.303 where 15x
   unadjusted gives 193.50), so a variant is never reconstructed from another. Each is
   fetched and stored as served; the ratio is used only to *detect* splits.
"""

from __future__ import annotations

import csv
import io
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext

from ..models import CorporateAction, DailyBar, IntradayBar, Quote, SourceCurrency
from .base import SourceError, TemporarySourceError

ENDPOINT = "https://api.kibot.com/"

#: `01/01/1900` reliably means "everything"; guest has no start-date floor.
EVERYTHING = "01/01/1900"

#: Price variant -> the query parameters that select it. Insertion order is the order
#: `get_daily_history` fetches them in, and `unadjusted` is first because it is the one
#: the handover calls the stable record.
VARIANT_PARAMS: dict[str, dict[str, str]] = {
    "unadjusted": {"unadjusted": "1"},     # raw traded prices, and the honest volume
    "split": {"splitadjusted": "1"},       # splits only -> DailyBar.close
    "adjusted": {},                        # default: splits AND dividends -> adj_close
}
VARIANTS: tuple[str, ...] = tuple(VARIANT_PARAMS)

#: Body codes that mean "this symbol/request will never work": skip it (rule 12).
PERMANENT_CODES = frozenset({"400", "402", "403", "404"})
#: Body codes worth another attempt after a backoff.
RETRYABLE_CODES = frozenset({"401", "429", "500", "502", "503", "504"})
#: `403` is ambiguous: `Login Failed` is permanent, `Connection limit exceeded` is not.
_RETRYABLE_403 = ("connection limit", "too many")

#: Accepted as success on `action=login`. 407 means a prior session is still inside the
#: 20-minute idle window -- the handover is explicit that this is not a failure.
LOGIN_OK = frozenset({"200", "407"})

PRICE_PLACES = Decimal("0.000001")     # matches numeric(18,6) in the schema
PRICE_MAX = Decimal("1e12")            # same guard as the Yahoo adapter

#: Relative change in the adjustment *level* that counts as a split rather than noise.
#: The smallest split anyone actually declares is 5-for-4, a 25% change, so 1% is a wide
#: margin. It has to be: measured on ASTR, the ratio is exactly 15.00000 on every session
#: but two per year, where it reads 14.46714 -- see `SPLIT_WINDOW`.
SPLIT_TOLERANCE = Decimal("0.01")

#: Sessions either side of a candidate date whose **median** ratio is compared. The
#: cumulative adjustment factor is piecewise constant, so a split is a change in level;
#: a single session that disagrees is not.
#:
#: This is not theoretical. Measured on ASTR 26 Dec 2026, a naive point-to-point
#: comparison reported **five** splits where there is one. Four were single sessions on
#: which the two variants simply disagree about the close -- 2021-11-26 and 2022-11-25,
#: both the half session after US Thanksgiving, each followed by a return to the previous
#: level. On 2021-11-26 split-adjusted closes 162.9 against unadjusted 11.26, where 15x
#: would be 168.9. That is handover trap 4 ("OHLC and close can disagree slightly between
#: variants... probably different close definitions") showing up as fake corporate
#: actions, and a median window removes it because the level either side is unchanged.
#:
#: The cost is that two splits within `SPLIT_WINDOW` sessions of each other read as one.
#: No issuer does that, and the alternative is inventing splits, which is worse.
SPLIT_WINDOW = 5


# --------------------------------------------------------------------- responses ---
def response_code(body: str) -> str | None:
    """The 3-digit status Kibot puts in the **body**, or None when this is data.

    Never branch on the HTTP status: a failed Kibot request still carries 200 and the
    error is the body text. A data row always begins `MM/DD/YYYY`, so the slash at index 2
    keeps real prices out of this test.

    An empty body returns None -- it is neither an error nor data, and callers must treat
    "no rows" as its own case rather than as success.
    """
    head = body.lstrip()[:3]
    return head if len(head) == 3 and head.isdigit() else None


def is_error(body: str) -> bool:
    code = response_code(body)
    return code is not None and code != "200"


def classify(body: str) -> SourceError:
    """Map an error body onto the retry policy. Permanent errors skip the symbol."""
    code = response_code(body) or "???"
    detail = body.strip()[:200]
    if code == "403" and any(h in detail.lower() for h in _RETRYABLE_403):
        return TemporarySourceError(detail)
    if code in RETRYABLE_CODES:
        return TemporarySourceError(detail)
    return SourceError(detail)


def _dec(value: str | None) -> Decimal | None:
    """Parse one CSV cell, treating anything unusable as missing (rule 6)."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        d = Decimal(text)
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= 0 or d >= PRICE_MAX:
        return None
    with localcontext() as ctx:
        ctx.prec = 40
        try:
            quantized = d.quantize(PRICE_PLACES)
        except (InvalidOperation, ArithmeticError):
            return None
    return Decimal(format(quantized, "f").rstrip("0").rstrip(".") or "0")


def _volume(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        return int(Decimal(value.strip()))
    except (InvalidOperation, ValueError):
        return None


def parse_csv(body: str) -> list[dict[str, object]]:
    """Parse Kibot's headerless daily CSV: `date,open,high,low,close,volume`.

    Dates are `MM/DD/YYYY` and ascending. Unlike `CsvSource`, the ordering needs no
    inference: this is an API with a documented format, not a spreadsheet carrying some
    machine's locale.
    """
    rows: list[dict[str, object]] = []
    for rec in csv.reader(io.StringIO(body)):
        if len(rec) < 6:
            continue
        try:
            trade_date = datetime.strptime(rec[0].strip(), "%m/%d/%Y").date()
        except ValueError:
            continue
        rows.append(
            {
                "date": trade_date,
                "open": _dec(rec[1]),
                "high": _dec(rec[2]),
                "low": _dec(rec[3]),
                "close": _dec(rec[4]),
                "volume": _volume(rec[5]),
            }
        )
    rows.sort(key=lambda r: r["date"])
    return rows


# ------------------------------------------------------------------------ splits ---
def ratio_series(
    numerator: list[dict[str, object]], denominator: list[dict[str, object]]
) -> list[tuple[date, Decimal]]:
    """Cumulative adjustment factor per date, over the dates the two variants share.

    Joined on **date, never row index** (handover trap 2): the row counts legitimately
    differ, and a date present in one variant and absent from the other is expected.
    """
    denom = {
        r["date"]: r["close"]
        for r in denominator
        if r["close"] is not None and r["close"] > 0
    }
    out = []
    for r in numerator:
        other = denom.get(r["date"])
        if other is None or r["close"] is None:
            continue
        with localcontext() as ctx:
            ctx.prec = 28
            out.append((r["date"], Decimal(r["close"]) / other))
    return out


def _median(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    with localcontext() as ctx:
        ctx.prec = 28
        return (ordered[mid - 1] + ordered[mid]) / 2


def derive_splits(
    split_rows: list[dict[str, object]],
    unadjusted_rows: list[dict[str, object]],
    *,
    tolerance: Decimal = SPLIT_TOLERANCE,
    window: int = SPLIT_WINDOW,
    source: str = "kibot",
) -> list[CorporateAction]:
    """Splits derived from the **split-adjusted / unadjusted** ratio.

    `action=adjustments` is blocked for guest, so the split calendar has to be derived.
    The ratio is the cumulative adjustment factor: it is piecewise constant and steps on
    each effective date, so `factor = ratio_after / ratio_before` is the new/old share
    ratio. **Do not infer the split from the overnight price jump** -- the handover tried
    that on ASTR and got "1-for-13" for a 1-for-15, because the stock also fell 13% that
    day.

    Two corrections to the reference snippet in `KIBOT_HANDOVER.md` §7, both of which
    matter beyond ASTR:

    * **It uses the fully-adjusted variant, which folds dividends in.** The ratio was
      exactly `15.0000` for ASTR only because Astra paid no dividends; for any dividend
      payer that ratio drifts at every ex-date and the steps stop being clean. The
      split-only variant is what makes this exact, and fetching it costs nothing because
      `get_daily_history` needs it anyway.
    * **It only detects reverse splits.** Its test is `prev > 1.05 and now < 1.05`, so it
      assumes the ratio falls *to* 1.0 from above. That holds for a reverse split
      (ASTR: 15 -> 1) and is backwards for a forward one -- AAPL's 4-for-1 makes the
      ratio *rise*, 0.25 -> 1.0. Any change in the ratio is a split boundary, in either
      direction.

    And one correction to a first version of this function: it compared each ratio with
    the one before it, which found ASTR's real 1-for-15 **and four splits that do not
    exist**. A split is a change in *level*, so the comparison is between medians either
    side of the candidate date -- see `SPLIT_WINDOW`.
    """
    ratios = ratio_series(split_rows, unadjusted_rows)
    actions: list[CorporateAction] = []
    i = 1
    while i < len(ratios):
        previous, current = ratios[i - 1][1], ratios[i][1]
        if previous <= 0 or current <= 0:
            i += 1
            continue
        with localcontext() as ctx:
            ctx.prec = 28
            # Step 1: the point-to-point change locates the boundary *exactly*. A median
            # window cannot: centred on a date four sessions before the split it already
            # sees a post-split majority and fires early, which dated two 2-for-1s four
            # sessions too soon in testing.
            if abs(current / previous - 1) <= tolerance:
                i += 1
                continue

        # Step 2: the medians either side decide whether it is a real change of level or
        # one session on which the variants disagree. This is what rejects the four
        # phantom ASTR splits while keeping the one real 1-for-15.
        before = _median([r for _, r in ratios[max(0, i - window):i]])
        after = _median([r for _, r in ratios[i:i + window]])
        if before is None or after is None or before <= 0 or after <= 0:
            i += 1
            continue
        with localcontext() as ctx:
            ctx.prec = 28
            factor = after / before
            if abs(factor - 1) <= tolerance:
                i += 1
                continue

        actions.append(
            CorporateAction(
                kind="split",
                ex_date=ratios[i][0],
                ratio=Decimal(format(factor, "f")[:28].rstrip("0").rstrip(".")),
                source=source,
            )
        )
        # Clear the boundary before looking again, so the step is reported once.
        i += window
    return actions


def ratio_anomalies(ratios: list[tuple[date, Decimal]]) -> list[str]:
    """Sanity checks on the adjustment ratio, reported rather than enforced.

    A correctly paired set of variants ends at 1.0 -- the most recent rows need no
    adjustment. Anything else usually means the variants were mismatched, which is the
    failure the date-join exists to prevent, so it is worth saying out loud.
    """
    problems = []
    if not ratios:
        return ["no overlapping dates between the variants"]
    _, last = ratios[-1]
    if abs(last - 1) > SPLIT_TOLERANCE:
        problems.append(f"ratio ends at {last}, not 1.0")
    if any(r <= 0 for _, r in ratios):
        problems.append("ratio is zero or negative somewhere")

    # Sessions where the ratio departs from its own local level and comes straight back.
    # These are the variants disagreeing about one close (handover trap 4), not splits --
    # on ASTR they are the half sessions after US Thanksgiving. Counted rather than
    # corrected: the archive stores what was served, and a reader should know how often
    # the two variants fail to reconcile.
    odd = []
    for i, (when, ratio) in enumerate(ratios):
        level = _median(
            [r for _, r in ratios[max(0, i - SPLIT_WINDOW):i + SPLIT_WINDOW + 1]]
        )
        if level is None or level <= 0:
            continue
        with localcontext() as ctx:
            ctx.prec = 28
            if abs(ratio / level - 1) > SPLIT_TOLERANCE:
                odd.append(when)
    if odd:
        problems.append(
            f"{len(odd)} session(s) where the variants disagree about the close and the "
            f"ratio returns to its level next session, e.g. {odd[0]} "
            "(a close-definition difference, not a split)"
        )
    return problems


# ------------------------------------------------------------------------ adapter ---
def _urlopen(url: str, timeout: float) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "bumpy-pricedb/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed host
        return resp.read().decode("utf-8", errors="replace")


class KibotSource:
    """Daily US stock and ETF history from Kibot.

    `code` is `kibot`, which must match the `sources` row whose `redistribution_ok` is
    **false** (rule 5). `symbol_column` is `kibot_symbol`, a mapping column in the seed --
    never a key (rule 4).

    No session is held: credentials go on every request, which the handover recommends for
    a batch ingester and which sidesteps the 20-minute idle timeout and the `407`
    already-logged-in response entirely. Requests are **serial** with a pause between them;
    the account allows five parallel connections and this deliberately does not use them,
    because the `429` data budget is undocumented.
    """

    code = "kibot"
    symbol_column = "kibot_symbol"

    def __init__(
        self,
        user: str | None = None,
        password: str | None = None,
        *,
        pause: float = 2.0,
        attempts: int = 4,
        base_delay: float = 1.0,
        timeout: float = 120.0,
        opener=_urlopen,
        sleeper=time.sleep,
    ) -> None:
        self.user = user or os.environ.get("KIBOT_USER", "guest")
        self.password = password or os.environ.get("KIBOT_PASSWORD", "guest")
        self.pause = pause
        self.attempts = attempts
        self.base_delay = base_delay
        self.timeout = timeout
        self._opener = opener
        self._sleep = sleeper
        self._last_request = 0.0
        #: Full response bodies per `(symbol, variant)` for full-history fetches. Serves
        #: two purposes: `get_daily_history` then `get_corporate_actions` costs 3 requests
        #: rather than 5, and `pricedb.archive` writes the bytes Kibot actually sent
        #: rather than a re-serialisation of them. Because errors are HTTP 200, keeping
        #: the body is also the only forensic trail when a symbol silently returns
        #: nothing (handover §6).
        self.raw: dict[tuple[str, str], str] = {}
        self._parsed: dict[tuple[str, str], list[dict[str, object]]] = {}

    # --- transport ----------------------------------------------------------------
    def _url(self, params: dict[str, str]) -> str:
        full = {**params, "user": self.user, "password": self.password}
        return ENDPOINT + "?" + urllib.parse.urlencode(full)

    def _throttle(self) -> None:
        waited = time.monotonic() - self._last_request
        if self._last_request and waited < self.pause:
            self._sleep(self.pause - waited)
        self._last_request = time.monotonic()

    def _request(self, params: dict[str, str]) -> str:
        """One API call, with backoff on the retryable codes. Returns the raw body."""
        url = self._url(params)
        last: SourceError | None = None
        for attempt in range(self.attempts):
            if attempt:
                self._sleep(self.base_delay * (2**(attempt - 1)))
            self._throttle()
            try:
                body = self._opener(url, self.timeout)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = TemporarySourceError(f"transport: {exc}")
                continue
            if not is_error(body):
                return body
            err = classify(body)
            if not isinstance(err, TemporarySourceError):
                raise err
            last = err
        raise last or TemporarySourceError("no attempts made")

    def login(self) -> str:
        """Optional: `_request` sends credentials per call, so nothing needs this.

        Kept because `action=status`/`action=login` are the cheap health checks, and
        because the `407` rule has to live somewhere it can be tested: a prior session
        still inside the 20-minute idle window answers `407 Already logged in`, which is
        success, not failure.
        """
        body = self._opener(self._url({"action": "login"}), self.timeout)
        if (response_code(body) or "") not in LOGIN_OK:
            raise classify(body)
        return body

    # --- fetching -------------------------------------------------------------------
    def fetch_variant(
        self,
        symbol: str,
        variant: str,
        *,
        start: date | None = None,
        end: date | None = None,
    ) -> list[dict[str, object]]:
        """One price variant for one symbol, parsed. Cached per instance."""
        if variant not in VARIANT_PARAMS:
            raise SourceError(f"unknown Kibot variant {variant!r}; expected {VARIANTS}")
        whole = start is None and end is None
        cached = self._parsed.get((symbol, variant))
        if cached is not None and whole:
            return cached

        params = {
            "action": "history",
            "symbol": symbol,
            "interval": "daily",
            # `period` is silently ignored when `startdate` is present, so only one of
            # them is ever sent. `enddate` is honoured only alongside `startdate`.
            "startdate": start.strftime("%m/%d/%Y") if start else EVERYTHING,
            **VARIANT_PARAMS[variant],
        }
        if end:
            params["enddate"] = end.strftime("%m/%d/%Y")

        body = self._request(params)
        rows = parse_csv(body)
        if not rows:
            # Neither an error body nor data. The handover calls this the silent failure
            # the body log exists for, and it must not pass as "no rows this window".
            raise SourceError(
                f"{symbol} [{variant}]: no parseable rows; body began {body[:100]!r}"
            )
        if whole:
            self.raw[(symbol, variant)] = body
            self._parsed[(symbol, variant)] = rows
        return rows

    def fetch_all_variants(
        self, symbol: str
    ) -> dict[str, list[dict[str, object]]]:
        """All three variants. Three requests, serial, ~6 s at the default pause."""
        return {v: self.fetch_variant(symbol, v) for v in VARIANTS}

    # --- PriceSource ------------------------------------------------------------------
    def get_daily_history(
        self, symbol: str, *, start: date | None = None, end: date | None = None
    ) -> list[DailyBar]:
        """Daily history in this database's conventions.

        `CLAUDE.md`: *"There is no raw close. `close` is split-adjusted; `adj_close` adds
        dividends."* Every other instrument is stored that way, so the variants map:

        | field | variant |
        |---|---|
        | `open`/`high`/`low`/`close` | `split` (split-adjusted) |
        | `adj_close` | `adjusted` (splits + dividends) |
        | `volume` | `unadjusted` |

        **Volume comes from the unadjusted series on purpose**: *both* adjusted feeds
        divide pre-split volume by the split ratio, which flattens every pre-split day and
        makes a liquidity filter wrong (handover trap 1). Measured on ASTR's 2020-10-06:
        200,000 shares unadjusted, reported as 13,333 under `splitadjusted=1` -- so taking
        volume from the variant that supplies `close` would be wrong by 15x.

        The join is driven by the `split` variant, because that is what supplies `close`
        and rule 6 says a row without a close is not a row.

        **A predecessor entity is NOT excluded by this, and the handover reads as though
        it would be.** It records 765 adjusted against 934 unadjusted rows for ASTR "because
        the unadjusted series includes the pre-merger SPAC shell while the adjusted series
        starts at the merger", which invites the conclusion that only `unadjusted` carries
        the shell. Measured 26 Dec 2026: `unadjusted` **and** `split` both return 934 rows
        from 2020-10-06, and it is the **fully adjusted** variant that starts at the merger
        on 2021-07-01. So the shell arrives here in the variant that supplies `close`,
        with only `adj_close` missing across those 169 rows. It is **not** flat: measured
        26 Dec 2026, those closes run from 146.25 to 318.75 -- a SPAC trading up into its
        merger, at 15x because the series is split-adjusted. A flat cash trust would at
        least look wrong; this looks like a share price, which is worse.

        A served instrument therefore still needs a `HISTORY_FLOOR` entry, exactly as
        `IRDM` does; storing a cash trust under the operating company's identity is the
        venue mistake in another dress. `pricedb.archive` reports the per-variant row
        counts so the gap is visible rather than inferred.
        """
        rows = self.fetch_all_variants(symbol)
        adj = {r["date"]: r["close"] for r in rows["adjusted"]}
        vol = {r["date"]: r["volume"] for r in rows["unadjusted"]}

        bars = [
            DailyBar(
                trade_date=r["date"],
                close=r["close"],
                open=r["open"],
                high=r["high"],
                low=r["low"],
                adj_close=adj.get(r["date"]),
                volume=vol.get(r["date"]),
                source=self.code,
            )
            for r in rows["split"]
            if r["close"] is not None
        ]
        if start:
            bars = [b for b in bars if b.trade_date >= start]
        if end:
            bars = [b for b in bars if b.trade_date <= end]
        return bars

    def get_corporate_actions(self, symbol: str) -> list[CorporateAction]:
        """Splits only, derived from the ratio. See `derive_splits`.

        **Dividends are not returned.** `adjusted / split` is the cumulative *dividend*
        factor and per-ex-date amounts are recoverable from it in principle, but that
        algebra is unverified against a known dividend calendar, and this project's
        failure mode is plausible-looking wrong numbers. Yahoo already supplies 92,562
        dividends; guessing a second set is not worth it.
        """
        rows = self.fetch_all_variants(symbol)
        return derive_splits(rows["split"], rows["unadjusted"], source=self.code)

    def get_source_currency(self, symbol: str) -> SourceCurrency | None:
        """Kibot is US stocks and ETFs only, so this is always USD in major units.

        Stated rather than left None so rule 7 still gets an assertion out of it: a seed
        row claiming anything else for a Kibot-sourced instrument is a real disagreement
        worth flagging, not a missing value.
        """
        return SourceCurrency("USD", "major")

    def get_daily_bars(self, symbols: list[str], on: date) -> dict[str, DailyBar]:
        """One session's bars. Serial, one request per symbol per variant.

        Not used by any scheduled job: the licence scope is two computers and CI runners
        are neither, so Kibot is never wired into `eod.yml`. This exists so the protocol
        is honestly implemented and so an incremental top-up can be run by hand.
        """
        out: dict[str, DailyBar] = {}
        for symbol in symbols:
            try:
                bars = self.get_daily_history(symbol, start=on, end=on)
            except SourceError:
                continue          # rule 12: one failing ticker never fails the job
            if bars:
                out[symbol] = bars[-1]
        return out

    def get_intraday_bars(self, symbols: list[str]) -> dict[str, list[IntradayBar]]:
        raise SourceError(
            "Kibot guest is daily-only: intraday returns 400 Bad Request. Invalid Interval"
        )

    def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        raise SourceError("Kibot serves no quote endpoint: use daily history")
