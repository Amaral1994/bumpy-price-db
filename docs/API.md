# bumpy-price-db read API

Public, read-only, no key. Stocks and ETFs on US and European exchanges, in their native
trading currency plus precomputed USD, EUR and GBP variants.

Base URL: `https://<project>.pages.dev` (a custom domain is planned; see "Stability").

---

## The three things to read before integrating

**1. Converted history is shorter than native history.**
Every currency variant carries its own `first_date`, and they differ. FX rates begin
**1999-01-04**, so an instrument with native history from 1962 has about 37 years of
native bars but only ~27 in EUR. `/v1/history` reports the `first_date` of the variant
you asked for, not of the instrument. **Render the range the response gives you**, or
charts silently truncate and look like data loss.

**2. Prices are in the major currency unit, always.**
The London Stock Exchange quotes ordinary shares in **GBp** (pence). Everything this API
returns is already normalised to the major unit — GBP, not pence. `price_unit` on the
instrument records what the *source* quoted so the normalisation is auditable; it is not
something a client should apply again.

**3. Some history is flagged, not clean.**
Day-over-day moves above 50% are flagged and **kept**, not removed. Yahoo's pre-1999 LSE
data in particular mixes price scales in runs. `/v1/instruments/{symbol}` exposes a
`flags` count so a client can warn rather than pretend.

---

## Endpoints

### `GET /v1/instruments`

Search the universe.

| Parameter | | |
|---|---|---|
| `search` | optional | substring of symbol or name, case-insensitive |
| `exchange` | optional | operating MIC, e.g. `XLON`, `XNAS` |
| `type` | optional | `stock` or `etf` |
| `limit` | optional | 1–200, default 50 |
| `cursor` | optional | opaque, from the previous response |

Matching aliases are appended to the **first** page only; see below.

```json
{
  "items": [
    {
      "symbol": "AAPL",
      "slug": "bbg000b9xry4-xnas",
      "name": "Apple Inc.",
      "type": "stock",
      "mic": "XNAS",
      "currency": "USD",
      "country": "US",
      "first_date": "1980-12-12",
      "last_date": "2026-12-18",
      "is_active": true,
      "is_delisted": false
    }
  ],
  "next_cursor": null
}
```

`slug` is the stable identifier — immutable, derived from `(compositeFIGI, MIC)`. Prefer
it over `symbol` for anything you persist. Symbols are reassigned by exchanges; slugs
are not.

**`is_delisted` means the series is complete, not missing.** The instrument stopped
trading, so `last_date` is final and will never advance — render it as a closed position
rather than showing that close as a current price. History, quotes and actions all keep
working for it; `last_date` on its own cannot tell you whether a series has ended or is
merely a session behind, so use this flag.

#### Aliases: a ticker we answer with another venue's listing

Some tickers resolve to a listing of the **same fund or company on a different venue**.
`CSPX` is iShares Core S&P 500 on London and Amsterdam; we hold the Xetra line, `SXR8`,
and serve that. Every endpoint that takes a symbol accepts the alias, and every one of
them says so:

```json
{
  "symbol": "SXR8",
  "slug": "bbg000qxm7s8-xetr",
  "mic": "XETR",
  "currency": "EUR",
  "aliased_from": "CSPX.XLON"
}
```

`/v1/history` cannot put it in the body — the body is stored gzip, passed through
untouched — so it answers with **`x-aliased-from: CSPX.XLON`** instead.

Three things do not carry across, and the app has to show them rather than hide them:

* **The currency is the target's.** `?currency=native` returns EUR for `CSPX`, not GBP.
  Ask for `GBP` explicitly if that is what you want; the converted variant exists.
* **The trading calendar is the target's**, so the series differs by roughly 7 sessions a
  year from the venue asked for, and the last date can differ by one.
* **Distributions are approximate** once converted, on a distributing line.

Measured across 2012 onwards, the two lines of one fund differ by **0.07–0.20% at the
median, under 0.75% at p95**. Launch-year noise is much larger and lands on whichever
line was illiquid. The price-difference basis was measured on **fund** cross-listings;
aliases of an operating company's secondary listing are identity-correct in the same way
but carry no such measurement.

