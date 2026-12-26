# Kibot handover — building a historical price database

Everything here was verified against the live API on 2026-12-26, not taken from
documentation alone. Where the docs and observed behaviour disagree, the
observed behaviour is what's written down, and the disagreement is noted.

Working reference implementations live in this repo:
`kibot_test.py` (multi-ticker daily pull + quality checks) and
`astr_chart.py` (single ticker, adjusted + unadjusted, split detection, chart).

---

## 1. Read this before designing the ingestion

**The free guest account will not license a bulk database build.** It works
technically — you can pull any US stock or ETF, full history, right now — but
Kibot's API access page says a script pulling a few symbols on a schedule is
allowed and that *"Pulling many symbols, even once, is not covered."*

So: use guest for development, prototyping and schema work. Before you ingest
a real universe (hundreds or thousands of symbols), buy a subscription. Treat
this as a hard gate on the project, not a detail — the architecture is the same
either way, only the credentials change.

The rest of the licence, which shapes what the database may be used for:

- Storing it in your own database and analysing it is **internal use** — allowed.
- Data already downloaded is **yours to keep permanently**, including after a
  subscription lapses. There is no delete-on-termination clause.
- You may **not** resell or redistribute the raw data, and *"the price data
  itself may not be sent to visitors or app users."* Charts may be shown as
  pictures. A handful of individual prices may be quoted in text; tables,
  series and downloadable price lists may not.
- Derived output (equity curves, statistics, backtest summaries) may be shared
  or sold, provided prices cannot be reconstructed from it. That excludes
  derived *series* such as a moving average of closes.
- Scope is two computers. A production server plus a dev laptop is already both.

Practical consequence for the app layer: **render charts server-side and send
images or single values, never the series as JSON.** A normal client-side chart
library ships the whole array to the browser, where anyone can read it off the
network tab — that is the raw data, sent to an app user.

---

## 2. API basics

Base URL: `https://api.kibot.com/` — query string only, no request body.
Responses are **CSV with no header row**.

### Authentication

```
https://api.kibot.com/?action=login&user=guest&password=guest
```

Guest is the documented free account. Successful login returns `200 OK` plus an
authorizations block. For guest it is:

```
guesttick,1/1/2014,tickbidask,stocks
guestminute,1/1/1998,1,stocks
all stocks,1/1/1900,daily,stocks
etfs,1/1/1900,daily,stocks
```

Read that as: **daily data, all US stocks and ETFs, no start-date floor.**
Intraday is not available to guest despite the first two lines.

You can skip `action=login` entirely and put `&user=&password=` on every data
request. That is simpler and avoids session-state bugs — **recommended for a
batch ingester.**

### Errors are returned as HTTP 200

This is the single most important mechanical detail. A failed request still
carries status 200; the error is the body text. Never branch on the HTTP code.

Parse the body: an error begins with a 3-digit code and a message.

| Body | Meaning | Handling |
|---|---|---|
| `404 Symbol Not Found` | symbol not in catalogue | skip, log, continue |
| `402 Unauthorized. 'guest' account is not authorized for X` | out of entitlement (indexes, futures, forex) | skip |
| `400 Bad Request. Invalid Period.` | no `startdate` **and** no `period` | fix the request |
| `400 Bad Request. Invalid Interval` | intraday requested on a daily-only account | skip |
| `400 Bad Request. Adjustment data is not available to guest users.` | `action=adjustments` on guest | see §4 |
| `403 Login Failed` | bad credentials | abort the run |
| `403 Connection limit exceeded` | more than 5 concurrent connections | back off |
| `407 Already logged in for N minutes as 'guest'` | a prior session is still live | **not an error** — proceed |
| `401 Not Logged In` | session expired (20-min idle) | re-login and retry |
| `429 ...` | data budget or too many concurrent downloads | exponential backoff |

`407` bit me during development: a previous run's session is still inside the
20-minute idle window and login "fails". Accept `200` and `407` as success.

### Other actions

- `action=status` → `200 OK`, logged-in user, server time. Cheap health check.
- `action=logout` → ends the session.
- `action=adjustments` → **blocked for guest** (see §4).

