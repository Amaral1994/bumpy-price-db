# CLAUDE.md

## Project

A $0/month cloud price database plus a read API, feeding a **public** investment-tracking
mobile app. Stocks and ETFs only (US + European exchanges), native trading currency, maximum
available daily history, plus FX rates so the app can convert.

`BRIEF.md` is the source of **requirements**. This file is the source of **rules**. Where they
conflict, this file wins — it carries the corrections found during the P0 research pass.

## Architecture (settled 4 Dec 2026)

- **GitHub Actions** (public repo, Python) runs backfill / daily EOD / `*/30` intraday jobs.
- **Cloudflare R2** is the system of record for history:
  `history/{instrument_id}/{cur}.full.ndjson.z` + `.recent.ndjson.z`, `cur ∈ {native,USD,EUR,GBP}`,
  plus `manifest.json`. Split full/recent so an EOD run rewrites only the current year.
  **Measured 10 Dec 2026: 19.8 KB per instrument versus 572 KB for a full rewrite — a 96.5%
  saving.** Note `recent` grows through the year, from ~0 in January to ~20 KB by December, so
  the earlier "~2 KB" figure was wrong. Each part is a **raw deflate fragment** ending at a
  Z_SYNC_FLUSH boundary, and the edge frames the pair as **one gzip member** with a 10-byte
  header, a 2-byte final block and an 8-byte trailer from the manifest — still **zero
  decompression**. Amended 20 Dec 2026: the parts used to be standalone gzip members, which
  RFC 1952 makes a valid stream and HTTP clients do not honour (see gotchas).
- **Supabase Postgres** holds only hot data: `instruments`, `latest_quote`, `daily_prices` (2y),
  `intraday_bars` (5d), `fx_daily`, `fx_latest`, `corporate_actions`, `job_runs`.
- **Cloudflare Pages Function on `*.pages.dev`** is the public read API. Chosen over a Worker
  because the Cache API is a **no-op on `workers.dev`** — it only works on custom domains and
  `*.pages.dev`. Keep routing and cache logic behind a thin seam: a custom domain is coming, and
  the move must be a config change, not a rewrite.

## Hard rules

1. **$0/month.** Raise anything that could cost money or breach a free limit *before* doing it.
2. **No secrets in code.** GitHub Secrets / Cloudflare secrets only. The repo is public — never
   use `pull_request_target` or `workflow_run` with secrets.
3. **Every source sits behind the `PriceSource` adapter interface.** No provider call outside an adapter.
4. **`(compositeFIGI, MIC)` is the stable natural key.** Amended 5 Dec 2026 — the original
   `(ISIN, MIC)` is unobtainable on free sources (see gotchas). `share_class_figi` links
   cross-listings of the same fund; `isin` is a **nullable enrichment column**, never a key.
   Provider symbols (`yahoo_symbol`, `stooq_symbol`, …) are mapping columns only, never keys.
   This is what makes swapping in a licensed provider possible without re-deriving instrument ids.
   **`slug` is immutable once assigned** — R2 object paths depend on it.
   Amended twice for delisted listings, in order of preference: a withdrawn composite keys
   on `share_class_figi` (0009), and a listing with **neither** FIGI keys on
   `(ticker, MIC)` (0014, taken 26 Dec 2026 for `ASTR`). The second is genuinely weaker —
   exchanges reassign tickers — so it is stated in `EXTRA_LISTINGS` as `slug_key`, never
   inferred, applies only when both FIGIs are absent, and `identity_kind` makes which one
   a row used queryable.
5. **Every price row records its `source`.**
6. **Never overwrite good data with empty, zero, or negative values.** Validate first; flag
   >50% day-over-day moves for review instead of writing them blind.
7. **Normalise GBp → GBP *before* any FX conversion.** Getting this order wrong makes every
   LSE price 100× wrong in every converted variant.
8. **R2 is the system of record for history; Postgres holds only the hot slice.**
9. **`/v1/history` never reads Postgres.** Supabase's 5 GB egress is the binding limit, not the
   500 MB of storage.
10. **The read path stays near-zero CPU.** Edge CPU is 10 ms and not configurable on free. Stream
    gzip bytes; never parse or re-serialise in the edge function.
11. **Gzipped NDJSON. No Parquet.** Parquet parsing will not fit in 10 ms.
12. **One failing source or ticker never fails a whole job.** Retries, partial success, clear logs,
    a `job_runs` entry every time.

## Budget ledger

Verified against provider docs on 4 Dec 2026. Re-verify before relying on any of it.
Update "Using" as the system grows.

| Resource | Free limit | Using | Notes |
|---|---|---|---|
| Supabase DB size | 500 MB / project | **122 MB** (full universe) | measured 19 Dec at 1,646 instruments — **under the ~200 MB projection**. Hot slice is 2y, so history depth does not affect it |
| Supabase active projects | 2 | — | app may claim the 2nd → no staging |
| Supabase DB egress | 5 GB/mo | — | **the real ceiling**: ≈870k origin quote reads/mo |
| Supabase backups | none on free | — | R2 is the backup; dump metadata nightly |
| R2 storage | 10 GB-month | **610 MB** (full universe) | **measured 19 Dec: 610 MB (6%)** across 9.77M rows. The 0.94 GB extrapolation from 50 instruments ran high |
| R2 Class A (writes) | 1M/mo | ~1,050 + 4/day (backups) | ~11,500 objects at full universe; EOD writes 3 `recent` + 1 manifest per instrument = **6,592/day ≈ 145k/mo (15%)** |
| R2 Class B (reads) | 10M/mo | — | egress itself is free |
| Pages/Workers requests | 100k/day (resets 00:00 UTC) | — | ≈5,000 DAU at 20 calls/user; **over = API errors all day** |
| Pages/Workers CPU | 10 ms, not configurable | — | drives rules 10 and 11 |
| Subrequests | 50/request | — | Cache API calls count against this |
| KV | 1 GB, 100k reads/day, **1,000 writes/day** | — | config only — cannot hold quotes |
| D1 | 5 GB, 5M rows read/day, **100k rows written/day** | — | weak Plan B: backfill alone would take ~80 days |
| GitHub Actions | free on public repo + standard runners | — | does not consume the $12/mo allowance |
| Frankfurter | no key, no quota | 7,155 rates/currency | EUR-base from 1999-01-04; commercial use permitted; self-hostable |
| Stooq | **unreachable as of 26 Dec 2026** | — | every path now returns a JS proof-of-work bot gate, `/q/d/l/` and the `/db/` bulk ZIPs alike, for `aapl.us` as much as anything obscure. Passing it means defeating bot detection, so **Stooq is off the table as the second source**, not merely awkward |
| OpenFIGI | 10 jobs/req, 25 req/min, no key | 1,847 lookups (cached) | identity resolution; ~8 min for the universe |
| Alpha Vantage | 25/day (5/min), **`outputsize=full` is premium** | 8 requests (1 Jan 2027) | re-confirmed on a live key: `full` returns a "premium feature" message on HTTP 200, so the free tier serves only the latest **100 daily bars**. Cannot backfill. **But it keeps delisted series** — see the gotcha |
| Twelve Data | 800/day (8/min) | — | fallback / spot check only |
| Kibot | guest: full daily history, US stocks+ETFs, no date floor; 5 parallel conns; undocumented `429` data budget | 9 requests (ASTR, CBSX) | **keeps delisted series** and serves a genuine unadjusted variant. Licence allows "a few symbols on a schedule", **not** bulk; redistribution forbidden at every tier. US only (819 of 1,690). No intraday on guest |

## Known gotchas

- **Minor currency units:** LSE quotes GBp (pence), not GBP. Also ILA (Israel) and ZAc (South
  Africa). Store `price_unit` per instrument and normalise consistently. Yahoo is inconsistent
  about this for some LSE-listed ETFs — sanity-check against ISIN peers.
- **Converted history is shorter than native history.** Frankfurter's EUR series starts
  1999-01-04. A stock with history from 1962 has ~37y native but only ~27y in EUR. **Each
  currency variant carries its own `first_date`**, and `API.md` must say so, or the app will
  silently render truncated charts.
- **One ETF, many listings.** The same fund on Xetra/LSE/Euronext in different currencies is a
  separate instrument each. Link them via ISIN.
- **FX history is a P2 dependency, not P3.** Precomputing the USD/EUR/GBP R2 variants needs the
  full daily rate series up front, so Frankfurter had to land with the backfill.
- **Trading days differ by exchange.** Use exchange-local trade dates and per-exchange holiday
  calendars (`exchange_calendars`).
- **Yahoo's adjusted close can be garbage, including negative.** MB.MI (Mediobanca) returns
  `Adj Close` between **-4.2e19 and +1.8e22** across 2,487 of 10,188 rows, which crashed the
  backfill with `decimal.InvalidOperation` before `PRICE_MAX` existed. Any value ≤0 or ≥1e12 is
  read as missing; raw `close` stays usable and a `no_adj_close:N` flag is raised. Affects
  total-return charts, not prices.
- **Yahoo's deep LSE history mixes price scales.** ULVR.L shows 104 day-over-day moves >50%,
  **103 of them in the 1990s and none after 1999**, oscillating ~50x between neighbouring days
  (including a print on 1990-01-01, a UK bank holiday). An isolated-spike filter removes only 30
  of them — the corruption comes in runs. Rule 6 flags these and keeps them, per spec; whether to
  truncate pre-1999 LSE history is an open product decision.
- **Confirmed: LSE ETFs quote in GBP, ordinary shares in GBp.** Measured — SHEL.L and ULVR.L
  report `GBp`, VUSA.L reports `GBP`. The source's own currency string is the authority on
  `price_unit`; the venue default is only a seed-time guess. The 246 seeded XLON rows are all
  FTSE constituents and all correctly `minor`, but the moment LSE-listed ETFs are added the
  venue default would be 100x wrong.
- **There is no raw close. `close` is split-adjusted; `adj_close` adds dividends.**
  Measured 20 Dec 2026 and it contradicts what this file and `yahoo.py` both said for two
  weeks: AAPL's 2020-08-28 close, $499.23 at the time, is stored as **124.807503** =
  499.23/4, the 4-for-1 of 2020-08-31 applied backwards. `auto_adjust=False` governs only
  the *dividend* adjustment, not the split one, and Yahoo serves no unadjusted series at
  all. None of AAPL's five splits produces a cliff in element 4.
  **The consequence is a correctness bug, not a labelling one:** a new split rewrites
  every past row at the provider, while EOD rewrites only the fetched window and leaves
  `full` untouched for the year. So the day a split lands, the series splices new-scale
  bars onto old-scale ones. `eod.restated` detects it by comparing re-fetched overlapping
  dates against what is stored, which catches any retroactive restatement and not just
  splits.
- **`yf.download` intermittently drops symbols that fetch fine alone.** GALP.LS was omitted
  from a mixed batch, then returned 6 bars on retry. The EOD job retries empties individually,
  and its multi-day window heals anything still missed on the next run.
