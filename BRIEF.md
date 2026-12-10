# Project brief: Free market-price database for an investment-tracking app

> Paste this whole file into a new Claude Code session (or save it as `BRIEF.md` / `CLAUDE.md` in an empty repo and tell Claude Code to read it).
> Written 3 Dec 2026. Free-tier limits change often — **verify every limit below against the provider's current docs before relying on it.**

---

## 1. What we're building

A cloud-hosted price database plus a small read API. Its job is to feed my investment-tracking **mobile app** (being built in parallel, framework not chosen yet) so that the app never has to call market-data providers itself. The app should get prices with **one fast HTTPS call**, served from cache/CDN wherever possible.

**Hard constraint: everything must run at $0/month.** Combining several free services is fine. I'm OK with free tiers that need a credit card on file.

## 2. My requirements (decided)

| Topic | Decision |
|---|---|
| **Assets, phase 1** | **Stocks and ETFs only, from US and European exchanges** (NYSE/Nasdaq, Xetra, Euronext incl. Lisbon/Amsterdam/Paris, LSE, Borsa Italiana, SIX, etc.). **No** crypto, FX-as-an-asset, funds or commodities for now. |
| **Universe** | A **fixed broad list**, seeded from a CSV in the repo. Long-term goal is "everything listed", so the design must scale to that without being rewritten. |
| **History** | **Maximum available** daily history for each instrument. |
| **Freshness** | End-of-day is fine for history. For **today's price**, I want the **fastest refresh I can get for free**, ideally **≤ 60 min** during market hours. |
| **Currency** | Store every price in the instrument's **native trading currency**. Also store **FX rates** (daily history plus an intraday latest rate) so the app can convert any price into any currency, e.g. a US stock shown in EUR. |
| **Users** | The app will be **public**. I've chosen to accept the licensing risk of free sources for now. Even so, keep every data source behind a swappable adapter so a paid or licensed provider can be dropped in later without touching the schema or API. |
| **Accounts available** | GitHub, Supabase, Cloudflare. Card OK (e.g. Oracle Cloud Always Free as plan B). |
| **App client** | Mobile app, framework undecided, so the read API must be plain HTTPS + JSON and framework-agnostic. |

## 3. Constraints I already found (verify these)

- **Supabase Free:** 500 MB database per project, max 2 active projects, 5 GB egress. **Projects pause after 1 week of inactivity** (our scheduled writes should keep it active, but add a health check anyway). If my app also uses Supabase, that uses one of the 2 project slots.
- **Cloudflare Free:** R2 has 10 GB storage, 1M writes and 10M reads per month, and **free egress**. D1 has 500 MB per DB and 5 GB total. KV has 1 GB. Workers allow roughly 100k requests per day.
- **Max daily history for ~2,500 instruments is about 10M+ rows**, which is around 1–1.5 GB in Postgres. That's **too big for Supabase Free**, hence the hot/cold split below.
- **Yahoo Finance (yfinance)** is free and covers US and EU, but it is unofficial: undocumented rate limits, 429 errors, IP blocks, and it breaks when Yahoo changes its site. Must be used gently, with batching, backoff and caching.
- **Stooq** now requires an API key (obtained via a CAPTCHA) and has a daily request quota. It also offers bulk ZIP/CSV database snapshots, which are useful for the one-time history backfill.
- **Most free keyed APIs** (Alpha Vantage ~25 calls/day, Twelve Data ~800/day, EODHD ~20/day, Marketstack ~100/month) are too small for a broad universe. They're only useful as fallbacks or for spot checks.
- **FX:** Frankfurter (frankfurter.dev, ECB and other central-bank rates) is free, needs no key, has history back decades, and its blended rates are allowed for commercial use.

## 4. Proposed architecture (challenge it if you find something better)