Aliases also appear in `/v1/instruments?search=`, which is the only way to discover them:
the row's `symbol` is the ticker you searched and everything else describes what is
served, so `slug` is always the thing to fetch. Searching a venue with `exchange=` filters
on the **alias's** venue, since that is the one you typed.

**An alias never shadows a real listing.** If we hold `(symbol, MIC)` ourselves, that is
what you get; aliases are consulted only after a direct match fails.

For a delisted listing whose composite FIGI the issuer's numbering agency has since
withdrawn, `slug` is keyed on the **share class** FIGI instead. It is still immutable and
still unique; it simply is not derivable from `(compositeFIGI, MIC)`. Treat `slug` as
opaque — which is the advice above anyway.

### `GET /v1/quotes`

Latest prices in batch.

| Parameter | | |
|---|---|---|
| `symbols` | **required** | comma-separated, max 100 |
| `currency` | optional | `native` (default), `USD`, `EUR`, `GBP` |

```json
{
  "items": [
    {
      "symbol": "AAPL",
      "price": "241.840000",
      "currency": "USD",
      "prev_close": "239.110000",
      "change": "2.730000",
      "change_pct": "1.141733",
      "as_of": "2026-12-18T20:30:00Z",
      "market_state": "closed",
      "is_stale": false
    }
  ],
  "missing": ["NOPE"]
}
```

A symbol that is not in the universe appears in `missing` rather than failing the
request. **Check `is_stale`**: true means the feed has not updated while the venue is
open, and the price should be shown as last-known rather than current.

An aliased symbol is answered here too, and carries `aliased_from`. Unlike the
single-symbol endpoints, **`symbol` stays the string you sent** — this is a batch
endpoint and you match items back to your own list by it — so `slug` is what names the
instrument actually served:

```json
{ "symbol": "CSPX", "slug": "bbg000qxm7s8-xetr", "currency": "EUR",
  "aliased_from": "CSPX.XLON" }
```

A ticker whose aliases point at **several different instruments** stays in `missing`
rather than being answered by one of them.

### `GET /v1/history/{symbol}`

Daily bars. This is the endpoint the charts use.

`{symbol}` accepts the canonical symbol (`AAPL`), the unambiguous `SYMBOL.MIC` form
(`VOD.XLON`), or the provider symbol (`ULVR.L`, `BMW.DE`) — the same three forms
`/v1/quotes` takes. A bare symbol trading on several venues returns `409`, not a guess.

| Parameter | | |
|---|---|---|
| `from`, `to` | optional | ISO dates; default is the full available range |
| `currency` | optional | `native` (default), `USD`, `EUR`, `GBP` |

Asking for an instrument's **own** currency is the same as asking for `native`:
`?currency=USD` on a US stock serves the native series. Only non-native conversions are
stored as separate files, so there is no duplicate USD copy of a USD instrument to serve.

Served as **gzipped NDJSON**, one bar per line, streamed from R2 without decompression.
The response carries `content-encoding: gzip`, so the HTTP layer undoes it and
`response.text()` gives you NDJSON.

> ### Check `x-rows` against the number of rows you parsed
>
> One comparison, and it catches every way a transfer can come back short. Treat a
> mismatch as a fetch failure and retry, not as a short history — `x-last-date` tells you
> what the last row should be, so a truncated series is always distinguishable from a
> genuinely brief one.
>
> This is not hypothetical. Until 20 Dec 2026 the body was **two concatenated gzip
> members**, which RFC 1952 makes a valid stream and HTTP clients disagree about: on
> `MSFT.XNAS` (10,272 rows) Node returned all of them, **Chromium returned 10,029 and
> raised nothing**, and curl returned 10,029 and exited 23. The 243 rows lost were the
> current year. The body is now a **single gzip member**, so there is nothing left for a
> decoder to disagree about — but the check costs one integer comparison and the failure
> it guards against is silent, which is a bad trade to skip.

```
["2026-12-17",247.1,249.0,246.2,248.3,248.3,41203100]
["2026-12-18",248.5,252.0,248.1,251.7,251.7,38112400]
```

One **positional array** per line, not an object — this is by far the largest payload the
API serves, and field names repeated across 11,000 lines are pure overhead. The order is
fixed and will not change within `/v1`:

| 0 | 1 | 2 | 3 | 4 | 5 | 6 |
|---|---|---|---|---|---|---|
| date | open | high | low | close | adj_close | volume |