---

## 3. Fetching daily history

```
https://api.kibot.com/?action=history&symbol=AAPL&interval=daily
    &startdate=01/01/1900&user=guest&password=guest
```

Returns `date,open,high,low,close,volume`, dates as `MM/DD/YYYY`, ascending,
**no header row**.

Verified parameter behaviour:

| Parameter | Behaviour as observed |
|---|---|
| `symbol` | Case-insensitive. `aapl` == `AAPL`. |
| | Class shares accept **either separator**: `BRK.B` and `BRK-B` return identical data. |
| `interval` | `daily`, `weekly`, `monthly`, `yearly` all work on guest. Intraday does not. |
| `startdate` | `MM/DD/YYYY` or `YYYY-MM-DD`. `01/01/1900` reliably means "everything". |
| `enddate` | Only honoured together with `startdate`. **Inclusive** of the end date. |
| `period` | Last N calendar days from today. **Silently ignored if `startdate` is also present** — startdate wins. Don't send both. |
| `type` | `stocks` is the default and covers ETFs. `&type=etfs` also works. You do **not** need to classify a symbol before requesting it. |
| `unadjusted=1` | Raw traded prices. |
| `splitadjusted=1` | Split-only adjustment. |
| *(none of the above)* | Default is **fully adjusted** — splits *and* dividends. |

One request returns the entire history. AAPL is ~11.6k rows / ~600 KB. There is
no pagination to handle.

### Verified coverage

Kibot returns the **exact first trading day** for every ticker tested — no
truncation, no padding:

| Ticker | First row | First trading day | Rows |
|---|---|---|---|
| AAPL | 1980-12-12 | 1980-12-12 | 11,601 |
| MSFT | 1986-03-13 | 1986-03-13 | 10,276 |
| SPY | 1993-01-29 | 1993-01-29 | 8,535 |
| QQQ | 1999-03-10 | 1999-03-10 | 6,993 |

**Delisted tickers are retained.** ASTR (Astra Space, taken private July 2024)
returned 765 rows ending 2024-07-17, its real last trading day. Assume the
catalogue includes dead symbols and design the universe table to hold them.

---

## 4. Adjustment semantics — read carefully

Three variants of the same series, selected by flag:

| Request | Meaning |
|---|---|
| default | fully adjusted (splits + dividends) |
| `&splitadjusted=1` | splits only |
| `&unadjusted=1` | raw traded prices |

Confirmed distinct: AAPL's 1980-12-12 close is `0.09805` default, `0.128348`
split-only, and ~$28 unadjusted.

**Store at least unadjusted plus one adjusted variant.** Adjusted values are
restated every time a corporate action occurs, so an adjusted-only database is
not reproducible — yesterday's stored history silently stops matching a fresh
pull. Unadjusted is the stable record.

Four traps found in practice, all from the ASTR case:

1. **Volume is adjusted too.** The adjusted feed divides pre-split volume by the
   split ratio. For charts or liquidity filters, take volume from the
   unadjusted series.

2. **Row counts differ between variants.** ASTR returned 765 adjusted rows but
   934 unadjusted, because the unadjusted series includes the pre-merger SPAC
   shell (flat $10.00 from 2020-10-06) while the adjusted series starts at the
   merger. Do **not** assume you can join the two on row index — join on date,
   and expect dates present in one and absent from the other.

3. **`action=adjustments` is blocked for guest**, so you cannot fetch the split
   and dividend calendar directly. Derive splits instead: pull both variants and
   compute `adjusted_close / unadjusted_close` per date. That ratio is the
   cumulative adjustment factor and **steps to 1.0 on the effective date**.

   For ASTR it was exactly `15.0000` through 2023-09-13 and `1.0000` from
   2023-09-14 — a 1-for-15 reverse split effective 2023-09-14.

   Do **not** infer the split from the overnight price jump. I tried that first
   and got "1-for-13", because the stock also fell 13% that day. The ratio
   method is exact; the price-jump method is not.