- **Supabase's direct connection is IPv6-only on the free plan**, and GitHub Actions runners are
  IPv4-only. CI must use the **session-mode pooler** (`aws-0-<region>.pooler.supabase.com:5432`,
  username `postgres.<project-ref>`). The IPv4 add-on needs the paid Pro plan. Avoid the
  transaction pooler (6543): no prepared statements, which psycopg uses by default.
- **Yahoo serves another listing's prices under a `.L` ticker.** Measured on the
  full-universe run: `IHG.L` and `CPG.L` return **USD** major-unit prices, and `IHG.L`
  tracks the NYSE ADR `IHG` to a ratio of **0.9973 over 20 sessions** — it *is* the ADR.
  `BCG.L` and `MTLN.L` likewise return EUR from a continental line. The prices are
  internally consistent and not 100× wrong, but they belong to a different venue than the
  instrument's `(FIGI, XLON)` identity claims. Flagged `currency_mismatch` and kept per
  rule 6. **A currency disagreement means a wrong listing; a unit disagreement means a
  convention difference.** Do not merge the two flags again.
- **`price_unit` on XLON is a property of the instrument, not the venue.** For two weeks
  there were no genuine LSE-listed ETFs, so the predicted 100× unit error could not fire
  and `test_seed` asserted that *every* XLON row is `minor`. Adding `VWRL` on 21 Dec 2026
  fired it: LSE ETFs quote **GBP**, ordinary LSE shares quote **GBp**, and the venue
  default is `minor`. Confirmed by cross-check, which is the only way to settle it — the
  London, Amsterdam, SIX, Milan and Xetra lines of that one fund all converge on **€163.4**
  once converted, so the GBP reading is right and a `minor` reading would have stored every
  London price 100× small. The backfill re-asks the source and corrects the seed anyway
  (rule 7), but `instruments.price_unit` is *served to the app*, so it must be right in the
  seed too. `EXTRA_LISTINGS` carries an explicit `price_unit` override for this reason; set
  it only from a measured source currency string. The assertion is now per `type`.
  Separately, the two XLON rows typed `etf` (`EWG.L`, `SHC.L`) are ordinary FTSE 250 shares
  that Yahoo reports as `EQUITY` in `GBp`; their `minor` unit is correct and **their `type`
  is what is wrong**, which is why the per-type assertion keys on `type` being accurate.
- **`YFTzMissingError: possibly delisted` means three different things.** All three
  failures of the first full run wore that one message. `NDA.CO` is Nordea, very much
  alive: it lists in three countries and Yahoo disambiguates with a country suffix the
  ticker does not carry (`NDA-DK.CO`). `DL.BR` is Delta Lloyd, acquired 2017 — OpenFIGI
  answers *No identifier found* for its composite FIGI, which is the authoritative test.
  `AD.BR` was the trap: the seed name reads "Delhaize Group", which merged away in 2016,
  but OpenFIGI resolves `BBG00DGHM1G2` to **Koninklijke Ahold Delhaize N.V.** — FIGI, venue
  and ticker all correct, because Ahold Delhaize really does trade on Euronext Brussels.
  Yahoo simply has no Brussels feed. **Do not point it at `AD.AS`**: that is the Amsterdam
  line, already seeded as `bbg000bbbbr6-xams`, and reusing it would store Amsterdam prices
  under a Brussels slug — the `IHG.L` mistake made on purpose. Check the FIGI before
  believing a seed `name`.
- **A Yahoo symbol override must live in the generator, not the CSV.** `YAHOO_OVERRIDES`
  in `universe/mics.py` is keyed by `(ticker, MIC)`; editing `universe.csv` alone means the
  next `universe.build` silently reverts it.
- **A requested listing cannot come from the collectors, and must not be hand-edited in.**
  The universe is built from four index/screener sources, so a cross-listing no index names
  never appears however many names are added — `VWRL` existed only as Xetra's `VGWL`, the
  same fund under a ticker no London holder would search. Manual rows therefore live in
  `sources.EXTRA_LISTINGS` and are applied by `python -m pricedb.universe.add`, which runs
  them through `build.make_record` so an added row is shaped by the same rules as a
  generated one. Two things it must do and a full rebuild must not: a rebuild re-resolves
  1,646 FIGIs against sources that may have drifted, and `to_csv` on the whole frame does
  **not** round-trip the existing rows — the seed is CRLF, pandas writes LF, so adding one
  row produced a 1,647-line diff. `add` appends bytes instead. Check `share_class_figi`
  against the sibling listings to confirm it is the same fund (rule 4), and `(symbol, MIC)`
  against the seed, since Postgres is unique on that pair and a clash fails at load time.
- **Backfill resume was a lie until 19 Dec 2026.** The skip set came from
  `.cache/backfill_state.json`, which does not survive a GitHub runner, so every workflow
  run restarted from scratch — the 1,648 run re-fetched the 1,100 already done. It now
  derives from the **manifests** in R2 (written last, after every variant, so a
  half-written instrument is retried). One LIST, same trick as `eod.backfilled_slugs`.
- **`job_runs.status` has a CHECK, and a wrong value fails the job while reporting its
  success.** `loadaliases` passed `"success"`; the column accepts `running|ok|partial|
  failed`. The CHECK fires inside the UPDATE that closes the job, so the load **rolled
  back all 4,411 rows and reported itself as failed** — strictly worse than failing,
  because the summary goes too. Nothing caught it: 449 tests passed, `ruff` passed, and
  the dry run passed *because a dry run never reaches `finish_job`*. **The happy path of
  a reporting call is the one nobody exercises** — this is the sibling of the `notes`
  jsonb bug below, found the same way and a week apart. `db.JOB_STATUSES` now names the
  set, `finish_job` refuses anything else before touching the database, and a test greps
  every call site because the mistake is a literal, not a branch.
- **`job_runs.notes` is `jsonb`, and a bare Python `str` does not bind to it.** `text` has
  no implicit cast to `jsonb` in an `UPDATE SET`, so the first job that actually had a
  failure to report would have failed *while reporting it*. It never fired because no job
  had failed. Every job now writes a structured summary on success too, so the binding is
  exercised on every run rather than only on the bad day.
- **`eod` reads the seed CSV, not the `instruments` table.** That is why it reports 1,648
  while `instruments` holds only the 50 that have been loaded — `loaddb` populates the
  catalogue, so Postgres lists only instruments that actually have data. Not a bug, but
  the two numbers look contradictory in logs.
- **RLS without a GRANT denies everything.** 0001 enabled RLS and created `anon_read`
  policies but never granted `select`, and the live API returned `42501 permission denied`
  on every database-backed endpoint. A policy restricts which rows a role that *already*
  has the privilege may see; it does not confer access. Supabase's default privileges did
  not cover tables created as `postgres` through the session pooler. Fixed in 0002 and
  asserted by `check_db.py`.
- **PostgREST caps rows at 1,000, whatever `limit` says.** Supabase sets `db-max-rows`,
  and exceeding it is silent. `/v1/health` asked for 5,000, got 1,000, and so reported
  `instruments: 1000` against 1,646 *and* derived per-market freshness from a truncated
  sample — in the one endpoint meant to detect staleness. PostgREST has no GROUP BY, so
  the fix is the `market_freshness` view (0006). `/v1/fx` pages instead.
- **A view has no RLS of its own.** It runs with its *owner's* rights unless
  `security_invoker = true` (PG 15+), so a `postgres`-owned view granted to `anon` reads
  straight past every policy on the tables beneath it. RLS on all 11 tables is worth
  nothing if one view tunnels under it. `check_db.py` now asserts this.
- **PostgREST serialises `numeric` as a JSON number.** Every price went out as a double
  until each column was cast `::text`. The whole reason `API.md` promises decimal strings
  is that clients lose cents otherwise — so the cast is not cosmetic.
- **`/v1/history` returns positional arrays with numeric literals**, not objects with
  string prices like the JSON endpoints. The bytes are streamed from R2 untouched (rule
  10), so the wire format is whatever the backfill wrote. Exact as text; parse as decimal,
  not as a double.
- **Two gzip members are a valid stream and still unusable over HTTP.** RFC 1952 says
  concatenated members form one gzip file, and the whole full/recent split rested on
  that. Measured 20 Dec 2026 on `MSFT.XNAS` (10,272 rows): Node/undici returned all
  10,272, **Chromium returned 10,029 with no error of any kind**, curl returned 10,029
  and exited 23. The 243 missing rows were the current year — the part a chart is mostly
  about — and the truncated series ends 31 December while `x-last-date` still reports
  today. The fix is a **single member**: the parts are now raw deflate fragments flushed
  with `Z_SYNC_FLUSH` (byte-aligned, no final block) and the edge wraps them in gzip
  framing. **A format whose correctness depends on the client's decoder looping over
  members cannot be served by a public API**, however well-specified the format is.
- **Setting `content-encoding: gzip` on a Workers response does not pass bytes through —
  it asks the runtime to compress them.** The default is `encodeBody: "automatic"`, under
  which the runtime treats the body as *un*compressed and re-runs content negotiation:
  with `Accept-Encoding: gzip` it returned gzip(stored gzip), 212,444 bytes with the
  inner member byte-identical to the stored object; with `identity` it served the stored
  gzip and **stripped the header it had just been given**. Either way a client that undid
  transport encoding was left holding gzip bytes. `encodeBody: "manual"` is the documented
  control. It is a `ResponseInit` option and **not** a property of a `Response`, so every
  `new Response(res.body, res)` re-wrap silently drops it — `withCache` re-wraps twice —
  which is why the fact travels as a sidecar header (`api/lib/http.js`, `reseal`).
- **The edge cache is per-colo, and `max-age` is exact.** Measured 19 Dec 2026 on
  `pages.dev`: HIT with a rising `age` header to 55 s, MISS precisely at 60 s, so the
  TTLs in `API.md` are honoured literally. But a request from one country HIT an entry
  that a request from another MISSed seconds later — Cloudflare caches at each edge
  location independently. **Budget accordingly: one TTL window can cost one origin read
  per colo, not one globally.** With `/v1/quotes` at 30 s that is the multiplier on
  Supabase's 5 GB egress, which is the binding limit.
- **Verifying a history change through the API needs a fresh cache key.** `/v1/history`
  holds 6 hours outside market hours, so a re-backfill appears to have done nothing: the
  edge serves the body cached before it. Adding `?currency=native` makes a distinct
  cache key and hits the origin. This cost two confused readings today — once after
  deploying the endpoint, once after truncating the LSE series — both of which first
  looked like the change had failed.
- **A green local suite proved nothing: CI had never once passed.** 34 runs, 0
  successes, from the day `ci.yml` was added. `tests/test_db.py` imports `pglast` and
  `tests/test_housekeeping.py` imports `yaml`, and **neither was in
  `requirements-dev.txt`** — the local venv happened to have both. Collection died on the
  runner while `242 passed` here. The first error *masked the second*: the yaml imports
  sit inside test bodies, not at module scope, so fixing only `pglast` would have left CI
  red with a different message. Found by building a throwaway venv from
  `requirements-dev.txt` alone — the only check that models CI. **Run the suite from the
  declared dependencies, not from the machine that wrote them**, after touching imports.