```
             ┌──────────── GitHub Actions (cron, Python) ────────────┐
             │  backfill (one-off) │ daily EOD job │ hourly intraday │
             └─────────┬──────────────────┬────────────────┬─────────┘
                       │                  │                │
          cold history │        hot data  │                │
                       ▼                  ▼                ▼
          Cloudflare R2 (files)     Supabase Postgres (500 MB)
          1 file per instrument:    instruments, latest_quote,
          full daily OHLCV history  daily_prices (last ~2y),
          (gzipped JSON or Parquet) intraday_bars (last ~5d),
                                    fx_daily, fx_latest, corporate_actions,
                                    job_runs (logs/health)
                       ▲                  ▲
                       └──── Cloudflare Worker = public read API ────┐
                             (edge cache, CORS, API key, rate limit) │
                                                                     ▼
                                                           Mobile app
```

**Why:** R2 holds the bulky history for free with free egress, so a full history loads from the CDN in one request. Postgres holds only the small, frequently updated hot data. The Worker gives the app one stable API, so storage or providers can change later without changing the app.

**Plan B (decide after measuring):** if the hot DB outgrows 500 MB or the pause rule causes trouble, consider Cloudflare D1, Neon, or self-hosted Postgres on an Oracle Cloud Always Free VM. Present the trade-offs to me before switching.

## 5. Data sources (adapter pattern)

Build a `PriceSource` interface (e.g. `get_daily_history`, `get_daily_bars(date)`, `get_intraday_bars`, `get_corporate_actions`) and implement:

1. **Yahoo / yfinance (primary):** history backfill, daily EOD and hourly intraday for US and EU. Use batched `download()` calls, pacing, jittered retries and exponential backoff on 429 errors. Map exchange suffixes (`.DE`, `.AS`, `.PA`, `.LS`, `.L`, `.MI`, `.SW`, …).
2. **Stooq (secondary):** history backfill (bulk files) and a fallback when Yahoo fails for a ticker.
3. **A keyed free API (tertiary, optional):** small-volume fallback for a few tickers only. Pick whichever is best at build time.
4. **Frankfurter:** daily FX history and the daily latest rate. Get **intraday FX** from Yahoo (`EURUSD=X` etc.) on the hourly job.

Every price row records its `source`, so mixed-source data stays traceable.

## 6. Data model (starting point)

- **instruments:** internal id, symbol (canonical), per-source symbol mapping (yahoo_symbol, stooq_symbol, …), ISIN, name, type (stock/etf), exchange MIC, country, **currency**, **price_unit** (see GBp note), timezone, active flag, first/last date available, added_at.
- **daily_prices** (hot: last ~2 years): instrument_id, trade_date (exchange-local), open, high, low, close, **adj_close**, volume, source. Primary key (instrument_id, trade_date).
- **intraday_bars** (hot: rolling ~5 trading days): instrument_id, ts (UTC), OHLCV, source. Prune old rows daily.
- **latest_quote:** one row per instrument with price, prev_close, change, change_pct, as_of (UTC), market_state, is_stale, source.
- **corporate_actions:** splits and dividends (ex-date, amount/ratio, currency).
- **fx_daily** (full history) and **fx_latest:** base, quote, date/ts, rate, source.
- **job_runs:** job name, started/finished, counts, errors. This drives monitoring.
- **R2 history files:** `history/{instrument_id}.json.gz` (or Parquet) with the full daily OHLCV + adj_close, plus a small manifest with last date and row count. Rewrite or append after each EOD run.

**Gotchas to handle explicitly**
- **LSE prices are often quoted in GBp (pence), not GBP.** Store the unit and normalise consistently.
- The same ETF can be listed on several exchanges in different currencies. Each listing is its own instrument; link them via ISIN.
- Trading days differ by exchange: use exchange-local trade dates and per-exchange holiday calendars (e.g. `exchange_calendars` / `pandas_market_calendars`).
- Store both raw close and adjusted close. Apply splits retroactively when they arrive.
- Never overwrite good data with empty or zero values from a flaky source. Validate first (no negative prices, flag jumps over 50% day-over-day for review).

## 7. Jobs and schedule (GitHub Actions)

