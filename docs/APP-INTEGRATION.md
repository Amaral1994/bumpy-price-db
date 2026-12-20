# Answers for the app session

Written 20 Dec 2026 against the live system. Every figure here was measured, not estimated.
No credential values appear in this document.

## Read this first: three answers that change your adapter

**1. The app must not touch Postgres or R2 at all.** Not PostgREST, not supabase-js, not
signed URLs. Everything goes through one public read API:

    https://bumpy-price-api.pages.dev

No API key. No SDK. Plain HTTPS + JSON. That is the whole access story, and §10 below
explains why the direct paths are closed rather than merely discouraged.

**2. `resolve(ISIN)` cannot be implemented, and `search` cannot match ISIN.** ISIN is a
nullable enrichment column, populated on **262 of 1,646 listings (16%)**, and it is not
exposed on any endpoint. This is a deliberate architectural decision, not an oversight —
see §2. Your interface needs a different key; the system's stable identifier is `slug`.

**3. Split events now exist — and §5 of this document has been corrected.** They were
missing when this was written; `/v1/actions/{symbol}` now serves them. More importantly,
my original claim that "closes are raw" was **wrong**: `close` is **split-adjusted**.
Read §5 before touching your adjustment logic.

---

## 1. Schema

Full DDL: [`db/migrations/0001_init.sql`](../db/migrations/0001_init.sql), plus 0002–0008.
Ten tables: `sources`, `instruments`, `daily_prices`, `intraday_bars`, `latest_quote`,
`fx_daily`, `fx_latest`, `corporate_actions`, `data_flags`, `job_runs`.

Since the app never reads Postgres, treat the DDL as background. The API response shapes
in §10 are your actual contract. The two tables worth knowing:

```sql
create table instruments (
    id               integer generated always as identity primary key,
    slug             text        not null unique,   -- IMMUTABLE, '{composite_figi}-{mic}'
    composite_figi   char(12)    not null,          -- natural key, with mic
    mic              char(4)     not null,          -- ISO 10383 *operating* MIC
    share_class_figi char(12),                      -- links cross-listings of one share class
    isin             char(12),                      -- enrichment, 16% populated, NOT a key
    symbol           text        not null,
    name             text        not null,
    type             text        not null check (type in ('stock', 'etf')),
    currency         char(3)     not null,          -- ISO 4217 native trading currency
    price_unit       text        not null default 'major'
                         check (price_unit in ('major', 'minor')),  -- 'minor' = GBp/ILA/ZAc
    timezone         text        not null,          -- IANA tz of the exchange
    yahoo_symbol     text, stooq_symbol text,       -- mapping columns only, never keys
    first_date       date, last_date date,
    is_active        boolean     not null default true,
    constraint instruments_figi_mic_key   unique (composite_figi, mic),
    constraint instruments_symbol_mic_key unique (symbol, mic)
);

create table daily_prices (
    instrument_id integer        not null references instruments (id) on delete cascade,
    trade_date    date           not null,          -- exchange-local trade date
    open numeric(18,6), high numeric(18,6), low numeric(18,6),
    close         numeric(18,6)  not null,
    adj_close     numeric(18,6),
    volume        bigint,
    source_id     smallint       not null references sources (id),
    primary key (instrument_id, trade_date),
    constraint daily_prices_sane check (close > 0 and ...)   -- rule 6, enforced in storage
);
```

`numeric(18,6)` throughout, and the API casts every price column `::text` so decimals
survive the wire. See §10 on parsing.

**Volumes (measured 19 Dec 2026):**

| | |
|---|---|
| Instruments | **1,646** active listings |
| Daily price rows in R2 | **9.77M** across all currency variants |
| `daily_prices` in Postgres | 817k rows — a 2-year hot slice only |
| R2 total | **610 MB** of a 10 GB allowance |
| Postgres total | **122 MB** of 500 MB |

### Real sample rows