- **CI lints the whole repo; linting `src/` is not the same check.** `ci.yml` runs
  `ruff check .`, and the two Kibot reference scripts committed on 26 Dec 2026 carried
  **13 errors** that every local run missed, because the local command named
  `src/ tests/ scripts/`. CI had been green for six days and went red on a commit that
  touched neither script. This is the **second** instance of the same mistake — the
  first was running the suite from a venv that happened to have two undeclared test
  dependencies — and the general form is: **run the check CI runs, not a check of the
  same name.** The scripts are now exempt deliberately, and the exemption list is pinned
  by a test, because an exemption list grows until it covers something that matters.
- **A documented parameter that was never implemented is worse than an undocumented
  one.** `/v1/history?adjusted=true` was in `API.md` with a default and a `true` variant;
  no endpoint ever read it, and the app would have been built against it. It also could
  not have been built: dropping a column means decompressing the stream, which rule 10
  forbids. Both closes already ship in every row. **Check that `API.md` and the handlers
  agree whenever either moves** — nothing else does.
- **`update_variant` was reading the whole series every night to count its rows.** The
  normal EOD path rewrites `recent` only, and then fetched `full` and ran `decode_rows`
  over it — twice — purely to report a row count and a first date that the manifest
  already held. Across four variants that is ~39M `json.loads` per run, on the job that
  has spent 119 minutes on a pass and been killed by its own timeout once. The manifest
  now carries `rows`, `bytes`, `crc32` and `isize` for `full`, and the fetch survives
  only as a fallback for schema-1 variants. **A cost invisible at 50 instruments is the
  one to re-measure after scaling** — the same lesson as the per-symbol `period="max"`
  fetch, which this sat beside for two weeks.
- **GitHub cron is best-effort.** 10–30 min delays and outright skipped firings are routine —
  hence `*/30` during market hours, not hourly, for the ≤60 min freshness goal.
- **`exchange_calendars` only ships about a year of future sessions** (4.13 ends
  2027-12-17). Past that, `is_open_on_minute` raises and every venue reads as "undecided",
  which the intraday job treats as *refresh anyway* rather than *closed* — a wrong
  "closed" would freeze an instrument permanently. The job prints how many were undecided;
  all of them means the market-hours filter has stopped working. Upgrade the package.
- **A per-symbol Yahoo fetch used to ignore its own window.** `_frame` asked for
  `period="max"` and `get_daily_history` filtered to `start`/`end` client-side, so the
  EOD "one cheap retry" for a symbol missing from a batch downloaded that symbol's
  whole multi-decade history to keep three bars. At 50 instruments that is invisible;
  at 1,646 it is backfill-grade work and it ran the job past its 90-minute timeout.
  **A cost that is a rounding error at the pilot size is the one to re-measure after
  scaling, not the one already known to be slow.** The request is bounded now; the
  backfill and `get_corporate_actions` still ask for everything, deliberately.
- **A timed-out GitHub job reports `cancelled`, not `failure`** — so `report-failure`
  skips and no issue is opened. Check the step's own duration against `timeout-minutes`
  before reading a `cancelled` run as someone having stopped it.
- **Python block-buffers stdout when it is piped, so a killed job loses its log.** The
  timed-out EOD run had printed its instrument count, fetch tally and retry progress;
  all of it died in the buffer, leaving one *stderr* line from yfinance as the only
  evidence of 90 minutes' work. `PYTHONUNBUFFERED: "1"` on every `pricedb` step, pinned
  by a test — a long job that cannot be watched cannot be diagnosed.
- **yfinance drops symbols on its own sqlite cache lock.** A live intraday run logged
  `['IT']: OperationalError('database is locked')` and returned 49 of 50. Transient and
  self-healing on the next firing, so it is counted as `no_data`, not as a failure.
- **Scheduled workflows auto-disable after 60 days** of repo inactivity on public repos, and
  workflow runs do **not** count as activity. `.github/workflows/keepalive.yml` pushes a weekly
  timestamp to a dedicated `keepalive` branch so `main` stays clean. Verify the EOD schedule is
  still enabled after the first 60 days rather than trusting this.
- **yfinance 429s are mostly fingerprinting, not volume.** Pin yfinance ≥1.8.0 with curl_cffi
  ≥0.17 (Chrome impersonation) rather than over-engineering rate-limit avoidance. Keep jittered
  backoff anyway.
- **Yahoo publishes a Xetra ETF's row before it publishes that row's close.** Measured
  19 Dec 2026 on CEBL.DE and XEON.DE: the 18 Dec row carries `Open` 237.40 and `Volume`
  20,514 with **`Close` and `Adj Close` both NaN**, while the four preceding sessions all
  have closes. Rule 6 drops the row, correctly, and the 5-day window picks it up once the
  close lands. So the "European venues lag a session" symptom is a real publication delay
  with a precise mechanism, and the pipeline was right the whole time — it simply could
  not *report* it. **`max(frame.index).date()` is not evidence that a close exists**: the
  row appears first. Checking the index rather than the value is what produced a bogus
  "the data is there on 8 of 8 calls" reading, the same mistake as trusting
  `yf.download`'s index to prove a symbol was present.
- **A short series is a failure mode; an empty one is the rare case.** `get_daily_window`
  retried only symbols with *zero* bars until 19 Dec 2026, so 251 Xetra ETFs took a stale
  series from a run that reported `fetched 1646/1646` and `ok 1646, failed 0`. The retry
  set now also covers any symbol ending before its venue's last **closed** session, and a
  survivor is logged and counted in `symbols_behind_venue_close` instead of passing as
  success. The reference must be per venue (`eod.last_closed_session`), not the batch
  maximum: on a market holiday the batch maximum makes every symbol on the shut venue
  look stale and retries the lot to recover nothing. It must also mean *closed*, not
  *latest*, or the 12:00 UTC pass expects an in-progress session and retries all of Europe.
- **OpenFIGI's `micCode` does not restrict results to that venue.** Measured 19 Dec
  2026: ticker `EWG` with `micCode: XLON` returns four rows — three iShares MSCI Germany
  ETF lines on exchCodes `EU`/`XL`/`E1` and, **fourth**, Eurowag Group on `LN`. `ULVR`
  returns four Unilever lines across `LN`/`XL`/`E1`/`EU`. So `data[0]` is "first match",
  and the venue's own listing is not reliably first — the generator stored a different
  company's FIGI for 11 XLON rows this way. **"First match wins" is exactly how
  `yfinance.isin` fails**, documented here already and then repeated against a different
  provider; the lesson did not transfer because it was filed under one provider's name
  rather than as a property of search endpoints. Disambiguate with an independent
  signal — `figi.pick` scores the candidate's name against the constituent-list name —
  and resolve to **nothing** rather than to a guess, because `slug` is immutable.
  A single candidate needs no discriminator; a choice always does.
- **A bare ticker can resolve confidently to a foreign company.** `BA` is BAE Systems
  on the LSE, whose real ticker is `BA.` — and Bloomberg writes that trailing dot as a
  **slash**, `BA/`. Queried bare, `BA` returns no London line at all, only Boeing's
  XL/E1/EU rows, so the seed stored **Boeing's FIGI** under a slug claiming BAE Systems
  while Yahoo's `BA.L` served genuine BAE prices in GBp. This is the worst shape the
  problem takes: it does not fail, it succeeds wrongly. `figi.resolve` retries the dotted
  form for any venue whose only exchCode is `LN`. Only one row in this universe was
  affected, but the risk returns with every LSE name added.
- **Name similarity is the wrong discriminator between listings of one company.** A first
  attempt at fixing the above scored candidate names against the constituent-list name:
  it worked on `EWG` and `SHC`, where the rival is a differently-named security, and
  failed everywhere else. `ULVR` returns four rows all named `UNILEVER PLC`, so the name
  separates nothing and the row was *refused*. Worse, it preferred `UNITE GROUP PLC`
  (a multilateral line) over `UNITE GROUP PLC/THE` (the real London listing) on a suffix,
  which **libelled `UTG` as wrong when its stored FIGI was correct** — an audit that
  over-reports. Filter to the venue's exchCode first; let the name break only a tie
  between genuinely distinct listings that remain. A test pins `ULVR` and `UTG`.
- **`instruments` is unique on `(symbol, mic)`, and the constraint ignores `is_active`.**
  So a corrected identity cannot be loaded alongside the row it replaces, and
  *deactivating* the old row — 0005's approach for dead listings — does not clear the
  way either. Correcting an identity means `delete`, which cascades to every dependent
  table and is why the hot slice must be reloaded from R2 afterwards. The load fails with
  `UniqueViolation` if the order is wrong, which is a safe failure but an easy one to
  misread as a bug in the writer.
- **A stale seed `name` is not a dead listing.** Euronext Brussels' `OBEL` read
  "Mobistar", a company renamed in 2016, and `NYR` read "Nyrstar", restructured in 2019 —
  both looked like dead rows worth deactivating. **Both trade daily**: `OBEL` is Orange
  Belgium at EUR 22.40 and `NYR` is a genuine penny shell at EUR 0.040, each with a bar
  on 2026-12-18 and a composite FIGI that OpenFIGI confirms. Deactivating them would have
  removed two live instruments on the strength of an out-of-date label. Check `last_date`
  and the FIGI before believing a name — the same lesson as `AD.BR`, whose seed name
  reads "Delhaize Group" while the FIGI is Ahold Delhaize's and correct.
- **`yfinance.isin` is poison — never use it.** Measured 5 Dec 2026: 27% coverage, and three of
  four non-US "hits" were check-digit-*valid* ISINs for unrelated securities (ASML.AS → an
  Argentine ISIN, LVMH and ING → Canadian ones, ENI.MI → malformed). It is a fuzzy Yahoo symbol
  search returning the first match. US tickers happen to resolve; nothing else can be trusted.
- **No free bulk ISIN source exists for the full universe.** Wikipedia constituent tables carry
  no ISIN at all. Xetra publishes an authoritative file (below). Euronext's instrument endpoint is
  behind antibot protection. LSE and SIX have no free bulk route. US ISIN requires CUSIP, which is
  licensed. Hence the rule 4 amendment.
- **(ISIN, MIC) is not unique even where ISIN is known.** Measured 5 Dec 2026: four Amundi/BNP
  ETFs each run two Xetra lines under one ISIN, differing only in trading currency
  (IE0003XJA0J9 trades as WEBN in EUR and WEBQ in USD, both on XETR), each with its own
  compositeFIGI. The second, independent reason rule 4 keys on FIGI.
- **ISIN reference data is itself licensed** by national numbering agencies. FIGI is an open
  standard, free to redistribute — one less licensing exposure for a public API.
- **OpenFIGI: 10 jobs per request, 25 requests/min, no key needed.** Exceeding 10 returns HTTP 413.
  Whole universe resolves in ~8 min. A free key raises the batch to 100 if that ever matters.
