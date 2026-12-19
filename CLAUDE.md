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
  `history/{instrument_id}/{cur}.full.ndjson.gz` + `.recent.ndjson.gz`, `cur ∈ {native,USD,EUR,GBP}`,
  plus `manifest.json`. Split full/recent so an EOD run rewrites only the current year.
  **Measured 10 Dec 2026: 19.8 KB per instrument versus 572 KB for a full rewrite — a 96.5%
  saving.** Note `recent` grows through the year, from ~0 in January to ~20 KB by December, so
  the earlier "~2 KB" figure was wrong. Concatenated gzip members are a valid gzip stream
  (RFC 1952), so the read path streams both bodies back to back with **zero decompression**.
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
| Stooq | key via CAPTCHA, undocumented daily cap | — | bulk ZIPs at `stooq.com/db/h/` for backfill |
| OpenFIGI | 10 jobs/req, 25 req/min, no key | 1,847 lookups (cached) | identity resolution; ~8 min for the universe |
| Alpha Vantage | 25/day (5/min) | — | fallback / spot check only |
| Twelve Data | 800/day (8/min) | — | fallback / spot check only |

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
- **Raw and adjusted close are both stored.** Apply splits retroactively when they arrive.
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
- **There are no genuine LSE-listed ETFs in the universe**, so the predicted 100× LSE-ETF
  unit error could not fire. The two XLON rows typed `etf` (`EWG.L`, `SHC.L`) are ordinary
  FTSE 250 shares — Yahoo reports both as `EQUITY` in `GBp`, and their `minor` unit is
  correct. The seed's **`type` is wrong for these two**, which affects the `type` filter on
  `/v1/instruments` but no price. The risk stays latent: it returns the moment a real LSE
  ETF is added.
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
- **Backfill resume was a lie until 19 Dec 2026.** The skip set came from
  `.cache/backfill_state.json`, which does not survive a GitHub runner, so every workflow
  run restarted from scratch — the 1,648 run re-fetched the 1,100 already done. It now
  derives from the **manifests** in R2 (written last, after every variant, so a
  half-written instrument is retried). One LIST, same trick as `eod.backfilled_slugs`.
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
- **The edge cache is per-colo, and `max-age` is exact.** Measured 19 Dec 2026 on
  `pages.dev`: HIT with a rising `age` header to 55 s, MISS precisely at 60 s, so the
  TTLs in `API.md` are honoured literally. But a request from one country HIT an entry
  that a request from another MISSed seconds later — Cloudflare caches at each edge
  location independently. **Budget accordingly: one TTL window can cost one origin read
  per colo, not one globally.** With `/v1/quotes` at 30 s that is the multiplier on
  Supabase's 5 GB egress, which is the binding limit.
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

### Full universe loaded (19 Dec 2026)

Backfill complete: **1,646 of 1,646 instruments, 9.77M rows, 610 MB in R2** (6% of the
10 GB allowance). Postgres hot slice **122 MB of 500 MB**, 817k `daily_prices` rows.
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

- [x] **Run the `*.pages.dev` cache smoke test.** **PASSED 19 Dec 2026** on
      `bumpy-cache-smoke.pages.dev`: MISS then two HITs returning the same nonce from
      `caches.default`. Edge caching is real on `pages.dev`, so the read API needs no
      custom domain to meet its latency target and the `API.md` TTL table is
      implementable as written. The P0 finding that `cache.put()` is a no-op on
      `workers.dev` is what made this worth proving rather than assuming.
- [ ] **Will the mobile app also use Supabase?** If yes, both free project slots are consumed and
      there is no staging project — dev becomes local Postgres in Docker. The schema already
      creates the `anon` role when absent, so it applies to a bare Postgres unchanged.
- [x] **Apply `0001_init.sql` to a real database.** Done 18 Dec 2026 via `migrate.yml`.
      11 tables (the 10 plus `schema_migrations`), **RLS verified on every one** —
      `apply_migrations.py` creates its own tracking table, which had missed the
      migration's RLS block and was therefore readable by the anon key.
- [x] **Reconcile `currency` and `price_unit` against the price source.** Done in P2: the backfill
      takes the unit from the source's own currency string and raises `unit_suspect` on
      disagreement. No corrections fired across the 50-instrument run, so the seeded XLON rows
      are correct — but see the LSE ETF gotcha before widening the universe.