- **Backfill (manual trigger, resumable):** full history for the whole universe into R2, plus the last ~2 years into Postgres. Must be idempotent and checkpointed, because Yahoo will throttle mid-run.
- **Daily EOD:** run once after the US close (EU closes earlier, so either one run after the US close or separate EU and US runs). Upsert daily bars, corporate actions and FX, then refresh the R2 files and the `latest_quote` prev_close.
- **Intraday:** roughly hourly while any covered market is open (approx. 08:00–21:00 UTC on weekdays). Fetch the latest bars and update `latest_quote` + `intraday_bars` + `fx_latest`. Skip exchanges that are closed. Aim for the shortest interval that stays reliable and within free limits; tell me what interval you chose and why.
- **Housekeeping:** prune intraday bars, check DB size against the 500 MB limit, write job_runs, and keep Supabase active.
- Consider making the pipeline repo **public** (secrets in GitHub Secrets) for unlimited free Actions minutes. Note that GitHub cron can run late, and scheduled workflows get disabled after a period of repo inactivity, so add a keep-alive.

## 8. Read API for the app (Cloudflare Worker)

Versioned, JSON, CORS enabled, simple API key, per-IP rate limit, and edge caching with TTLs matched to data freshness (e.g. quotes ~60 s, history until the next EOD run).

- `GET /v1/instruments?search=&exchange=&type=`: search the universe
- `GET /v1/quotes?symbols=AAPL,VWCE.DE,…&currency=EUR`: latest prices in batch, with an optional conversion. Each item includes `price`, `currency`, `as_of`, `is_stale`, `prev_close`, `change_pct`.
- `GET /v1/history/{symbol}?from=&to=&adjusted=true&currency=`: daily bars, merging R2 history with the newest days from Postgres
- `GET /v1/intraday/{symbol}`: today's bars
- `GET /v1/fx?base=USD&quote=EUR&date=`: a single rate or a series
- `GET /v1/health`: data freshness per market and last job runs

Also produce an **OpenAPI spec** and a short `API.md` so the separate app project (also built with Claude Code) can integrate without reading this codebase.

**Tickers the app needs but we don't track yet:** design (but don't build in v1) a `POST /v1/instruments/request` path that queues a new symbol for the next backfill. This is the path towards "everything listed".

## 9. Non-functional requirements

- $0/month, and document each free limit we rely on and our current usage against it.
- Fast: typical app calls served from the edge cache, target under 200 ms.
- Resilient: one failing source or ticker never kills a job. Retries, partial success and clear logs.
- Observable: `/v1/health` plus a failure notification (e.g. a GitHub Actions failure email or an issue opened automatically).
- Secrets only in GitHub Secrets / Cloudflare secrets, never in code.
- Tests for the parsing, normalisation (GBp, splits, FX conversion) and upsert logic.
- A README with setup steps written for a non-expert: which accounts to create, which keys to paste where.

## 10. How I want you to work

1. **Before writing code:** verify the current free-tier limits and the status of the data sources (yfinance, Stooq, Frankfurter, Supabase, Cloudflare, GitHub Actions). Tell me anything that contradicts this brief.
2. Propose the final architecture, the universe definition (which indices/ETF lists and roughly how many instruments) and a size estimate. **Wait for my OK.**
3. Build in phases, with a working, testable result at each one:
   - P1: repo, schema, instrument universe seed
   - P2: source adapters + backfill to R2/Postgres (start with ~50 tickers, then scale up)
   - P3: daily EOD job + FX
   - P4: intraday job
   - P5: Worker read API + caching + OpenAPI/API.md
   - P6: monitoring, housekeeping, README
4. Ask me whenever a choice costs money, risks hitting a free limit, or can't be undone.

## 11. Open points (defaults chosen; confirm or change)

- **Universe seed (default):** S&P 500 + Nasdaq-100 + STOXX Europe 600 + PSI (Lisbon) + the ~300 most-traded US ETFs + the ~300 most popular UCITS ETFs on Xetra/LSE/Euronext. Total ≈ 2,000–2,500 listings.
- **Dividends and splits:** stored by default (they're free from Yahoo and needed for correct returns).
- **Metadata:** name, ISIN, exchange, currency, and type by default. Sector and ETF expense ratio are deferred.
- **Mobile framework:** undecided. The API is framework-agnostic, so this doesn't block anything.
- **Future phases:** expand towards all listed instruments, then optionally crypto, funds and commodities.