- **OpenFIGI needs *segment* MICs for US names.** The operating MIC `XNAS` returns no match;
  `XNGS` (Nasdaq Global Select) or `exchCode: "US"` works. Store the operating MIC in `mic` and
  keep the segment MIC separately when they differ.
- **`securityType` from OpenFIGI gives the stock/ETF flag authoritatively** (`Common Stock` vs
  `ETP`) — don't infer type from the ticker or the index list it came from.
- **The Xetra reference CSV URL is a rotating blob path** on cashmarket.deutsche-boerse.com and the
  instruments page intermittently renders without the link. Resolve it by scraping every `.csv`
  href, retry on miss, and treat a stale cached copy as acceptable.
- **Supabase exposes `public` tables to the `anon` key by default.** RLS must be enabled on every
  table with read-only policies; all writes go through `service_role` from GitHub Actions only.
- **A row count taken from the manifest decayed to one year, silently.** `update_variant`
  built its summary without `full_rows`, so the field took its default of **0** and the
  manifest recorded zero rows in `full`. Because the next run reads that count from the
  manifest rather than the fragment — the optimisation that made EOD cheap — the zero
  became the new truth. Measured 24 Dec 2026: **every instrument** reported 246–251 rows;
  AAPL claimed 246 and delivered 11,601, ULVR claimed 249 and delivered 7,040. The series
  were never touched, but `x-rows` exists *so that a short read is detectable* and the app
  was told to check against it. **A number whose only job is to be verified must not be
  quietly wrong.** Fixed, with `rows: 0` on a non-empty fragment now distrusted so the
  written manifests repair themselves. Two lessons: a cached derived value needs the
  write path tested as well as the read path, and **the regression takes two consecutive
  runs to appear** — one run reads the backfill's correct manifest, and every existing
  test passed `stored=None`, taking a fallback that could not reproduce it.
- **The API is split-brained on an ambiguous bare ticker.** `/v1/history/COST` returns
  **409 `ambiguous_symbol`**, correctly naming `COST.XLON, COST.XNAS`. `/v1/quotes?symbols=COST`
  returns **Costain Group** at £2.67 — `rows.find(...)`, first match wins, no error, no
  indication it is not Costco. 36 symbols are ambiguous, `BA` (Boeing / BAE Systems) and
  `MRK` (Merck US / Merck KGaA) among them, and the 24 London additions created three
  more: `VUSA`, `VNRT` and **`SPXS`, where ARCX is Direxion's Bear 3X and XLON is Invesco
  S&P 500 — opposite exposures under one ticker.** This is the **third** appearance of
  "first match wins" after `yfinance.isin` and OpenFIGI `micCode`, and the first inside
  our own code. An app can render a quote list and then fail to chart what it rendered.
- **A dotted ticker never once reached the seed, and nothing noticed for three weeks.**
  Bloomberg writes a dot in a ticker as a slash and OpenFIGI follows it, so `BRK.B` is
  `BRK/B` and the bare query returns **nothing at all**. The LSE form of this is already
  recorded above (`BA.` → `BA/`), but that case resolves *wrongly* — to Boeing — which is
  loud. The US form resolves to nothing, which is silent, so the retry was written for
  LSE only and **Berkshire Hathaway, a top-five S&P 500 constituent, was simply absent**,
  as was Brown-Forman. `sp500+ndx100` yielded 504 rows and no check compared that against
  the index it claims to cover. Found 26 Dec 2026 by matching a user's holdings export,
  not by anything in the pipeline. The retry now substitutes an infix dot on any venue and
  appends a trailing slash only for LSE, and routes through `_job` so a US pair queries by
  `exchCode`. **A gap that fails loudly on one venue and silently on another is one bug,
  not two** — fixing only the loud one is what happened here.
- **Refusing `securityType: "ADR"` was discarding index constituents, not exotica.** A
  depositary receipt is how a foreign company's equity actually trades on a US venue — in
  USD, under its own composite FIGI — and to a holder it *is* the position. The exclusion
  had quietly put **seven S&P 500 / Nasdaq-100 members** (ARM, SNY, PDD, ARGX, NTES, SKHY,
  ONC) into `unresolved.csv`. Admitted to `STOCK_TYPES` on 26 Dec 2026. `Closed-End Fund`
  and `Preference` stay excluded, deliberately. Note a rebuild will now also pick up those
  seven, which is a widening of the universe, not a correction to an existing key.
- **A delisted instrument loses its identity *and* its prices, and Yahoo hides the loss
  behind a series that still looks whole.** Asked on 26 Dec 2026 for three delisted
  holdings (`ASTR`, `IRDM`, `CBSX`), every route failed, and each failed differently:
  OpenFIGI returns *no identifier* for all three — by ticker **and** by ISIN — so there is
  no `(compositeFIGI, MIC)` to key on at all (rule 4), which is the `DL.BR` test again.
  Yahoo 404s `ASTR` and `CBDX.L`. The trap is `IRDM`: `range=max` returns **226 bars from
  2008 to 2026 that read exactly like a price series**, and only `dataGranularity: "1mo"`
  says they are *monthly* — `interval=1d` over the same span returns one bar. Writing
  those into a daily series would have produced a chart with 18 years of plausible,
  silently wrong daily closes. **`chart` returning bars is not evidence of daily bars**;
  check `dataGranularity`, the same lesson as `max(frame.index)` not being evidence of a
  close. So a delisted holding is not a backlog item — it needs a provider that keeps
  delisted series, and none of ours does.
  **Resolved for `IRDM` on 26 Dec 2026 by importing a Google Sheets export**
  (`GOOGLEFINANCE("NASDAQ:IRDM","all",…)`, 4,331 daily rows, 2009-09-29 → 2026-12-16).
  Two things made that safe rather than hopeful: Iridium **never split**, so
  split-adjusted and unadjusted closes are the same number and the adjustment basis
  cannot be wrong; and the export matched Yahoo's surviving monthly series on **85
  month-end closes, exactly to the cent**, which is an independent check on both the
  values and the scale. `ASTR` and `CBSX` stay unaddable — Google has neither.
- **Yahoo's `firstTradeDate` is the *listing's* first trade, not the company's.** The
  IRDM export reaches 2008-03-20, which Yahoo reports as the first trade — but that is
  **GHL Acquisition Corp**, a SPAC, which only became Iridium on **2009-09-29**. Before
  the merger the "price" is a cash trust, pinned between $8.80 and $9.92 for seventeen
  months, then gapping from a $10.70 close to open at $12. Storing it under Iridium's
  identity is the venue mistake in another dress. **The data agrees independently, and
  that is what settles it rather than the narrative:** of 4,718 exported rows, *all* 67
  zero-volume rows, *all* 9 rows dated on days the XNAS calendar says the market was
  shut (Good Friday, 4 July, Thanksgiving, Christmas) and *all* 116 flat-OHLC filler
  rows are pre-merger; the 4,331 after it have none. `HISTORY_FLOOR` cuts there — the
  **first entry in that table whose reason is a predecessor entity rather than a scale
  error**, which is noted beside it, because the table's framing is otherwise entirely
  about corrupted LSE history. A reverse-merger or SPAC listing is worth this check
  before trusting a deep series; `exchange_calendars` makes it cheap.
- **A withdrawn composite FIGI is the one case rule 4 cannot key (26 Dec 2026).** When a
  security delists, OpenFIGI stops returning its composite altogether — not a stale row,
  an absence. For Iridium's Nasdaq line, `(IRDM, US)` and the bare ticker both answer *No
  identifier found*, and an exhaustive `/v3/search` returns only two **Milan** lines
  (composite `BBG01TNY4GR6`) plus Iridium debt. Keying on the Milan composite would have
  stored Nasdaq USD prices under a Milan identity — the `IHG.L` mistake made on purpose.
  The **share class** survives a delisting, so the slug keys on that instead:
  `bbg001t21jt7-xnas` from `BBG001T21JT7`. `0009` makes `composite_figi` nullable, adds a
  check that one FIGI or the other sits behind every immutable slug, and a generated
  `identity_kind` so the exception is queryable rather than inferred at each call site.
  **The instruments upsert had to move from `on conflict (composite_figi, mic)` to
  `on conflict (slug)`** — a null can never match that target, so the load would have
  inserted and then failed on the unique slug. Use this only for a withdrawn composite:
  `key_figi` in `EXTRA_LISTINGS` must be stated, never inferred, because `slug` is an R2
  object path.
- **A delisting can withdraw the share class too, and then rule 4 has nothing left.**
  0009 was written as though the share class always survives — *"The **share class**
  survives a delisting"* — which is what rescued Iridium. Measured 26 Dec 2026 on ASTR
  (Astra Space): it does not always survive. `TICKER ASTR` with `exchCode US`, `micCode
  XNAS` and `micCode XNGS` all answer *No identifier found*; an exhaustive `/v3/search`
  returns **100 rows for "Astra Space", every one an Equity Option**, plus two EURO MTN
  debt lines, and **not one of them carries a `shareClassFIGI`**. `"Holicity"`, the SPAC
  predecessor, returns **0 rows**. `CBSX` is the same. So 0009's check — one FIGI or the
  other behind every immutable slug — cannot be satisfied, and these two are unstorable
  under the current schema **however good the price data is**. Kibot has the prices; it
  does not have identities. Widening rule 4 a second time, to key on `(ticker, MIC)` with
  no FIGI at all, is the only route that stores them, and it is a product decision rather
  than a fix — see the next gotcha for what a bare ticker is actually worth.
- **"First match wins", fourth sighting: `ASTR` resolves to five companies on five
  continents.** After `yfinance.isin`, OpenFIGI's `micCode`, and our own `/v1/quotes`,
  the same pattern again. Bare `TICKER ASTR` and `BASE_TICKER ASTR` + `Common Stock`
  both return confident, well-formed rows for **ASTRA ENTERPRISE PCL** (Thailand, and it
  is `data[0]`), **ASTRAZENECA PHARMA INDIA**, **ASTRAEA SA** (Malta), **ASTRA
  EXPLORATION** (Canada) and **ASTRA GROUP PJSC** (Russia) — and *no* Astra Space.
  Resolving without a MIC would have stored Bangkok prices under an Astra Space slug.
  **The guardrail held**: `figi.resolve` requires a MIC and refuses rather than guessing,
  which is direct evidence that "always require a MIC; never infer one" is load-bearing.
  Note too that **mapping and search disagree about scope** — `exchCode: US` returns
  nothing from `/v3/mapping` and 100 option rows from `/v3/search`, so an absence from
  one endpoint is not an absence.