- [ ] **Decide whether to truncate pre-1999 LSE history. Scoped 19 Dec 2026, and it is
      far narrower than it looked.** Measured over all 246 XLON instruments: 115 have
      pre-1999 history, **267,712 pre-1999 rows**, and across them **282** day-over-day
      moves >50% before 1999 against **25** from 1999 on. But only **15 of 115
      instruments are affected at all**, and three of them — `COA` 125, `ULVR` 99,
      `BA` 34 — account for **258 of the 282 (91%)**. So blanket truncation would discard
      267,712 rows to fix 282 points in 15 instruments. Repair is no better: of ULVR's 99,
      only 34 are isolated single-day spikes (COA 38 of 125, BA 11 of 34) — the rest come
      in runs, and rule 6 forbids guessing a replacement. The live options are therefore
      **truncate only the 15 affected**, or **expose a per-instrument "clean from" date**
      and let the app default charts to it.
- [x] **Load the backfill's `data_flags` into Postgres.** Done 18 Dec 2026; 21 flags loaded.
      Correction: there is no `*.flags.ndjson` file — the rows live under `items[].flag_rows`
      inside each `jobs/backfill/{stamp}.json` summary, which is what `loaddb.py` reads.
      A reload clears an instrument's *unresolved* flags first, since `data_flags` has no
      natural key; anything marked resolved survives.
- [x] **Scale the backfill to the full universe.** Done 19 Dec 2026: 1,646/1,646.
- [x] **European venues lag by a session — root-caused 19 Dec 2026.** It is a
      publication delay, and the mechanism is now exact: Yahoo emits the session's row
      with `Open` and `Volume` but a **NaN close**, which rule 6 correctly drops (see
      gotchas). Not a code defect. The real defect was that nothing *reported* it —
      fixed by retrying short series, not just empty ones, and by
      `symbols_behind_venue_close` in the run summary. The 12:00 UTC catch-up and the
      5-day window do the recovering.
      **`/v1/health` undercounted it badly: 773 of 1,646 instruments were a session
      behind, not the ~320 in six venues that the summary showed.** XETR read "18 Dec"
      on the strength of 13 instruments out of 342 — see the `market_freshness` item
      below. Verify a catch-up by paging `/v1/instruments?exchange=` per venue, never
      by the health summary, until that view is fixed.
- [x] **Fifteen rows carried the wrong security's FIGI — fixed 19 Dec 2026.** The
      "two mistyped XLON rows" item was wrong about what was broken: `type: etf` was
      *correct* for the FIGI stored against `EWG` and `SHC`; the **identity** was wrong.
      A full audit of all 1,646 rows found 15, in three classes.

      **Wrong company (11):** `ADM`→Archer-Daniels-Midland, `ALFA`→Alfa Laval,
      `ASC`→ABG Sundal Collier, `ATG`→ATM Grupa, **`BA`→Boeing**, `EWG`→iShares MSCI
      Germany, `FSG`→Fabryka Sprzetu, `GEN`→Genmab, `ROSE`→Rose Petroleum,
      `SHC`→Amundi CAC 40 −1x, `TRN`→Terna. **Wrong venue line, same company (3):**
      `CVSG`, `FRES`, `PPH` held the XL/E1 multilateral composite, not the LN listing.
      **Superseded entity (1):** `SYY` held SYSCO CORP where the live entity is SYSCO
      HOLDINGS CORP.

      Prices were always right, so nothing the app rendered was wrong. The exposure was
      rule 4's whole purpose: a licensed provider keyed on FIGI would have fetched
      Boeing's prices for a slug the app labels BAE Systems.

      Remediated end to end: generator fixed, seed corrected, 15 new slugs backfilled
      (68,170 rows, 4.2 MB), hot slice loaded, old rows deleted by `0008`, 105 orphaned
      R2 objects retired. R2 is back to 1,646 slugs = the universe. **`UTG` was a false
      positive of the first audit** and is untouched — see the name-scoring gotcha.
- [ ] **Decide whether to truncate pre-1999 LSE history.** Yahoo's 1990s LSE data mixes scales
      (see gotchas). Currently flagged and kept, per rule 6.
- [x] **Load the backfill's `data_flags` into Postgres.** Done 18 Dec 2026; 21 flags loaded.
      Correction: there is no `*.flags.ndjson` file — the rows live under `items[].flag_rows`
      inside each `jobs/backfill/{stamp}.json` summary, which is what `loaddb.py` reads.
      A reload clears an instrument's *unresolved* flags first, since `data_flags` has no
      natural key; anything marked resolved survives.
- [x] **Scale the backfill to the full universe.** Done 19 Dec 2026: 1,646/1,646.
- [x] **European venues lag by a session — root-caused 19 Dec 2026.** It is a
      publication delay, and the mechanism is now exact: Yahoo emits the session's row
      with `Open` and `Volume` but a **NaN close**, which rule 6 correctly drops (see
      gotchas). Not a code defect. The real defect was that nothing *reported* it —
      fixed by retrying short series, not just empty ones, and by
      `symbols_behind_venue_close` in the run summary. The 12:00 UTC catch-up and the
      5-day window do the recovering.
      **`/v1/health` undercounted it badly: 773 of 1,646 instruments were a session
      behind, not the ~320 in six venues that the summary showed.** XETR read "18 Dec"
      on the strength of 13 instruments out of 342 — see the `market_freshness` item
      below. Verify a catch-up by paging `/v1/instruments?exchange=` per venue, never
      by the health summary, until that view is fixed.