4. **OHLC and close can disagree slightly between variants.** On ASTR's
   2021-07-01, open/high/low are exactly 15× the unadjusted values but close is
   192.303 where 15× would give 193.50, and volumes don't reconcile either.
   Probably different close definitions (official/consolidated vs last trade),
   but unconfirmed. Don't build an equality assertion on close across variants —
   use a tolerance, or validate on open/high/low.

---

## 5. Rate limits and politeness

Documented: **5 parallel connections per account**, shared across API, FTP and
their agent, from one IP. Exceeding it returns `403 Connection limit exceeded`.
Sessions idle out after 20 minutes. Their own guidance suggests 100–500 ms
between requests, and their sample code uses 5 workers with exponential retry.

No requests-per-second or daily cap is published, but a `429` mentioning a
"data budget" exists, so one is enforced somewhere and you will not find its
value in the docs. Discover it empirically and back off hard.

For an ingester:

- Serial with a 1–2 s pause is plenty. A full-history pull is one request per
  symbol — 500 symbols at 2 s is under 20 minutes. Don't parallelise to 5 just
  because you may.
- Exponential backoff (1, 2, 4, 8 s) on `401`, `403`, `429`.
- Checkpoint after every symbol so a mid-run failure resumes instead of
  restarting. Expect to hit an undocumented limit on the first large run.
- Send credentials per request rather than holding a session.

---

## 6. Suggested ingestion design

```
symbols(symbol PK, asset_type, first_date, last_date, is_delisted,
        last_fetched_at, status)
prices(symbol, date, variant, open, high, low, close, volume,
       PRIMARY KEY (symbol, date, variant))
        -- variant ∈ {'unadjusted','split','adjusted'}
splits(symbol, effective_date, factor, derived_from)
fetch_log(symbol, variant, requested_at, http_body_prefix, rows, outcome)
```

Notes that follow from §4:

- Make `prices` idempotent on `(symbol, date, variant)` and **upsert**; adjusted
  values legitimately change over time, so re-pulls must overwrite, not append.
- Keep `unadjusted` as the source of truth. Treat `adjusted` as a cache you can
  always rebuild.
- Populate `splits` from the ratio method, and re-derive it whenever a symbol is
  re-pulled.
- Log the first ~100 chars of every response body. Because errors are HTTP 200,
  this is the only forensic trail when a symbol silently returns nothing.
- For incremental updates, `&period=<N>` with no `startdate` is the clean way to
  get the last N calendar days. Re-pull a 5–10 day overlap and upsert, so late
  corrections land.

### Validation worth running on every ingest

From `kibot_test.py`, all four tickers came back clean on these:

- duplicate dates
- dates not ascending
- zero/negative OHLC
- zero volume
- largest calendar gap (>10 days is suspicious; note the genuine 7-day
  2001-09-10 → 2001-09-17 gap for the 9/11 closure, which is correct data)
- first row vs known first trading day, where you have one

---

## 7. Known-good snippets

Login tolerant of a live session:

```python
body = api_get(action="login", user=USER, password=PASSWORD)
if not body.lstrip().startswith(("200", "407")):   # 407 = already logged in
    raise SystemExit(body)
```

Error detection, since HTTP status is useless here:

```python
def is_error(text):
    head = text.lstrip()[:3]
    return head.isdigit() and head != "200"
```

Split derivation from the two variants:

```python
ru = {r["date"]: r["close"] for r in unadjusted}
prev = None
for r in adjusted:
    if r["date"] not in ru or ru[r["date"]] <= 0:
        continue
    ratio = r["close"] / ru[r["date"]]
    if prev and prev[1] > 1.05 and ratio < 1.05:
        print(f"split effective {r['date']}, factor {prev[1]:.4g}")
    prev = (r["date"], ratio)
```

---

## 8. Open questions for whoever picks this up

- The actual `429` data budget is undocumented. Find it before a large run.
- Whether the paid tiers change daily-history depth or only unlock intraday —
  guest already returns full daily history, so there may be nothing to gain
  for a daily-only database beyond the licence to pull many symbols.
- The close/volume discrepancy between variants (§4.4) is unexplained.
- Kibot publishes no licensing email; `/contact.html` is the only route if you
  need written confirmation of a display pattern.