- **Kibot's short variant is the *fully adjusted* one, not the split-adjusted one.**
  `KIBOT_HANDOVER.md` reports 934 unadjusted rows against 765 adjusted for ASTR
  *"because the unadjusted series includes the pre-merger SPAC shell while the adjusted
  series starts at the merger"*, which reads as though only `unadjusted` carries the
  shell. Measured 26 Dec 2026: `unadjusted` **and** `splitadjusted=1` both return **934
  rows from 2020-10-06**, and it is the default fully-adjusted variant that starts
  2021-07-01. The shell is therefore present in the variant that supplies `close`, at
  **15× the pre-split price**, with only `adj_close` missing across those 169 rows.
  **Corrected 26 Dec 2026: it is not "a flat $150.00".** Measured on the archive, only 6
  of the 169 closes are 150 and the range is **146.25 to 318.75** — a SPAC trading up
  into its merger, which reads exactly like a share price and is therefore worse than a
  flat trust would have been. A first version of the adapter drove its join off `split` and claimed
  in its docstring that this excluded the shell for free; it would have stored 169 flat
  rows of a SPAC trust as Astra Space prices, the `IRDM`/GHL mistake made again one week
  later. A served Kibot instrument needs a `HISTORY_FLOOR` entry like any other.
  **The general form, now its third sighting:** a row count, a first date or an index is
  evidence about a series' *shape*, never about its *content*. "`max(frame.index)` is not
  evidence that a close exists" and "`chart` returning bars is not evidence of daily
  bars" are the same sentence about different fields; this one was believed from prose
  rather than checked at all. `pricedb.archive` now compares every variant against the
  longest instead of assuming which is short.
- **Deriving splits from the adjustment ratio invents them unless the ratio's *level* is
  compared.** `action=adjustments` is blocked on guest, so splits come from
  `splitadjusted / unadjusted` — which is exact, and the handover's own snippet is not,
  twice over: it pairs the *fully* adjusted variant (folding dividends into the ratio,
  invisible on ASTR only because Astra never paid one) and it tests `prev > 1.05 and now
  < 1.05`, which detects reverse splits only — a forward split makes the ratio *rise*
  (AAPL 4-for-1: 0.25 → 1.0). Fixing both and comparing point to point still reported
  **five splits for ASTR, of which one is real.** The ratio is exactly `15.00000` on
  every session but two a year, where it reads `14.46714` — 2021-11-26 and 2022-11-25,
  both the half session after US Thanksgiving — and returns to 15.0 the next session.
  That is the documented close-definition difference between variants (handover trap 4)
  **surfacing as fake corporate actions**. Detection needs both halves: the
  point-to-point change to locate the boundary (a median window alone dated two 2-for-1s
  four sessions early, because four sessions out it already sees a post-split majority)
  and medians either side to confirm a change of *level*. Disagreeing sessions are
  counted and reported, never corrected.