```jsonc
// GET /v1/instruments?search=AAPL
{"symbol":"AAPL","slug":"bbg000b9xry4-xnas","name":"Apple Inc.","type":"stock",
 "mic":"XNAS","currency":"USD","country":"US","first_date":"1980-12-12",
 "last_date":"2026-12-18","is_active":true}

// GET /v1/quotes?symbols=AAPL
{"symbol":"AAPL","slug":"bbg000b9xry4-xnas","price":"337.760010","currency":"USD",
 "prev_close":"328.730011","change":"9.029999","change_pct":"2.746935",
 "as_of":"2026-12-18T00:00:00+00:00","market_state":"closed","is_stale":false}

// GET /v1/fx?base=USD&quote=EUR
{"base":"USD","quote":"EUR","date":"2026-12-18","as_of":"2026-12-18","rate":"0.9342301943"}
```

---

## 2. Instrument identity

**A listing is identified by `slug`** — `{compositeFIGI}-{MIC}` lowercased, e.g.
`bbg000b9xry4-xnas`. It is **immutable**: R2 object paths are built from it, so it is
never recomputed for an existing row. Persist this against a holding, not a ticker.

The natural key underneath is **`(compositeFIGI, MIC)`**. Bloomberg's composite FIGI is an
open standard, free to redistribute — which matters for §12.

**Why not ISIN.** The original design keyed on `(ISIN, MIC)` and it had to be abandoned:

- **No free bulk ISIN source exists.** Wikipedia constituent tables carry none. Euronext's
  endpoint is behind antibot protection. LSE and SIX have no free bulk route. US ISIN
  requires CUSIP, which is licensed. Only Xetra publishes an authoritative file.
- **`(ISIN, MIC)` is not even unique.** Measured: four Amundi/BNP ETFs run *two* Xetra
  lines under one ISIN, differing only in trading currency (IE0003XJA0J9 trades as WEBN in
  EUR and WEBQ in USD, both on XETR), each with its own composite FIGI.
- **ISIN reference data is itself licensed** by national numbering agencies, so
  redistributing it through a public API is an exposure FIGI doesn't carry.

So: `isin` is stored where known (262 rows, mostly Xetra), is **not exposed by the API**,
and is never a key. If the app needs ISIN lookup, say so — it's a real feature request,
and the honest answer today is that no free path covers the universe.

**Yes, one company appears on several exchanges as several rows.** Separate instruments
with separate slugs, prices and currencies. `share_class_figi` links cross-listings of one
share class. Treat them as independent instruments; they genuinely are — different venue,
currency and trading hours.

**Crypto: not included.** No adapter, no rows, no schema. A prior investigation found
OpenFIGI returns 27 FIGIs for `BTC-USD` with `compositeFIGI` null on all of them, so
crypto cannot enter through the existing identity scheme at all. Unbuilt and currently
deprioritised.

---

## 3. Coverage

- **Types:** stocks and ETFs only. No funds, no indices, no crypto, no bonds.
  `type` is `'stock' | 'etf'` and comes from OpenFIGI's `securityType`, authoritatively.
- **15 venues:** `XNAS`, `XNYS`, `ARCX`, `XASE` (US); `XETR`, `XLON`, `XPAR`, `XAMS`,
  `XBRU`, `XMAD`, `XLIS`, `MTAA`, `XSWX`, `XSTO`, `XCSE`, `XHEL` (Europe).
  Nordic and Belgian coverage is thin — OMX Stockholm 30 yields 8 of 30, BEL 20 yields 11
  of 21. Known gap, deprioritised.
- **History depth:** maximum available per instrument. AAPL goes back to **1980-12-12**
  (11,598 daily bars). Read `first_date` per instrument rather than assuming — and note
  §6, converted variants are shorter.
- **Updates:** GitHub Actions cron, no webhooks.
  - EOD daily at 23:00 UTC Mon–Fri, with a 12:00 UTC Tue–Sat catch-up pass
  - Intraday every 30 min, 08:00–21:00 UTC weekdays
  - Housekeeping 02:30 UTC
  GitHub cron is best-effort: 10–30 minute delays and occasional skipped firings are
  routine. Don't build anything that assumes a precise arrival time.

---

## 4. Price history: where it lives

**Split between both, by design.** R2 is the system of record; Postgres holds only a hot
slice. `/v1/history` never reads Postgres — Supabase's 5 GB egress is the binding limit,
so the deep history must not come from there.