- [ ] **Eleven XLON rows carry another company's FIGI.** The "two mistyped XLON rows"
      item was wrong about what was broken. `type: etf` is *correct* for the FIGI stored
      against `EWG` and `SHC` — the FIGI really is an ETF's. The **identity** is wrong,
      and a full audit of all 1,646 rows on 19 Dec 2026 found 11 such rows, every one on
      XLON. Nine were invisible because their `type` happened to be right:

      | symbol | seed name | the stored FIGI actually names |
      |---|---|---|
      | ADM | Admiral Group | Archer-Daniels-Midland |
      | ALFA | Alfa Financial Software | Alfa Laval AB |
      | ASC | ASOS | ABG Sundal Collier |
      | ATG | Auction Technology Group | ATM Grupa SA |
      | EWG | Eurowag | iShares MSCI Germany ETF |
      | FSG | Foresight Group | Fabryka Sprzetu i Narzedzi |
      | GEN | Genuit Group | Genmab A/S |
      | ROSE | Rosebank Industries | Rose Petroleum |
      | SHC | Shaftesbury Capital | Amundi CAC 40 Daily -1x Inverse |
      | TRN | Trainline | Terna SpA |
      | UTG | Unite Group | (FIGI resolves to nothing) |

      **The prices are right**; Yahoo's `ADM.L` is Admiral. So nothing the app renders
      today is wrong. The danger is rule 4's whole purpose: swapping in a licensed
      provider keyed on FIGI would fetch **Archer-Daniels-Midland's** prices for a slug
      the app shows as Admiral Group. `share_class_figi` also links these 11 to the
      wrong company's cross-listings.

      Generator fixed (`figi.pick`); the seeded rows are not. Correcting them means new
      slugs — `slug` is immutable (rule 4) — so: re-seed the 11, back-fill the new slugs
      (~1 min for 11), `loaddb`, deactivate the old rows, delete the 11 old R2 prefixes.
      No slug collisions; the full list with corrected FIGIs is `seed/wrong_identity.csv`.
      **Cheapest now**: 11 rows and ~4 MB today, against a silent wrong-security swap later.
- [x] **Keep precomputing the currency variants — decided 19 Dec 2026.** Revisit only if
      storage becomes binding, and it is nowhere near: measured per-asset cost is
      **65.5 bytes/row across all variants**, 0.427 MB per stock and 0.194 MB per ETF
      (ETFs are young — median 12.3y history against 27.1y for stocks). Dropping to
      native-only would reclaim ~395 MB of 610 MB, i.e. 4 points of a 10 GB allowance.
      Measured why it cannot move to the edge instead: converting Apple's 11,598 rows
      costs **36 ms** against a hard 10 ms CPU budget (gunzip 1.7, parse 2.8, the
      arithmetic itself 0.5, re-serialise 6.8, **re-gzip 24.8**) — on a laptop with
      native zlib, so that is a floor, not an estimate. Touching the bytes is what
      costs; the conversion is free. Converting on the *client* is the viable form if
      it is ever wanted, at the price of re-implementing rule 7 and the 1999 FX
      truncation in every consumer. **Storage is the fifth constraint, not the first**
      — ceilings are EOD wall-clock ~3,600 instruments, Postgres hot slice ~6,700,
      R2 Class A ~11,900, R2 storage ~24,000 (stocks) to ~51,000 (ETFs).
- [x] **Parallelise the EOD R2 writes.** Done 19 Dec 2026. The writes, not the fetch,
      were the ceiling on universe size: fetching all 1,646 symbols took **104 seconds**
      while the other **119 minutes** went on ~6,600 serial PUTs at ~1.1 s each — nothing
      was working hard, every second was spent waiting on a socket. **Measured at
      concurrency 16 on a 100-instrument run: 0.374 s per instrument against 4.34 s
      serial, an 11.6× speedup**, which puts a full EOD step at ~11.5 min instead of 121.
      Total run ~65 min, so the wall-clock ceiling moves from ~3,600 instruments to
      **~9,050 — past the Postgres hot slice at ~6,745, which is now the binding limit**.
      Parallel *per instrument*, never per object: `update_one` writes the manifest last,
      so an interrupted instrument has no manifest and is retried, and splitting one
      instrument's writes across workers would break that. Results are indexed back into
      their input slot because `as_completed` yields out of order. `botocore`'s connection
      pool defaults to **10**, so 16 workers would have serialised on the pool and logged
      `Connection pool is full` instead of going faster — `MAX_POOL_CONNECTIONS = 64`.
      `--concurrency 1` restores serial behaviour.