- **An imported instrument must be held back from EOD and intraday.** Both jobs take
  their instrument list from the seed intersected with what exists in R2, so the moment
  `IRDM` had history it was in scope — and the provider they would ask is the one already
  known to serve it as monthly bars. A blank `yahoo_symbol` is the signal ("Yahoo has no
  usable series"), `backfill.live_rows` applies it, and the backfill is unaffected because
  a CSV import is keyed on `symbol`. `actions.py` already filtered on
  `is_active and yahoo_symbol is not null`, which is why it needed no change.
  Separately, **a delisted instrument left `is_active` makes `/v1/health` read `degraded`
  for ever**: `market_freshness` compares each active instrument against its venue's
  newest date, and a dead series can never catch up.
- **`is_active` is not a label — it is the anon RLS policy.** `create policy anon_read on
  instruments for select to anon using (is_active)`, so clearing it removes the row from
  the **public API**, not just from a report. `0010` cleared it to stop the `degraded`
  reading above and within minutes `/v1/instruments?search=Iridium` returned nothing and
  `/v1/history/IRDM` **404'd** — having just imported seven years of prices specifically
  so that it would not. A `grep` for `is_active` across `api/` finds nothing, because the
  filter is in the database, not the handler; that is exactly why it was missed. `0011`
  reverts it and adds **`is_delisted`**, which `market_freshness` excludes and RLS
  ignores. The distinction is real and worth keeping: `is_active = false` means *not
  served* (the 0005 rows, dead listings with no history), `is_delisted = true` means
  *series complete, still served*. It is also the flag the app needs — `last_date` alone
  cannot say whether a series has ended or is merely a session behind, so without it a
  tracker renders a final close as a current price.
- **Paying a data provider does not buy redistribution, and cancelling is worse**
  (researched 26 Dec 2026, so it is not re-derived). Every provider checked separates
  *use* from *redistribution*, and a public unauthenticated API is the latter.
  **Massive (ex-Polygon)** is the best technical fit — *"They stay. Delisted companies
  keep their history exactly as it was published"*, and an `adjusted` parameter whose
  default is split-adjusted, matching our element 4 exactly — but Business Terms §6.1(e)
  forbid using it to build *"any data feed, API, or other product or service that
  delivers Information as a substitute for obtaining it from Massive"*, which is a
  description of `/v1/history`, at **$2,499/mo**. Free Basic is 2 years and personal-use
  only. **Tiingo** Power is $30/mo for 30+ years but "Internal Use Only", and on
  cancellation you *"must promptly and permanently delete all Tiingo Data"*.
  **Intrinio** needs $1,099/mo for 50+ years and requires deletion within 30 days, with
  certification. **Sharadar** has exactly the keep-what-you-downloaded right, but only
  after **twelve paid months** — priced precisely to stop a two-month raid. **EODHD** is
  €2,499/mo for bulk and silent on retention (silence is not permission).
  **stockanalysis.com**'s terms page 404s and Pro is 1 download/day, not bulk.
  So the subscribe-download-cancel plan fails on the licence, not the price.
  **Kibot, added 26 Dec 2026, is the best *retention* terms found and fails the same
  redistribution test.** Data already downloaded is *"yours to keep permanently,
  including after a subscription lapses"* with **no delete-on-termination clause** — the
  clause that killed Tiingo, Intrinio and Sharadar. But *"the price data itself may not
  be sent to visitors or app users"*, with tables, series and downloadable price lists
  excluded and charts-as-pictures allowed, which is a precise description of
  `/v1/history`. **Paying does not lift it**: the subscription clause (bulk pulls) and
  the redistribution clause are separate, and only the first is about volume. Two further
  consequences worth keeping: a paid account is a **named, contractual** relationship, so
  a breach is a different category from anonymous Yahoo scraping accepted in `BRIEF.md`
  §2; and the licence **scope is two computers**, which ephemeral GitHub Actions runners
  blow through, so **Kibot pulls must run locally, never in CI** — which also means they
  cannot be scheduled the way `eod.yml` is. Full analysis in `docs/KIBOT_DESIGN.md`.
- **An exchange code that looks 1:1 to a US venue is thin holdings, not a fact.** The
  alias generator learns `exchCode -> MIC` from our own listings and keeps only codes
  claimed by exactly one MIC, which was meant to drop every US code — ARCX, XNAS and
  XNYS share all 20 of theirs. Measured 26 Dec 2026: `UW` and `UR` came out as XNAS and
  `UQ` as ARCX, because the universe happened to hold nothing else on those three codes.
  The two aliases that produced were **`FER.XNAS` → a Madrid slug** and **`LOGI.XNAS` →
  a SIX slug**: liquid USD listings pointed at EUR and CHF ones, under tickers a US
  holder types. `IHG.L` again, reached from the opposite direction. The fix excludes any
  code *any* US venue claims, not just contested ones. **A rule that drops a hazard only
  when the data happens to be dense is not a guardrail**, and the thin case is the one
  that ships. Note the exclusion is on the **alias's** venue only: a US *target* is read
  from our own seed, so `0A1U.XLON → UBER.XNYS` is sound.
- **The alias layer is mostly Bloomberg local-board tickers, and that is fine.** Of 4,411
  aliases, 3,267 target a stock and the typical row is `0A1U.XLON → UBER.XNYS` or
  `02M.XETR → MOS.XNYS` — tickers no holder has ever typed. The useful ones are a thin
  seam: `CSPX`, `EMIM`, `VWCE`, the fund cross-listings a holdings export actually names.
  They were kept rather than filtered because **a holdings export is exactly where the
  obscure ones surface** — that is how the last two gaps were found — and because every
  row is identity-correct by share class. Two things follow. The measured 0.07–0.20%
  price agreement was taken on **fund** cross-listings, so it does not cover the 3,267
  equity rows; and a count of aliases says nothing about how many are reachable in
  practice, so do not read 4,411 as coverage.
- **`instruments` holds rows the seed does not, and `unresolved.csv` is where they
  hide.** 0005 *deactivated* two listings rather than deleting them — `AD.XBRU` (Ahold
  Delhaize's real Brussels line, which Yahoo does not carry) and `bbg00424ssq0-xbru` — so
  Postgres has a row that `seed/universe.csv` lacks. The alias generator built its
  shadow-check from the seed alone and therefore could not see it, and emitted
  `AD.XBRU → bbg000bbbbr6-xams`: **Amsterdam prices under a Brussels ticker**, which this
  file already names, about this exact instrument, as "the IHG.L mistake made on
  purpose". Worse than a shadow, it routes around a deliberate decision not to serve a
  listing. `check_db.py` caught it on the first live run, which is the whole argument for
  having a third guard that reads the database rather than the files. **The seed is not
  the catalogue**: anything asserting about what is served has to read Postgres, or at
  minimum `unresolved.csv` as well.
- **A write to R2 does not need the R2 API keys.** The ASTR import looked blocked: the
  archive bytes are local (committing them to a public repo would be redistribution), so
  it could not run in CI, and `R2_ACCESS_KEY_ID` and friends live only as GitHub secrets,
  which GitHub will not reveal to anyone. But `wrangler` was already authenticated on the
  machine from deploying Pages, and `wrangler r2 object put` writes the bucket over that
  session. Seven objects, no credentials requested. **Before asking for a secret, check
  what the tools already on the machine are authorised to do.**
- **An enhancement's absence must not break the path it enhances.** The alias lookups
  and migration `0013` ship separately — a Pages deploy and a workflow run — and an edge
  deployed first would query a table that does not exist, turning every unknown symbol
  from a clean **404 into a 503 `upstream_unavailable`**. A feature that is merely not
  installed yet would have broken the common path. The alias reads therefore swallow
  their error and return nothing, which is safe only because the loud check lives
  elsewhere: `check_db.py` asserts the table, its grant and the view's `security_invoker`.
  **Swallowing is acceptable when another check still fails loudly, and not otherwise.**
- **An alias must be consulted after every real lookup, not merged into them.** A real
  listing has prices of its own; an alias is a pointer. Resolve checks `(symbol, mic)`,
  then the provider symbol, and only then `alias_targets`, so a shadowing row is inert
  even if one reaches the table. That ordering is the **third** of three independent
  guards — the generator refuses to emit a shadow, the loader refuses to load a file
  containing one, and `check_db.py` asserts the table holds none — which is the right
  number for something that would otherwise hide a real series behind a different fund
  and never fail.
- **A flag set by a migration is set before the row exists.** `is_delisted` for `IRDM`
  was an `update ... where slug = ...` in 0011, which worked only because that row had
  already been loaded. Written the same way for `ASTR` it would have matched **nothing**
  and reported it as a `0` in migration output nobody reads — the row does not exist
  until `loaddb` creates it. It is declared in `backfill.DELISTED_SLUGS` and applied on
  every load instead: idempotent, order-independent, and it cannot silently miss. The
  general form: **a migration can only change data that is already there**, so anything
  about a row the pipeline creates belongs in the pipeline.
- **An empty override is a statement, and `if override:` discards it.** A blank
  `yahoo_symbol` is how an imported instrument is held back from EOD and intraday
  (`live_rows`), and `YAHOO_OVERRIDES` is how a symbol is set — but `yahoo_symbol()`
  tested the override for truthiness, so `("ASTR", "XNAS"): ""` fell straight through to
  the default and produced `ASTR`. EOD would then have asked Yahoo about a delisted
  ticker nightly, forever, risking a bogus bar in a series that is finished. `is not
  None` is the test. Anywhere empty-means-something, truthiness means it never can.
- **Alpha Vantage keeps delisted series, and that is the only interesting thing about
  the free tier.** Measured on a live key, 1 Jan 2027. `outputsize=full` is premium on
  `TIME_SERIES_DAILY` — returned as an `Information` key on **HTTP 200**, the same
  parse-the-body-not-the-status shape as Kibot — so 100 bars is the ceiling and it can
  never backfill. What it *can* do is answer for a name Yahoo 404s: `ASTR` returns 100
  bars from **2024-02-28 to 2024-08-16**, which is about a month *past* where the Kibot
  archive ends (2024-07-17, close 0.5379 against 0.5390 on the later date). So it is a
  **tail-completion and spot-check source for dead listings**, not a history source.
  Its licence has **not** been checked and must be before anything is served from it.
  Two things it is not: `CBSX` is absent here too (`CBSX.LON` is an `Error Message`, and
  `SYMBOL_SEARCH` finds nothing), making it the third independent provider with no trace
  of that fund; and `SYMBOL_SEARCH ASTR` returns **five unrelated companies across five
  continents** with no Astra Space among them — the **fifth** sighting of "first match
  wins" after `yfinance.isin`, OpenFIGI's `micCode`, our own `/v1/quotes`, and OpenFIGI's
  bare `ASTR`. Resolve by exact symbol here; never by search.
- **Licensing:** Yahoo's and Stooq's terms forbid redistribution; serving their data through a
  public API is accepted risk per `BRIEF.md` §2. Rules 3–5 exist so a licensed provider can
  replace them without a schema or API change.

## Phases

| Phase | Scope |
|---|---|
| P0 | Verify free-tier limits and source status; settle architecture, universe, sizes |
| P1 | Repo, schema, instrument universe seed (~1,900 listings) |
| P2 | Source adapters + backfill to R2/Postgres (start ~50 tickers, then scale) |
| P3 | Daily EOD job + FX |
| P4 | Intraday job (`*/30` during market hours) |
| P5 | Pages Function read API + caching + OpenAPI + `API.md` |
| P6 | Monitoring, housekeeping, README for a non-expert |

Each phase must end with a working, testable result.

## Progress

**Update this section at the end of every phase, before reporting the phase complete.**

| Phase | Status | Date | Notes |
|---|---|---|---|
| P0 research & architecture | ✅ done | 2026-12-04 | Limits verified. 3 structural fixes vs brief: Pages Function over `workers.dev` (Cache API no-op), R2 never public (`r2.dev` uncached/dev-only), NDJSON over Parquet (10 ms CPU). Universe recomputed to ~1,900 (brief said 2,000–2,500); history ~8M rows (brief said 10M+). |
| P1 repo, schema, seed | ✅ done | 2026-12-05 | Schema: 10 tables, RLS on all, rule 6 enforced by CHECKs. Seed: **1,648 listings** (1,086 stock / 562 ETF) from S&P 500 + Nasdaq-100 proxy + 14 European indices + 300 US ETFs + 262 UCITS ETFs. 34 tests pass. Rule 4 amended to FIGI — see below. Shortfall vs the ~1,900 target is documented in `seed/README.md`. |
| P2 adapters + backfill | ✅ done | 2026-12-10 | `PriceSource` protocol + Yahoo and Frankfurter adapters; unit normalisation, rule-6 validation, FX conversion, R2 layout (gzip-member concatenation verified), resumable backfill. **50/50 instruments backfilled**, 449,056 rows, 28.6 MB via the local store. 104 tests. Postgres writer built but never executed — no database exists. |
| P3 daily EOD + FX | ✅ done | 2026-12-18 | EOD R2 side (incremental `recent` rewrite + year rollover; 96.5% write saving measured). Postgres write layer completed and **executed against the live Supabase project**: instruments upsert, `latest_quote`, `fx_daily`/`fx_latest`, `data_flags` reload, `job_runs`. `loaddb.py` fills the hot slice from R2 rather than from any provider. 158 tests. |
| P4 intraday | ✅ done | 2026-12-18 | `get_intraday_bars`/`get_quotes` on the Yahoo adapter; `intraday.py` writes `intraday_bars` (5d, Postgres only) and refreshes `latest_quote`. Market-hours gating via `exchange_calendars`, GBp normalised before storage, 5-day prune in the job. `intraday.yml` on `*/30 8-21 * * 1-5`. **Live run: 49/50 instruments, 692 bars, 49 quotes.** 172 tests. |
| P5 read API | ✅ done | 2026-12-19 | Cache smoke test **passed** on `pages.dev`. Six endpoints live at `bumpy-price-api.pages.dev`: history (gzip passthrough), quotes, instruments, intraday, fx, health. `docs/API.md` + CI on both suites. Verified live: cache MISS→HIT, 304 on ETag, 400/404 error paths, 11,598-row history stream decoding across the full/recent boundary. 172 Python + 11 edge tests. |
| P6 monitoring & docs | ✅ done | 2026-12-19 | `housekeeping.py` (nightly metadata backup to `backups/{date}/` + prune of `job_runs`/`intraday_bars`/old run summaries) and `monitor.yml` (polls `/v1/health` twice daily, opens one deduplicated issue). Failure reporting is a step **inside** each scheduled job, not a `workflow_run` listener (rule 2). README rewritten for a non-expert. **Live run: backed up 4 tables, 4.9 KB.** 184 tests. |
| P7 correctness pass | ✅ done | 2026-12-19 | Six open items closed. EOD retries *short* series, not only empty ones, and reports `symbols_behind_venue_close`. `market_freshness` reports the stalest instrument + `instruments_behind` (0007). `/v1/history` accepts provider symbols and serves native for a native-currency request. Unchanged R2 PUTs skipped (deterministic gzip), `limit` reaches the load step. **15 wrong-security FIGIs found and remediated** (0008) — see below. 237 Python + 21 edge tests. |
| P8 hardening | ✅ done | 2026-12-20 | **CI green for the first time** — it had failed all 34 runs since it was added, on two test dependencies never declared in `requirements-dev.txt`; the local venv had both. Unknown query parameters now return 400 rather than being ignored, closing `offset` and the undocumented-but-promised `adjusted` as a class. LSE truncation applied to stored data (14,304 rows). Three wrong catalogue names fixed. 242 Python + 28 edge tests. |
| P9 app integration | ✅ done | 2026-12-20 | `slug` accepted as a path identifier (it was 404ing, though it is the one immutable id). Corporate actions ingested — **2,235 splits + 92,562 dividends** across 1,646 instruments — and served at `/v1/actions/{symbol}`. **Adjustment basis corrected: `close` is split-adjusted, not raw**, and `eod.restated` now catches the provider rewriting stored history. 256 Python + 35 edge tests. |
| P10 history encoding | ✅ done | 2026-12-20 | **`/v1/history` was unreadable by any HTTP client.** `content-encoding: gzip` made the runtime compress the stored gzip a *second* time (`encodeBody: "manual"` is the control). Fixing that exposed the worse bug underneath: two concatenated gzip members, of which **Chromium silently decodes only the first** — dropping the current year. History is now one member built from raw deflate fragments; `x-rows` makes a short read detectable. **All 1,646 instruments re-backfilled into the new format and verified one by one** — rows delivered to a real HTTP client equal `x-rows` for every slug. 263 Python + 44 edge tests. |
| P11 LSE coverage | ✅ partial | 2026-12-24 | **24 London ETF lines promoted** — funds already held on Xetra whose London line carries 1.3–15.1 years more history. Identity verified two independent ways (ID_ISIN enumeration and `(ticker, XLON)`) agreeing on all 25 candidates. `currency`/`price_unit` measured per row: 14 GBP, 8 GBp, 2 USD — **no venue rule and no type rule exists**. `x-rows` decay found and fixed. 305 Python tests. **Alias layer still to build.** |
| P12 holdings gap-fill | ✅ done | 2026-12-26 | **18 listings added from a holdings export**, and two silent resolver gaps closed in the process: `securityType: "ADR"` was refused outright (losing 7 S&P 500 / Nasdaq-100 members), and a dotted ticker resolved to nothing at OpenFIGI, so **Berkshire Hathaway was absent from an S&P 500 universe**. Identity verified two independent ways, 18/18. 61,331 rows; `x-rows` matches delivered rows on every spot-check. 325 Python tests. |
| P14 kibot fallback | ✅ done | 2026-12-26 | **Kibot added as a fallback source, archived privately and never served.** Its licence forbids redistribution at every tier, paid included, so a `KibotSource` feeding `/v1/history` is not available at any price — `pricedb.archive` writes to a **separate bucket with no Pages binding**, keyed by **symbol** because `ASTR` has no FIGI of either kind to key on. `ASTR` archived: 934/934/765 rows, 2020-10-06 → 2024-07-17, one real 1-for-15 split. **`CBSX` 404s at Kibot too**, so it has neither identity nor prices. Three handover claims corrected by measurement — see the gotchas. 402 Python + 44 edge tests. |
| P13 delisted import | ✅ partial | 2026-12-26 | **`IRDM` imported from a Google Sheets export** — 1,749 daily rows, verified against Yahoo's monthly series on 85 month-ends **exactly to the cent**. `CsvSource` puts a hand-exported file behind the `PriceSource` boundary and **infers the date ordering rather than assuming it**, because a spreadsheet carries its exporting machine's locale. **Rule 4 gains its first exception** (0009): a withdrawn composite keys on the share class instead. `ASTR` and `CBSX` remain unaddable. **`is_active` turned out to be the anon RLS policy**, so deactivating the row 404'd the history it was imported for; `is_delisted` (0011) is the right flag. Extended to **4,331 rows from 2009-09-29** on a re-export, floored at the merger: the listing was a SPAC until then, and **every defect in the file is pre-merger**. 344 Python + 44 edge tests. |
| P15 alias layer | ✅ done | 2026-12-26 | **A cross-listing we do not hold now resolves to the one we do.** `0013` adds `instrument_aliases` + `alias_targets` (RLS, explicit grant, `security_invoker`); `universe/aliases.py` derives **4,411 aliases across 12 venues** from `share_class_figi` at zero storage and zero EOD cost. Disclosure on all five symbol endpoints — `x-aliased-from` on `/v1/history` (gzip passthrough leaves no other channel) and `aliased_from` on the JSON ones — and aliases surface in `/v1/instruments?search=`. **An alias is consulted last and can never shadow a real listing**, guarded three ways. Two wrong US rows caught by measurement before they shipped — see the gotchas. 427 Python + 69 edge tests. |
| P16 ASTR served | ✅ done | 2026-12-26 | **Rule 4 widened a second time so a FIGI-less delisted listing can be served** (0014): `astr-xnas` keys on `(ticker, MIC)`, stated as `slug_key` and never inferred, with `identity_kind` gaining a third value. **765 rows, 2021-07-01 → 2024-07-17**, imported from the private Kibot archive by `KibotArchiveSource`, which cannot make a request — so the two-computer licence scope is untouched. Floored at the **merger**: the 169 rows before it are Holicity, the SPAC, and CLAUDE.md's claim that they are a flat $150 was wrong (146.25–318.75). Held back from EOD and intraday by a blank `yahoo_symbol`, which needed `is not None` to work at all. `is_delisted` moved out of migrations into `DELISTED_SLUGS`, since a migration runs before the row exists. **Redistribution is still forbidden and the risk was accepted, not waived.** 447 Python + 69 edge tests. |
| P17 alias + ASTR live | ✅ done | 2027-01-01 | **Everything built in P15/P16 is now live.** 0012–0014 applied, **4,410 aliases** loaded, API redeployed: `CSPX` and `EMIM` serve the Xetra lines with `x-aliased-from`, and `ASTR` serves **765 rows** with delivered rows matching `x-rows`. Three bugs found only by deploying: `loadaliases` used an invalid `job_runs.status` and so rolled back its own success; `check_db.py` caught `AD.XBRU` shadowing a row that is in `instruments` but not the seed; and search returned `CSPX` twice, once per alias venue. **R2 credentials were never needed** — `wrangler` is authenticated locally and can write the bucket, so the seven ASTR objects went up without the GitHub secrets. `daily_prices` is empty for ASTR and that is correct: the hot slice is 2y and the series ended 2024-07-17. **ASTR's 1-for-15 split is served too**, declared in
`actions.EXTRA_ACTIONS` because the actions job runs in CI and the derivation needs the
private archive — which made `action_rows` stamping a single source on everything a rule-5
problem worth fixing. 458 Python + 71 edge tests. |

### Full universe loaded (19 Dec 2026)

Backfill complete: **1,646 of 1,646 instruments, 9.77M rows, 610 MB in R2** (6% of the
10 GB allowance). **1,647 since 21 Dec 2026**, when `VWRL` (Vanguard FTSE All-World UCITS
ETF on London, `bbg0032423s3-xlon`) was added on request — 3,683 rows from 2012-05-22,
52 dividends, GBP major units. It is the first instrument added by
`pricedb.universe.add` rather than by a rebuild, and the first genuine LSE-listed ETF.
**1,671 since 24 Dec 2026**, when 24 more London ETF lines were promoted (below), and
**1,690 since 26 Dec 2026**, when `IRDM` was imported from a manual CSV (4,331 rows,
2009-09-29 → 2026-12-16, delisted), and
**1,689** before that, when 18 listings from a user's holdings export were added
(61,331 rows; `EUNL` on Frankfurt and `VFEM` on London by choice of venue, the rest US). Postgres hot slice **122 MB of 500 MB**, 817k `daily_prices` rows.
`/v1/health` reports `ok` across **15 venues**. Three instruments were removed or fixed
along the way — see the `YFTzMissingError` gotcha.

Two universe rows left deliberately unpriced, both recorded in `seed/unresolved.csv` and
deactivated in Postgres by `0005`: `bbg00424ssq0-xbru` (Delta Lloyd, FIGI dead) and
`bbg00dghm1g2-xbru` (Ahold Delhaize's Brussels line — real, but Yahoo carries only the
Amsterdam line, already seeded as `bbg000bbbbr6-xams`).

Flags raised across the run: `no_adj_close` 11,196 rows / 12 instruments,
`jump_gt_50pct` 492 / 143, dropped-as-invalid 430 / 39, `currency_mismatch` 4.

A full backfill is ~100 min; a full `loaddb` ~41 min. Both now take `--slug`, so fixing
one instrument no longer costs a whole pass.

### Live infrastructure (18 Dec 2026)

Repo `Amaral1994/bumpy-price-db` (public). Supabase project `ftpzntctmmjicpqegeri`,
region `eu-central-1`, reached through the **session pooler** on 5432. R2 bucket
`bumpy-prices`, private. All eight secrets verified from a runner by
`.github/workflows/verify.yml` — run it after any credential change.

Measured with 50 of 1,648 instruments loaded:

| | Measured | Implies at full universe | Free limit |
|---|---|---|---|
| R2 history | 28.6 MB (449,355 rows) | ~0.94 GB | 10 GB |
| Postgres | **15 MB** — 25,181 `daily_prices`, 692 `intraday_bars`, 1,022 `fx_daily`, 50 quotes, 21 flags | ~200 MB (catalog baseline included) | 500 MB |

The Postgres figure is consistent with P0's ~200 MB estimate, so the 2-year hot slice
fits with room to spare. Re-measure after widening the universe rather than trusting the
extrapolation.

**Read API live at <https://bumpy-price-api.pages.dev>** (Pages project `bumpy-price-api`,
R2 `HISTORY` binding, `SUPABASE_URL` + `SUPABASE_ANON_KEY` as Pages secrets). Deployed
with `cd api && npx wrangler pages deploy --commit-dirty=true`. The anon key is the only
credential at the edge; `service_role` must never go there.

**Backups:** Supabase free has none. `housekeeping.yml` dumps `instruments`, `sources`,
`corporate_actions` and `data_flags` to `backups/{YYYYMMDD}/*.ndjson.gz` nightly at 02:30
UTC — 4.9 KB measured. R2 holds every price but not the catalogue, and `slug` is an R2
object path (rule 4), so losing `instruments` orphans the history it names. Prices are
re-derivable from the sources; slugs are not.

Workflows: `verify.yml` (credentials), `migrate.yml` (schema, dry-run by default),
`backfill.yml` (resumable, 50 at a time) and `load-db.yml` (hot slice from R2 into
Postgres) are manual; `eod.yml`, `intraday.yml` and `keepalive.yml` are scheduled.

**Intraday** runs `*/30` from 08:00 to 21:00 UTC on weekdays — about 28 firings a day,
covering the European open through the US close. It writes to Postgres only and prunes
`intraday_bars` beyond 5 days in the same job, so the table cannot grow without bound.
At the full universe that is roughly 21k upserted rows per firing and ~110k rows retained,
well inside 500 MB; GitHub Actions minutes are free on a public repo. Each firing costs
one R2 LIST (Class B, 10M/month) and no R2 writes.

**EOD covers only instruments that already have native history in R2**, derived from one
LIST of the bucket rather than a configured limit, so it widens itself as the backfill
progresses and a schedule firing ahead of the backfill does nothing. Verified 18 Dec:
50 instruments processed, 1,598 skipped. `--all` overrides.

### Open items

- [x] **`IRDM` imported, 26 Dec 2026; `ASTR` and `CBSX` still have no source.**
      Resolved by a Google Sheets export through `CsvSource` — $0, no new provider, and
      verified two ways (see the gotchas). The other two have nothing to import:
      Google returns no rows for either, OpenFIGI has withdrawn all three identities, and
      Yahoo 404s `ASTR` and `CBDX.L`. **The paid options were researched and all fail on
      the licence rather than the price** (recorded in the gotchas above, so do not
      re-derive them): no provider checked permits a public unauthenticated API at any
      tier, and Tiingo, Intrinio and Sharadar require deletion on cancellation.
      What remains for those two is a history export the user already holds or is
      licensed to use, imported the same way. A **tombstone row** is no longer blocked
      on the identity question — 0009 settled what keys a dead listing — but the user
      declined it on 26 Dec 2026, so do not build it without asking again.
      **Amended 26 Dec 2026: the prices are now obtainable and the identity still is
      not.** Kibot serves ASTR (765 adjusted / 934 unadjusted rows to 2024-07-17), so
      "nothing to import" no longer holds — but measured the same day, **ASTR and CBSX
      have no composite FIGI *and* no share-class FIGI**, so 0009's escape hatch does
      not reach them and the sentence above about the identity question being settled
      is **wrong for these two**. 0009 keys a dead listing on the share class; ASTR has
      none to key on. A delisted holding is a two-part problem — identity and prices —
      and a price source does not supply identities. See `docs/KIBOT_DESIGN.md` §6 and
      the gotcha below; the posture chosen on 26 Dec 2026 is delisted-gap-fill only.
      **Resolved for `ASTR` the same day, on the user's instruction to serve it.** Rule 4
      is widened a second time (0014): with neither FIGI, the slug keys on
      `(ticker, MIC)` — `astr-xnas`. 765 rows, 2021-07-01 → 2024-07-17, imported from the
      existing private archive by `KibotArchiveSource`, which **cannot make a request**,
      so the licence's two-computer scope is not touched. **The redistribution clause
      still forbids this and the user accepted that risk explicitly**; it is recorded in
      `sources.redistribution_ok = false`, not waived. `CBSX` remains unaddable — Kibot
      404s it, so there are no prices to import whatever is decided about identity.
      **Done the same day: `ASTR` is archived privately** (`pricedb.archive`, 934/934/765
      rows, 2020-10-06 → 2024-07-17), keyed by symbol because there is no FIGI to key on,
      in a bucket with no Pages binding because the licence forbids serving it. So the
      prices are now held and the instrument is still not in the catalogue — those are
      separate problems and only the first is solved. **`CBSX` is closed off entirely**:
      Kibot 404s it too, so it has neither identity nor prices, and only a history export
      the user already holds would change that. **Google Finance checked 27 Dec 2026 and
      has nothing either** — the `LON:`, `AMS:`, `ETR:`, `BIT:` and `SWX:` prefixes all
      return `#N/A`, so the European venues its Irish ISIN (IE00BG5J1M21) implies are
      exhausted as well as the US one. Every route is now tried: OpenFIGI has no identity,
      Yahoo and Kibot both 404, Google Finance returns no rows. **Do not re-derive this** —
      only a history export the user already holds will change it.
      The rule-4 question that was open here is **settled**: 0014 widened it on 26 Dec
      2026 so a FIGI-less listing can be served, and `ASTR` is served that way. It does
      not help `CBSX`, because that one has no prices either.

- [ ] **Audit the index collections against the indices themselves.** `sp500+ndx100`
      produced 504 rows and **nothing ever compared that to the index**. Two separate
      causes of loss were found on 26 Dec 2026 only because a user's holdings export
      happened to name a missing one: every dotted ticker (Berkshire, Brown-Forman) and
      every ADR (7 names). Both are fixed, but the *absence of the check* is the finding —
      a third cause would be just as invisible. The check is cheap: re-fetch each
      constituent list and diff against `seed/universe.csv` + `seed/unresolved.csv`, with
      every miss carrying a reason. Until then the universe's coverage claim is unverified.
      Note a full rebuild now admits the 7 ADRs, so the next rebuild changes the row count.

- [x] **Alias layer built, 26 Dec 2026** (decided 24 Dec). Chosen over both the status quo and
      a fund-centric rewrite: keep listing-centric storage, and map `(ticker, MIC)` of a
      cross-listing we do *not* hold onto the instrument we do. Derived for free from
      `figi.listings_for_isin()` (built) plus the `share_class_figi` already stored.
      **~327 further London tickers would resolve at zero storage and zero EOD cost**,
      and the same machinery covers Euronext/SIX/Milan.
      * Measured basis for serving one venue in place of another, same fund: **0.07–0.20%
        median price difference from 2012 on**, p95 under 0.75%, max under 2%. Launch-year
        noise is large (17.8% median in 2010) and confined to whichever line was illiquid —
        which in the case tested was the *London* one, so a single canonical series is
        sometimes the better data.
      * What does not convert, and must be disclosed rather than hidden: trading calendars
        differ by ~7 days/year; `currency=native` would return the target's currency, not
        the alias's; and distributions on a dist line are only approximate once converted.
      * Requirements: disclosure is **not optional** — `x-aliased-from` on `/v1/history`
        (the body is gzip passthrough, so a header is the only channel) and `aliased_from`
        on the JSON endpoints. Aliases must surface in `/v1/instruments?search=`, the app's
        only discovery path. An alias must never shadow a real `(symbol, mic)`; assert it
        in `check_db.py`. RLS + explicit `grant select` (the 0002 lesson), and any view
        needs `security_invoker = true` (the view-tunnelling lesson).
      * **Built**, every requirement above included: `0013` (`instrument_aliases` +
        `alias_targets`), `universe/aliases.py`, `loadaliases.py`, `load-aliases.yml`,
        disclosure on all five symbol endpoints, and the `check_db.py` assertion.
        **4,411 aliases across 12 venues** — 13× the ~327 predicted, because that figure
        counted London alone. `CSPX`, `EMIM` and `VWCE` all resolve.
      * **Not live yet**: `0013` is unapplied and the Pages function undeployed. Both
        need credentials this session does not hold.
- [ ] **`/v1/quotes` resolves an ambiguous bare ticker by first match.** See the gotcha
      above — `COST` returns Costain Group, and `SPXS` can now return either a long or an
      inverse-3x S&P 500 fund. `/v1/history` already 409s on the same input, so the two
      endpoints disagree about the same symbol. Pre-existing for 33 symbols; the London
      additions made it 36. Fix is to share `resolve`'s ambiguity rule, which means
      deciding what a *batch* endpoint does when one of 100 symbols is ambiguous —
      probably report it in `missing` with a reason rather than failing the request.
      **Half-answered 26 Dec 2026**: the alias path added to `/v1/quotes` leaves an
      ambiguous *alias* in `missing` rather than guessing, so the shape of the fix is
      settled and exercised. The 36 ambiguous **real** tickers still take first match.

- [x] **Run the `*.pages.dev` cache smoke test.** **PASSED 19 Dec 2026** on
      `bumpy-cache-smoke.pages.dev`: MISS then two HITs returning the same nonce from
      `caches.default`. Edge caching is real on `pages.dev`, so the read API needs no
      custom domain to meet its latency target and the `API.md` TTL table is
      implementable as written. The P0 finding that `cache.put()` is a no-op on
      `workers.dev` is what made this worth proving rather than assuming.
- [x] **The app does not use Supabase — answered 20 Dec 2026.** It is local-first
      (expo-sqlite + Drizzle on device, no auth, no accounts, no sync) and consumes only
      the read API. **The second project slot is free**, so a staging project is possible
      after all; the app session will say before that changes.
- [ ] **`name` is inconsistently sourced, and three were wrong.** Checked 19 Dec 2026
      against OpenFIGI for all 1,646 rows: 77 names score below 0.45 against the official
      one, but **most of those are the seed being *better*** — "LVMH" and "BBVA" beat
      `LVMH MOET HENNESSY LOUIS VUI` and `BANCO BILBAO VIZCAYA ARGENTA`, and many Xetra
      ETFs carry exchange codes (`ISHS4-MCNTCHETF DLA`) where OpenFIGI reads cleanly. So
      a bulk rewrite would make the catalogue worse. Three were genuinely wrong and are
      fixed: `OBEL` Mobistar → Orange Belgium (renamed 2016), `DHL` Deutsche Post → DHL
      Group (renamed 2023), and `VXX` **"Barclays PLC"** → the iPath VIX ETN it actually
      is — named after its issuer, which a scan confirmed is a one-off among ETFs.
      What remains is a display-quality question: pick the better of the two sources per
      row, or leave it. No price or key is affected, since `name` is not a key.
- [x] **Unknown query parameters are rejected — done 20 Dec 2026.** `/v1/instruments`
      accepted `offset` and discarded it, so `?limit=200&offset=200` served the *same*
      200 rows as offset 0 and a caller reading 400 XLON instruments would find 246.
      Fixed as the general case rather than the one parameter: `rejectUnknown` in
      `api/lib/http.js` returns **400 `unsupported_parameter`** naming what the endpoint
      does accept, applied to all six endpoints, with `offset` pointing at `next_cursor`.
      `_` is allowed everywhere as a documented cache-buster, because the edge keys on the
      full URL and verifying a change otherwise means waiting out a 6-hour TTL.
      **The same pass found `adjusted`**, documented in `API.md` for `/v1/history` with a
      default and a `true` variant and **never implemented** — strictly worse than
      `offset`, which at least was undocumented. It cannot be implemented: dropping a
      column means decompressing the stream. Every row already carries both closes
      (element 4 raw, element 5 adjusted), so `API.md` now says that instead.
- [x] **Cheap EOD follow-ups — both done, 19 Dec 2026.** Unchanged `recent` PUTs are
      skipped by comparing deterministic gzip bytes (`eod.update_variant`), and `limit`
      now reaches the load step as well as the EOD step (`eod.yml`). Verified in place
      before closing: the item outlived the work by a day.
- [ ] **Improve Nordic/Belgian resolution.** OMX Stockholm 30 yields 8 of 30 (Swedish share-class
      ticker format) and BEL 20 yields 11 of 21 (stale Wikipedia table).
- [ ] **GitHub drops ~90% of this repo's cron firings and delays the rest by hours.**
      The single most consequential operational fact here, measured 24 Dec 2026 over every
      run the Actions API holds, and it **supersedes an earlier reading of "intraday has
      never fired"** — on 20 Dec intraday genuinely had zero scheduled runs, and it started
      firing on 21 Dec, so that conclusion was true when taken and wrong a day later. Check
      a schedule over several days before calling it dead *or* healthy.
      * **Intraday** (`*/30 8-21 * * 1-5`, 28 expected per weekday) delivered **1, 3, 3, 1**
        firings on 21–24 Dec — about **11%** — and roughly a third land at 00:00–01:30 UTC,
        i.e. hours *outside* the window they were scheduled in.
      * **EOD** (`0 23` and `0 12`) fired at 02:59, 03:01, 03:39, 18:25 and 18:30 — **4 to
        6 hours late**, far past the "10–30 min" the gotcha above records.
      EOD survives this because each run re-fetches a multi-day window, so lateness costs
      nothing. **Intraday does not:** `latest_quote` refreshes roughly 3× a day at
      unpredictable times, while `API.md` promises ≤30 min. Either the promise changes or
      the trigger does — a cron this unreliable cannot carry a freshness guarantee.
- [ ] **`/v1/health` drops a job once a chattier one outruns it.** It reads the latest **20**
      `job_runs` rows and collapses them per job (`api/functions/v1/health.js`), so a job
      writing one row a day disappears behind one writing many. Measured 20 Dec: `eod` is
      **absent from the response entirely**, in the endpoint whose whole purpose is spotting
      staleness, and nothing in the payload says a job is missing rather than fine. Same
      shape as the `db-max-rows` truncation fixed in P5: a silent cap inside the monitor.
      Needs a per-job latest (a view, as `market_freshness` was) rather than a bigger limit.
- [x] **App-triggered instrument ingestion — investigated and declined, 24 Dec 2026.**
      Asked whether the app could request an unknown ticker and have the database add it
      automatically. **It is feasible**, and the research is worth keeping so it is not
      re-derived, but the user chose to **keep adding instruments by request instead**, with
      nothing entering the database unreviewed. Do not build it without asking again.
      * It can never be *synchronous*. The edge has 10 ms of CPU (rule 10); resolving and
        backfilling one instrument is ~2 min of Python. The best possible shape is
        accept-now / ready-shortly, so the app needs a pending state either way.
      * Speed is **not** the obstacle: single-slug backfill 52 s, load 36 s, actions 55 s,
        measured on VWRL — about 2 min merged into one workflow.
      * The obstacles are **trust and surface**: immediate triggering needs a
        `contents: write` PAT held at a public, unauthenticated edge, and feeds
        attacker-controlled input into a workflow holding `service_role` and the R2 keys
        (rule 2's spirit). A scheduled drain avoids both and is unusable — see the cron
        finding above.
      * The *cheaper* fix for the actual symptom ("ETFs I need are missing") is that **ETF
        coverage spans only ARCX and XETR** — no LSE, Euronext or SIX ETF listings exist in
        the universe at all. Widening those venues would remove most misses with no new
        machinery. Still open as an option.
- [x] **Resolution from `(ticker, MIC)` alone is safe — measured 24 Dec 2026.** The
      gotchas above read as though a constituent-list name is *required* to resolve an
      identity. It is not: `figi.pick` filters to the venue's exchCode **first**, and that
      usually leaves a single candidate, which needs no discriminator. Tested with a cold
      cache and `names=None` — the way any ad-hoc request arrives — `BA`, `EWG`, `ULVR`,
      `UTG` and `SHC` on XLON all returned **exactly the FIGI the curated seed holds**,
      including the `BA` → `BA/` dotted-form retry. The name breaks ties between several
      *same-venue* listings, which is the rare case. **What is still unsafe is a ticker
      with no venue**: `VWRL` alone has four real listings, and picking one stores another
      exchange's prices under the wrong slug. Always require a MIC; never infer one.
- [x] **First unattended full-universe EOD runs — passed, 22–24 Dec 2026.** Five scheduled
      runs, all `success`, **42–62 min against `timeout-minutes: 180`**. At ~2.3 s per
      instrument that leaves room for roughly **3,000 more instruments** before EOD is the
      binding limit; Postgres (74 KB per instrument, 122 MB of 500 MB) allows ~5,100. **EOD
      runtime, not storage, is what caps how far the universe can grow.**