Elements 1–3, 5 and 6 may be `null`; the date and close never are.

There is no `adjusted` parameter: **every row carries both closes**, so the choice is
yours at parse time rather than ours at fetch time. Serving one or the other would mean
decompressing the stream to drop a column, which is what the 10 ms CPU budget forbids.

**What the two closes actually are** — measured, and not what "raw" would suggest:

| | split-adjusted | dividend-adjusted |
|---|---|---|
| element 4, `close` | **yes** | no |
| element 5, `adj_close` | yes | yes |

The source back-adjusts its whole series for splits, so **there is no unadjusted close in
this dataset**. AAPL's 2020-08-28 close, $499.23 at the time, is served as `124.807503` —
that is 499.23 divided by the 4-for-1 that followed. None of its five splits appears as a
cliff. Use `/v1/actions/{symbol}` to adjust *quantities*; the prices are already done.

**Parse the numbers as decimals, not as doubles.** They are written as exact decimal
literals, so the bytes are precise — but `JSON.parse` and friends hand you IEEE doubles,
and `0.128348` does not survive that exactly. Python: `json.loads(line,
parse_float=Decimal)`. JavaScript: read the raw text, or accept that cents drift on
long-running sums.

> This differs from the JSON endpoints, which return prices as decimal **strings**.
> History is bytes streamed straight from storage and is never re-serialised at the edge
> (that is what keeps it inside 10 ms of CPU), so its format is whatever was written —
> and it was written as arrays.

Response headers carry the range metadata:

```
x-first-date: 1999-01-04     the first date available for THIS currency variant
x-last-date:  2026-12-18
x-rows:       10272          rows in the stored series -- compare with what you parsed
x-currency:   EUR            ISO code of the prices in the body, never "native"
x-variant:    EUR            which stored series answered -- "native" for a native hit
x-source:     yahoo
x-aliased-from: CSPX.XLON    ONLY when the ticker asked for is an alias (see above)
```

> `x-first-date` is the one to respect. See point 1 above.

`x-currency` always names a real currency: a request for `native`, or for an
instrument's own currency, reports that instrument's code (`USD` for Apple) rather than
the word `native`. `x-variant` says which stored file was read, so `?currency=USD` on a
US stock returns `x-currency: USD` with `x-variant: native`.

### `GET /v1/intraday/{symbol}`

30-minute bars, the last 5 days, in native currency.

```json
{
  "symbol": "AAPL",
  "currency": "USD",
  "bars": [
    {"ts": "2026-12-18T14:30:00Z", "o": "248.5", "h": "249.9", "l": "248.2",
     "c": "249.4", "v": 4120310}
  ]
}
```

Timestamps are **UTC**, not exchange-local. Convert for display using the instrument's
`timezone`.

### `GET /v1/actions/{symbol}`

Splits and dividends for one instrument, oldest first.

| Parameter | | |
|---|---|---|
| `kind` | optional | `all` (default), `split`, `dividend` |
| `from`, `to` | optional | ISO dates, filtering on `ex_date` |

```jsonc
// GET /v1/actions/AAPL.XNAS?kind=split
{"symbol":"AAPL","slug":"bbg000b9xry4-xnas","currency":"USD",
 "actions":[{"kind":"split","ex_date":"2020-08-31","ratio":"4.00000000"}]}

// GET /v1/actions/AAPL.XNAS?kind=dividend&from=2026-01-01
{"actions":[{"kind":"dividend","ex_date":"2026-11-12","amount":"0.270000","currency":"USD"}]}
```

`ratio` is new/old. A split carries a ratio and no currency; a dividend carries an amount
and its currency. Both are decimal strings, for the reason in the note above — a 1-for-3
reverse split is `0.33333333`.

**You do not need these to correct the price series.** `close` is already split-adjusted
(see `/v1/history` above). They are here so a *position* can be adjusted: a ledger holding
10 shares before a 4-for-1 holds 40 after, and only the action tells you that.

Refreshed weekly. Splits are retroactive and rare, so a day-old answer is still right.

### `GET /v1/fx`

| Parameter | | |
|---|---|---|
| `base` | **required** | ISO 4217, e.g. `USD` |
| `quote` | **required** | ISO 4217, e.g. `EUR` |
| `date` | optional | a single date; omit for `from`/`to` |
| `from`, `to` | optional | a series |