- [x] **EOD must not write a bar for a session that is still open.** Done 19 Dec 2026, and
      a second pass now runs `0 12 * * 2-6` alongside the 23:00 primary. `end = date.today()`,
      so the window includes today. Safe for the 23:00 UTC firing with every covered market
      closed, but it blocks running EOD more than once a day: a midday pass would store
      Europe's partial in-progress bar as that day's close, self-correcting only on the
      evening run. The timing cannot be threaded — European closes landed after 07:28 UTC
      while European markets open at 08:00 — so the fix belongs in the window, not the
      cron. `venue_is_open` in `intraday.py` already does the test. With that guard EOD
      becomes safe to run at any hour, which is what makes the **second daily run** (the
      real remedy for Yahoo publishing European closes late) correct rather than merely
      tolerable. **Undecided means still open here, the opposite of
      `intraday.venue_is_open`** — there a wrong "closed" freezes an instrument forever,
      here it stores a provisional price, while a wrong "open" only defers the bar to the
      next run where it is yesterday and lands anyway. A test states the polarity so it
      does not get "fixed" to match intraday.
- [ ] **Crypto needs its own identity scheme before any row is fetched.** Verified at
      OpenFIGI 19 Dec: `BTC-USD` returns **27 FIGIs**, one per crypto venue, ids beginning
      `KKG` not `BBG`, **`compositeFIGI` null on every one**, and venue codes (`CBSE`,
      `KRKN`, `GMNI`) that are proprietary, not ISO MICs. So rule 4's `(compositeFIGI, MIC)`
      breaks on both halves, and `slug` is immutable, so it cannot be retrofitted. The
      bare tickers are a trap: `BTC` resolves to **BTC Health Ltd** (Australian equity)
      and `ETH` to **Eurotech SpA** — the `yfinance.isin` failure mode again. Yahoo's
      `BTC-USD` is a synthetic aggregate matching none of the 27, so storing it under a
      venue-specific identity would be the `IHG.L` mistake made structurally.
- [ ] **`market_freshness` reports the freshest instrument per venue, not the stalest.**
      The view uses `max(i.last_date)`, so one current instrument makes a whole venue read
      current — XETR showed 18 Dec with 329 of 342 at 17 Dec. **This is the second time
      `/v1/health` has been blind in the one endpoint built to detect staleness**: 0006
      added the view to fix PostgREST's silent 1,000-row cap and introduced this instead.
      It wants `min(last_date)` plus a count of how many are behind, not a max.
- [ ] **`/v1/history` and `/v1/quotes` disagree about symbols, and about currency.**
      `/v1/quotes?symbols=ULVR.L` resolves (P5 taught it to fall back to `yahoo_symbol`
      for the `BMW.DE` case) but `/v1/history/ULVR.L` 404s, because it resolves through
      `splitSymbol`, which only recognises a 4-letter MIC suffix. An app that gets a
      working quote for a symbol then 404s on its chart. Separately,
      `/v1/history/AAPL?currency=USD` 404s with *"has no USD series. Available: EOD, GBP,
      native"* — correct, since a USD-native instrument stores no duplicate USD file, but
      "give me Apple in dollars" is the most natural request in the system. A request for
      the native currency should serve the native file.
- [ ] **`/v1/instruments` silently ignores `offset`.** It pages by `next_cursor`, but an
      `offset` parameter is accepted and discarded, so `?exchange=XLON&limit=200&offset=200`
      returns the *same* 200 rows as offset 0 — and a caller that trusts it reads 400
      instruments where there are 246. **Unknown parameters being ignored rather than
      rejected has now produced a wrong number three times** (`mic=` instead of
      `exchange=`, a 60-row limit covering no lagging venue, and this), each time in
      analysis rather than in the app. Either honour `offset` or reject unrecognised
      query parameters with a 400; silently ignoring them is the trap.
- [ ] **Cheap EOD follow-ups.** Gzip output is deterministic (`mtime=0`), so a pass could
      compare bytes and skip unchanged PUTs — that makes the second daily run nearly free
      in Class A ops instead of taking it to ~283k/mo. And `limit` reaches only the EOD
      step, so a 60-instrument test run still pays for a full ~54 min Postgres load.
- [ ] **Improve Nordic/Belgian resolution.** OMX Stockholm 30 yields 8 of 30 (Swedish share-class
      ticker format) and BEL 20 yields 11 of 21 (stale Wikipedia table).