**R2 object keys** (real examples):

    history/bbg000b9xry4-xnas/native.full.ndjson.z      everything before the current year
    history/bbg000b9xry4-xnas/native.recent.ndjson.z    the current year
    history/bbg000b9xry4-xnas/manifest.json

`currency ∈ {native, USD, EUR, GBP}`, so **four variants per instrument**, each split into
`full` + `recent`. The split exists so an EOD run rewrites only the current year:
**19.8 KB per instrument instead of 572 KB, a 96.5% saving**, measured.

The two parts are served **concatenated**, as a **single gzip member**. Each part is a raw
deflate fragment ending at a `Z_SYNC_FLUSH` boundary, so the edge frames the pair with a
10-byte gzip header, a 2-byte final block and an 8-byte trailer taken from the manifest —
**zero decompression**, which is what keeps the read path inside the 10 ms edge CPU budget.

> **Corrected 20 Dec 2026.** This used to be two *standalone* gzip members. RFC 1952 does
> make that a valid stream, but HTTP clients disagree: on `MSFT.XNAS` Node returned all
> 10,272 rows, **Chromium returned 10,029 and raised nothing**, curl returned 10,029 and
> exited 23. The rows dropped were the current year. If you tested against the API before
> 20 Dec and saw a series ending on 31 December of last year, that was this, not your
> parser. **Compare `x-rows` with the number of rows you parse** — see §5.

**Format: gzipped NDJSON, one positional array per line.** Not Parquet (won't parse in
10 ms), not CSV, not objects.

Real first and last lines of `history/bbg000b9xry4-xnas/native.*`:

```json
["1980-12-12",0.128348,0.128906,0.128348,0.128348,0.098048,469033600]
["1980-12-15",0.12221,0.12221,0.121652,0.121652,0.092933,175884800]
["1980-12-16",0.113281,0.113281,0.112723,0.112723,0.086112,105728000]
...
["2026-12-18",331.720001,338.799988,326.329987,337.76001,337.76001,146100300]
```

**No header line.** The order is fixed and will not change within `/v1`:

| 0 | 1 | 2 | 3 | 4 | 5 | 6 |
|---|---|---|---|---|---|---|
| date | open | high | low | **close** | **adj_close** | volume |

Elements 1–3, 5 and 6 may be `null`; date and close never are.

**Sizes:** 610 MB total across 9.77M rows and ~11,500 objects. Per instrument that is
~370 KB across all four variants; AAPL's native series is 11,598 rows. `recent` grows
through the year, from ~0 in January to ~20 KB by December. Always gzip.

`manifest.json` carries `slug`, `symbol`, `native_currency`, `price_unit`, `source`,
`updated_at` and a `variants` map with per-currency `rows`, `first_date`, `last_date` and
byte counts. The app never fetches it — the API reads it and surfaces the useful parts as
response headers (§10).

---

## 5. Price adjustment — CORRECTED 20 Dec 2026