```json
{"base": "USD", "quote": "EUR", "date": "2026-12-18", "rate": "0.9523809524"}
```

Rates come from the ECB via Frankfurter and exist only for **trading days**. A request
for a weekend or holiday returns the most recent prior rate, with `"as_of"` naming the
date actually used.

### `GET /v1/health`

Freshness per market and the last run of each job. No parameters.

```json
{
  "status": "ok",
  "generated_at": "2026-12-18T23:30:00Z",
  "instruments": 1646,
  "stale_quotes": 0,
  "instruments_behind": 251,
  "markets_behind": [],
  "jobs": [
    {"job": "eod", "status": "ok", "finished_at": "2026-12-18T23:12:04Z",
     "items_ok": 1646, "items_failed": 0}
  ],
  "freshness": [
    {"mic": "XETR", "instruments": 342, "oldest_last_date": "2026-12-17",
     "newest_last_date": "2026-12-18", "instruments_behind": 251, "stale_quotes": 0}
  ]
}
```

`status` is `ok`, `degraded` (a job failed, or a market's **stalest** instrument is more
than 4 days old) or `down`.

**Read `oldest_last_date`, not `newest_last_date`, to judge whether a market is current.**
A venue is only as fresh as its worst instrument, and the two differ in normal operation:
Yahoo publishes some lines' closes hours after others, so `instruments_behind` is
routinely nonzero for part of the day and deliberately does **not** degrade the status.
It is reported so a partial lag is visible rather than hidden behind an aggregate.

---

## Caching

| Endpoint | Edge TTL |
|---|---|
| `/v1/history` | 1 hour (6 hours outside market hours) |
| `/v1/instruments` | 1 hour |
| `/v1/fx` | 1 hour |
| `/v1/quotes` | 30 seconds |
| `/v1/intraday` | 60 seconds |
| `/v1/health` | 30 seconds |

`ETag` and `Last-Modified` are set on every response; send `If-None-Match` and expect
`304`. History objects change once a day at most, so a conditional request is almost
always free.

## Unknown parameters are rejected

Any query parameter an endpoint does not implement returns **400 `unsupported_parameter`**,
naming what it does accept. Accepting and ignoring a parameter is worse than refusing it:
it returns a plausible answer to a question you did not ask. `?mic=` instead of
`?exchange=`, and an `?offset=` that quietly served page 1, both produced wrong numbers
here before this rule existed.

The single exception is `_`, which every endpoint ignores. The edge caches on the full
URL, so `?_=<anything>` is the documented way to bypass a cache entry -- useful when
`/v1/history` is holding a 6-hour body you have just replaced.

## Errors

```json
{"error": "unknown_symbol", "message": "No instrument matches 'NOPE'.", "status": 404}
```

| Status | When |
|---|---|
| 400 | a parameter is malformed — the message names which |
| 404 | the symbol or currency variant does not exist |
| 429 | the daily request ceiling is exhausted (see below) |
| 503 | upstream storage is unreachable; retry with backoff |

## Limits, honestly stated

This runs entirely on free tiers. The binding constraint is **100,000 requests per day
across the whole API**, resetting at 00:00 UTC. Past that, every request fails for the
rest of the day — there is no degraded mode. At roughly 20 calls per user per day that
is about 5,000 daily active users.

Batch aggressively: one `/v1/quotes` call with 100 symbols costs the same as one with
one. Cache client-side and honour `ETag`.

## Stability

`/v1` is the contract. Fields will be added; existing fields will not change type or
meaning without a new version.

`slug` is permanent. `symbol` is not — treat it as a display label and a lookup key, not
as an identifier to store.

The base URL will move to a custom domain. Make it configurable.

## Data sources and licensing

Prices come from Yahoo Finance and Stooq, whose terms do not permit redistribution.
Serving them through this public API is an accepted risk for a hobby project; it is not
suitable to build a commercial product on. Every source sits behind an adapter interface
precisely so a licensed provider can replace them without a schema or API change.

FX rates come from [Frankfurter](https://frankfurter.dev) (ECB data), which **does**
permit commercial use. Instrument identity comes from OpenFIGI, an open standard that is
free to redistribute.