> **I got this wrong in the first version of this document and you must re-read it.**
> I wrote "closes are RAW, neither split- nor dividend-adjusted". That is false for
> splits. **`close` is split-adjusted.** Your original assumption — that prices are
> split-adjusted and historical *quantities* need scaling — was correct, and the fix you
> described ("storing the adjustment basis per row and only correcting when the series is
> adjusted") would, applied to my wrong claim, have double-adjusted every split. Please
> don't change your domain layer on the strength of what I said.

**Measured, decisively:**

| Date | `close` | `adj_close` | split |
|---|---|---|---|
| 2020-08-28 | **124.807503** | 120.863838 | — |
| 2020-08-31 | 129.039993 | 124.962570 | **4-for-1** |

AAPL's contemporaneous close on 2020-08-28 was **$499.23**. The series says `124.807503`,
which is 499.23 ÷ 4. Yahoo **back-adjusts the whole history** for splits even with
`auto_adjust=False`, which is what the adapter requests. Checked across all five AAPL
splits: **no cliff at any of them** in element 4.

So, precisely:

| | Split-adjusted | Dividend-adjusted |
|---|---|---|
| **element 4 — `close`** | ✅ **yes** | ❌ no |
| **element 5 — `adj_close`** | ✅ yes | ✅ yes |

**There is no raw close anywhere in the dataset.** Yahoo does not serve one. It is a
global property of the data, not a per-row or per-file flag, and adjusted/unadjusted rows
cannot coexist for one instrument.

What that means for you: **a 4-for-1 does not render as a 4× cliff.** It renders as
nothing at all, which is why split events matter for your *quantity* ledger rather than
for your price series. Scale historical quantities by the ratio, as you originally
planned; leave the prices alone.

### Split events — now available

`corporate_actions` was empty when I wrote the first version. It is now populated, and
served:

```
GET /v1/actions/{symbol}?kind=split          # or dividend, or all (default)
GET /v1/actions/bbg000b9xry4-xnas?kind=split

{"symbol":"AAPL","slug":"bbg000b9xry4-xnas","currency":"USD",
 "actions":[{"kind":"split","ex_date":"1987-06-16","ratio":"2.00000000"},
            {"kind":"split","ex_date":"2000-06-21","ratio":"2.00000000"},
            {"kind":"split","ex_date":"2005-02-28","ratio":"2.00000000"},
            {"kind":"split","ex_date":"2014-06-09","ratio":"7.00000000"},
            {"kind":"split","ex_date":"2020-08-31","ratio":"4.00000000"}]}
```

`ratio` is new/old as a decimal string. A split carries a ratio and no currency; a
dividend carries an amount and its currency. Cached 6 h, `?from=`/`?to=` supported,
`?kind=` filters. Refreshed weekly — splits are retroactive and rare.

### One warning about `adj_close`

**It can be garbage, including negative.** MB.MI returns values between -4.2e19 and
+1.8e22 across 2,487 of 10,188 rows. Any value ≤0 or ≥1e12 is read as missing and the row
is flagged `no_adj_close`: 11,196 rows over 12 instruments universe-wide. Where no
dividend adjustment applies, `adj_close` simply equals `close`.

## 6. Currency

**Stored per instrument** as `currency` (ISO 4217, the native trading currency), returned
on `/v1/instruments` and `/v1/quotes`.

**History is available native *and* pre-converted.** Four variants per instrument:
`native`, `USD`, `EUR`, `GBP`, precomputed at write time so the read path stays a byte
passthrough. Request with `?currency=`. Asking for an instrument's own currency returns
the native series — there is no duplicate USD copy of a USD instrument.

**Converted history is SHORTER than native.** Frankfurter's EUR series starts 1999-01-04,
so:

    GET /v1/history/AAPL.XNAS?currency=native  ->  x-first-date: 1980-12-12
    GET /v1/history/AAPL.XNAS?currency=EUR     ->  x-first-date: 1999-01-04

Each variant carries its own `first_date`. **Read `x-first-date` from the response rather
than the instrument's `first_date`**, or charts silently render truncated — a 1962 stock
has ~37y native and ~27y in EUR.

**FX rates are held and exposed** via `/v1/fx`, single date or series. EUR-base from
**1999-01-04**, 7,155 rates per currency, from Frankfurter (ECB reference rates; no key,
no quota, commercial use explicitly permitted). Non-EUR pairs are crossed through EUR.

**`price_unit` and the GBp trap.** LSE quotes ordinary shares in **GBp (pence)**, not GBP;
also ILA (Israel) and ZAc (South Africa). `price_unit` is `'major'` or `'minor'`.
**Normalisation to the major unit happens before storage and before any FX conversion**,
so everything the API serves is already in the major unit — you do not need to divide by
100. The field is informational. Getting the order wrong makes every LSE price 100× wrong
in every converted variant, which is why it's handled upstream.

---

## 7. Latest price vs daily close

**Both.** `latest_quote` is a real concept, served by `/v1/quotes`: `price`, `prev_close`,
`change`, `change_pct`, `currency`, `as_of`, `market_state` and `is_stale`.

Its freshness depends on the clock. The intraday job refreshes it every 30 min during
08:00–21:00 UTC weekdays; outside those hours it holds the last close. The sample above
shows `as_of: 2026-12-18T00:00:00+00:00` with `market_state: "closed"` — a Friday close,
read on a Sunday.

**Most recent daily close lands** after the 23:00 UTC EOD run, so a US close is available
roughly 2 hours after the bell. **European venues legitimately lag a session**: Yahoo
publishes a Xetra row with `Open` and `Volume` but a **NaN `Close`**, so the row is
correctly dropped and picked up once the close actually lands. Right now 251 of 1,646
instruments are one session behind for this reason. `/v1/health` reports it and it is
self-healing — don't treat it as an error.

**Intraday: yes.** `/v1/intraday/{symbol}` serves **30-minute bars for the last 5 days**,
native currency, Postgres-backed, UTC timestamps:

```jsonc
{"symbol":"AAPL","slug":"bbg000b9xry4-xnas","currency":"USD",
 "timezone":"America/New_York",
 "bars":[{"ts":"2026-12-18T14:30:00+00:00","o":"331.940002","h":"332.820007",
          "l":"326.329987","c":"330.079987","v":14411365}, ...]}
```

Note the short key names (`o/h/l/c/v`) — this payload repeats per bar.

---

## 8. Fundamentals

**None.** No market cap, revenue, EPS, dividend yield or beta. No table holds them and
none is planned. Prices, FX and instrument metadata only.

---

## 9. Search

`GET /v1/instruments?search=` matches **symbol and name**, case-insensitive substring, via
PostgREST `ilike`. Minimum two characters. Combine with `&exchange=XETR` (4-letter MIC) and
`&type=stock|etf`.

**No ISIN search** (§2). **No trigram index** — it's `ilike` over 1,646 rows behind a
1-hour edge cache, which is fine at this size and would not be at 100×. No RPC, no
materialised view. The one view that exists is `market_freshness`, for `/v1/health`.

**Pagination is cursor-based, not offset.** Follow `next_cursor`; `?offset=` returns
`400`. `limit` is 1–200, default 50.

```
GET /v1/instruments?exchange=XLON&limit=5
  -> items: [LSEG, ABF, AEP, ANTO, HTG], next_cursor: "162"
GET /v1/instruments?exchange=XLON&limit=5&cursor=162
  -> items: [AVON, BAG, BTRW, BKG, BLND]
```

---

## 10. Access path

**The app uses the read API. Nothing else.** To answer the sub-questions directly:

- **PostgREST / supabase-js directly: no.** Technically RLS would permit anon reads, but
  it would consume the 5 GB Supabase egress that is the system's binding constraint, with
  no edge cache in front of it. The API exists precisely to absorb that.
- **Edge Functions: none** (Supabase Edge Functions, that is). The API is a **Cloudflare
  Pages Function**, chosen over a Worker because the Cache API is a **no-op on
  `workers.dev`** and works on `*.pages.dev`.
- **RLS: enabled on all 11 tables**, with read-only `anon` policies; every write goes
  through `service_role` from GitHub Actions only. Two subtleties worth recording: a policy
  without a `GRANT` denies everything (that bug returned `42501` on every endpoint once),
  and a view has no RLS of its own unless `security_invoker = true`, or it reads straight
  past every policy beneath it. Both are now asserted by `check_db.py`.
- **R2: private.** Not public, no custom domain, no signed URLs. The Pages Function reads
  it through a binding, so no URL is ever minted and egress is free either way. `r2.dev` is
  rate-limited, uncached and documented as dev-only, which is why it isn't used.
- **Credential the app uses: none.** No key, no token, no signed URL. The only credential
  at the edge is the Supabase **anon** key, held as a Pages secret; `service_role` lives in
  GitHub Secrets and must never reach a client. Nothing to ship in the app bundle, and
  nothing to rotate on a release.

### The six endpoints

| Endpoint | Returns | Cache TTL |
|---|---|---|
| `/v1/quotes?symbols=` | latest price, up to **100 symbols per call** | 30 s |
| `/v1/history/{symbol}` | full daily series, gzip NDJSON | 1 h open / **6 h closed** |
| `/v1/intraday/{symbol}` | 30-min bars, last 5 days | 60 s |
| `/v1/instruments` | catalogue, search, cursor paging | 1 h |
| `/v1/fx` | rates, single date or series | 1 h |
| `/v1/health` | per-venue freshness | 30 s |

### Mapping your interface onto it

| Your method | Call | Caveat |
|---|---|---|
| `getQuotes(ids)` | `GET /v1/quotes?symbols=a,b,c` | batch up to 100; **one call, not N** |
| `getHistory(id, from, to, interval)` | `GET /v1/history/{id}?currency=` | `from`/`to` are **rejected**, see below; `interval` is daily only (intraday is a separate endpoint); **no split events** |
| `search(query)` | `GET /v1/instruments?search=` | name + ticker only, **no ISIN** |
| `resolve(ISIN)` | — | **not implementable**, see §2 |

**`from`/`to` return `400` on `/v1/history` by design.** Filtering would mean
decompressing and re-encoding the stream, which 10 ms of CPU cannot pay for. Fetch the
series once, slice client-side, and use `x-first-date` / `x-last-date` to decide whether to
fetch at all. For a local-first app that's the right shape anyway.

### Identifier forms accepted in the path

Measured just now:

| Form | Example | Result |
|---|---|---|
| `SYMBOL.MIC` | `ULVR.XLON` | ✅ **use this** |
| Bare symbol | `AAPL` | ✅ — but `409 ambiguous_symbol` if it trades on several venues |
| Provider symbol | `ULVR.L`, `BMW.DE` | ✅ accepted |
| **`slug`** | `bbg000b9xry4-xnas` | ❌ **404** |

~~Note the trap: `slug` is the only immutable identifier and `/v1/instruments` returns it,
but it is **not accepted as a path parameter**.~~ **Fixed 20 Dec 2026** — `slug` is now
accepted wherever `SYMBOL.MIC` is, in either case. Persist `slug` and send it.

### Response headers on `/v1/history`

    content-encoding: gzip        <- the HTTP layer undoes it; response.text() is NDJSON
    x-first-date: 1999-01-04      <- per currency variant, not per instrument
    x-last-date:  2026-12-18
    x-rows:       7034            <- compare with what you parsed
    x-currency:   EUR
    x-variant:    EUR
    x-source:     yahoo
    etag:         W/"bbg000b9xry4-xnas-EUR-2026-12-18-7034"
    cache-control: public, max-age=21600

ETags are served and `304` works — use `If-None-Match` and you'll pay nothing for an
unchanged series.

**`content-encoding: gzip` now travels on a cache hit as well as a miss, and the body is
gzipped exactly once.** It was not, before 20 Dec 2026: Cloudflare's runtime compresses a
body to *match* that header rather than trusting it, so a miss served gzip-in-gzip and an
`identity` request had the header stripped — which is why `response.text()` handed you
binary whatever you asked for. Nothing on your side was wrong.

**Compare `x-rows` with the number of rows you parse, and treat a mismatch as a fetch
failure.** One integer comparison, and it is the only guard against a silent short read —
see §4 for the member-boundary bug it was added for.

### Parsing — this one bites silently

**JSON endpoints return prices as decimal STRINGS** (`"337.760010"`) specifically so cents
survive. **`/v1/history` returns bare numeric literals** in positional arrays, because the
bytes are streamed from R2 untouched and that is what the backfill wrote. They are exact
decimal literals — but `JSON.parse` hands you IEEE doubles, and `0.128348` does not survive
that. In React Native, read the raw text and parse with a decimal library, or accept drift.
Do not round-trip prices through `Number`.

### Errors

Standard shape: `{"error": code, "message": ..., "status": n}`. Codes you'll meet:
`bad_request` (400), `unsupported_parameter` (400), `not_found` (404),
`ambiguous_symbol` (409), `upstream_unavailable` (503).

**Any unrecognised query parameter is a 400**, naming what the endpoint accepts. The one
exception is `_`, allowed everywhere as a cache-buster — the edge keys on the full URL, so
`?_=<anything>` bypasses a cached entry. Useful when `/v1/history` is holding a 6-hour body.

---

## 11. Limits and cost

**Supabase free plan. The whole system is built to a $0/month constraint**, and the ceilings
are real rather than theoretical:

| Resource | Limit | Current use |
|---|---|---|
| **Pages/Workers requests** | **100k/day**, resets 00:00 UTC | — |
| Supabase DB egress | **5 GB/mo** — the real ceiling | ≈870k origin quote reads/mo |
| Supabase DB size | 500 MB | 122 MB |
| R2 storage | 10 GB-month | 610 MB |
| Edge CPU | **10 ms**, not configurable | drives the NDJSON/passthrough design |

**The 100k requests/day is the one to design around.** It's shared across every install:
roughly **5,000 daily users at 20 calls each**, and when it's gone the API returns errors
for everyone until 00:00 UTC. Concretely:

- **Batch `/v1/quotes`.** One call with 100 symbols costs the same as one with one symbol.
  A per-holding fetch loop is the single easiest way to burn the budget.
- **Cache history locally and use ETags.** It's by far the largest payload and it changes
  once a day at most.
- **Don't poll in the background.** A 30-second poll from one device is 2,880 requests/day.

One non-obvious multiplier: **the edge cache is per-colo, not global.** Measured — a
request from one country HIT an entry that a request from another MISSed seconds later.
So a 30 s TTL on `/v1/quotes` can cost one Supabase read *per edge location* per window,
not one worldwide. That's the real pressure on the 5 GB egress.

**PostgREST caps rows at 1,000 whatever `limit` says**, silently. It bit `/v1/health` once.
Irrelevant if you stay behind the API, which pages properly.

**R2 egress if the app fetched files directly: not applicable** — the bucket is private.
R2 egress is free in any case; the reason to route through the API is caching and not
exposing the bucket.

---

## 12. Sources and licensing — read before shipping

**Sources:** Yahoo Finance via `yfinance` (prices, intraday, corporate actions),
Frankfurter (ECB reference FX), OpenFIGI (identity resolution), Stooq (bulk backfill),
Alpha Vantage and Twelve Data (fallback/spot-check only).

**This needs a decision, not a reassurance:**

- **Frankfurter / ECB rates: fine.** No key, no quota, commercial use explicitly permitted,
  self-hostable.
- **OpenFIGI: fine.** FIGI is an open standard, free to redistribute — one reason identity
  is keyed on it rather than ISIN.
- **Yahoo and Stooq: their terms forbid redistribution.** Serving their data to other
  people's app installs is **not permitted** by those terms. This is recorded as *accepted
  risk* in the project brief (§2) for a public app, and it is the one open legal exposure
  in the system.

The architecture is built so this is fixable without a rewrite: every source sits behind a
`PriceSource` adapter, every price row records its `source`, and identity is keyed on FIGI
rather than on provider symbols. A licensed provider can be swapped in **without a schema
or API change and without re-deriving instrument ids**. That was the point of rules 3–5.

If the app is going to a public store, treat provider licensing as a launch blocker to
decide on deliberately — not something to discover later.

---

## Staging

**There is none, and there probably cannot be.** Supabase free allows **2 active projects**
and one is production. Whether the second is available depends on a question I have for
you: *does the app use Supabase directly for anything of its own* (auth, portfolios,
watchlists)? If yes, both slots are consumed and there is no staging project at all.

So: **point at production.** It's read-only from the app's side, the anon role cannot write,
and every endpoint is cached. The practical risk is the shared 100k/day budget — a test
loop that hammers it degrades the live app. If you need a safe target for load testing,
say so and I'll look at local Postgres in Docker; the schema creates the `anon` role when
absent, so it applies to a bare Postgres unchanged.

---

## What I need back

1. Does the app use Supabase (or any backend) directly, beyond this API? — decides staging.
2. Which identifier do you persist per holding?
3. Do you parse prices as decimal or as `Number`?
4. Do you send `?adjusted=` or `?offset=` anywhere? Both now 400.
5. Expected calls per app-open, and expected DAU.
6. Do you need split events, ISIN resolution, or slug-as-path-param? All three are real
   work I'd rather do than have you work around.
