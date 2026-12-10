-- 0001_init.sql — initial schema for the bumpy price database.
--
-- Design notes (see CLAUDE.md for the binding rules):
--   * Natural key is (composite_figi, mic) — rule 4, as amended 5 Dec 2026. ISIN is a
--     nullable enrichment column because no free source covers the full universe.
--   * instruments.slug is IMMUTABLE once assigned: R2 object paths are built from it.
--   * Postgres holds only the hot slice (rule 8). Full history lives in R2.
--   * Every price row carries source_id (rule 5).
--   * Positivity CHECKs enforce rule 6 at the storage layer, not just in application code.
--   * RLS is enabled on every table; the anon key gets SELECT only. All writes use
--     service_role from GitHub Actions.

begin;

create extension if not exists pgcrypto;

-- Supabase predefines the `anon` role; a bare local Postgres does not. Create it when
-- absent so this migration applies unchanged to a Docker dev database.
do $role$
begin
    if not exists (select 1 from pg_roles where rolname = 'anon') then
        create role anon nologin;
    end if;
end
$role$;

-- ---------------------------------------------------------------------------
-- Reference: data sources (rule 3 — one row per adapter; rule 5 — rows point here)
-- ---------------------------------------------------------------------------
create table sources (
    id                smallint generated always as identity primary key,
    code              text        not null unique,
    name              text        not null,
    kind              text        not null check (kind in ('price', 'fx', 'reference')),
    -- Licensing posture, kept in data so it is impossible to forget. See CLAUDE.md.
    redistribution_ok boolean     not null,
    notes             text,
    added_at          timestamptz not null default now()
);

comment on column sources.redistribution_ok is
    'False for Yahoo and Stooq: their terms forbid redistribution. Accepted risk per BRIEF.md 2.';

insert into sources (code, name, kind, redistribution_ok, notes) values
    ('yahoo',       'Yahoo Finance (yfinance)', 'price',     false,
        'Primary. Pin yfinance>=1.8.0 + curl_cffi>=0.17. Never use .isin — see CLAUDE.md.'),
    ('stooq',       'Stooq',                    'price',     false,
        'Secondary. API key via CAPTCHA; undocumented daily cap. Bulk ZIPs at stooq.com/db/h/.'),
    ('alphavantage','Alpha Vantage',            'price',     false, 'Fallback only: 25/day, 5/min.'),
    ('twelvedata',  'Twelve Data',              'price',     false, 'Fallback only: 800/day, 8/min.'),
    ('frankfurter', 'Frankfurter (ECB et al.)', 'fx',        true,
        'Commercial use permitted. No key, no quota. Self-hostable via Docker.'),
    ('openfigi',    'OpenFIGI',                 'reference', true,
        'Identity resolution. Open standard, free to redistribute. 10 jobs/req, 25 req/min.'),
    ('xetra',       'Deutsche Boerse Xetra',    'reference', true,
        'Authoritative ISIN/MIC reference file for Xetra-listed instruments.'),
    ('wikipedia',   'Wikipedia index lists',    'reference', true,
        'Index constituent tickers only. Carries no ISIN.');

-- ---------------------------------------------------------------------------
-- instruments — the universe
-- ---------------------------------------------------------------------------
create table instruments (
    id               integer generated always as identity primary key,

    -- IMMUTABLE public identifier, '{composite_figi}-{mic}' lowercased.
    -- Used in R2 object paths and in the read API. Never recompute for an existing row.
    slug             text        not null unique,

    -- Natural key (rule 4).
    composite_figi   char(12)    not null,
    mic              char(4)     not null,          -- ISO 10383 *operating* MIC
    figi             char(12),                      -- venue-level FIGI, when known
    share_class_figi char(12),                       -- links cross-listings of one share class
    mic_segment      char(4),                       -- e.g. XNGS where mic = XNAS

    -- Enrichment, never a key. Partial unique index below.
    isin             char(12),

    symbol           text        not null,          -- canonical ticker, e.g. 'AAPL', 'EUNL'
    name             text        not null,
    type             text        not null check (type in ('stock', 'etf')),
    country          char(2),
    currency         char(3)     not null,          -- ISO 4217 native trading currency

    -- rule 7: 'minor' means quoted in a minor unit (GBp, ILA, ZAc). Divide by 100
    -- to reach `currency` BEFORE any FX conversion.
    price_unit       text        not null default 'major'
                         check (price_unit in ('major', 'minor')),

    timezone         text        not null,          -- IANA tz of the exchange
    calendar         text,                          -- exchange_calendars code, e.g. 'XLON'

    -- Provider symbol mapping (rule 4: mapping columns only).
    yahoo_symbol     text,
    stooq_symbol     text,

    first_date       date,                          -- earliest native-currency daily bar
    last_date        date,
    is_active        boolean     not null default true,
    added_at         timestamptz not null default now(),
    updated_at       timestamptz not null default now(),

    constraint instruments_figi_mic_key   unique (composite_figi, mic),
    constraint instruments_symbol_mic_key unique (symbol, mic),
    constraint instruments_isin_fmt check (isin is null or isin ~ '^[A-Z]{2}[A-Z0-9]{9}[0-9]$'),
    constraint instruments_figi_fmt check (composite_figi ~ '^BBG[A-Z0-9]{9}$')
);

-- ISIN is deliberately NOT unique per venue. Measured 5 Dec 2026: four Amundi/BNP ETFs
-- each run two Xetra lines under one ISIN, differing only in trading currency
-- (IE0003XJA0J9 trades as WEBN in EUR and WEBQ in USD, both on XETR), with a distinct
-- compositeFIGI per line. So (isin, mic) is not a key even where ISIN is known — which is
-- the second, independent reason rule 4 keys on FIGI. This index is for lookup only.
create index instruments_isin_idx on instruments (isin) where isin is not null;
create index instruments_share_class_idx
    on instruments (share_class_figi) where share_class_figi is not null;
create index instruments_symbol_upper_idx on instruments (upper(symbol));
create index instruments_active_idx on instruments (id) where is_active;
create index instruments_type_mic_idx on instruments (type, mic);

comment on column instruments.slug is
    'IMMUTABLE. R2 paths are history/{slug}/{currency}.{full,recent}.ndjson.gz';

-- keep updated_at honest without relying on application code
create or replace function touch_updated_at() returns trigger
language plpgsql as $fn$
begin
    new.updated_at := now();
    return new;
end;
$fn$;

create trigger instruments_touch before update on instruments
    for each row execute function touch_updated_at();

-- ---------------------------------------------------------------------------
-- daily_prices — hot slice only (~2 years). Full history is in R2 (rules 8, 9).
-- ---------------------------------------------------------------------------
create table daily_prices (
    instrument_id integer        not null references instruments (id) on delete cascade,
    trade_date    date           not null,          -- exchange-local trade date
    open          numeric(18, 6),
    high          numeric(18, 6),
    low           numeric(18, 6),
    close         numeric(18, 6) not null,
    adj_close     numeric(18, 6),
    volume        bigint,
    source_id     smallint       not null references sources (id),
    ingested_at   timestamptz    not null default now(),

    primary key (instrument_id, trade_date),

    -- rule 6, enforced in storage: never accept zero/negative prices.
    constraint daily_prices_sane check (
        close > 0
        and (open      is null or open      > 0)
        and (high      is null or high      > 0)
        and (low       is null or low       > 0)
        and (adj_close is null or adj_close > 0)
        and (volume    is null or volume   >= 0)
        and (high is null or low is null or high >= low)
    )
);

create index daily_prices_date_idx on daily_prices (trade_date);

-- ---------------------------------------------------------------------------
-- intraday_bars — rolling ~5 trading days, pruned daily
-- ---------------------------------------------------------------------------
create table intraday_bars (
    instrument_id integer        not null references instruments (id) on delete cascade,
    ts            timestamptz    not null,
    open          numeric(18, 6),
    high          numeric(18, 6),
    low           numeric(18, 6),
    close         numeric(18, 6) not null,
    volume        bigint,
    source_id     smallint       not null references sources (id),

    primary key (instrument_id, ts),
    constraint intraday_bars_sane check (close > 0 and (volume is null or volume >= 0))
);

create index intraday_bars_ts_idx on intraday_bars (ts);

-- ---------------------------------------------------------------------------
-- latest_quote — one row per instrument
-- ---------------------------------------------------------------------------
create table latest_quote (
    instrument_id integer        primary key references instruments (id) on delete cascade,
    price         numeric(18, 6) not null check (price > 0),
    prev_close    numeric(18, 6) check (prev_close is null or prev_close > 0),
    change        numeric(18, 6) generated always as (price - prev_close) stored,
    change_pct    numeric(12, 6) generated always as (
                      case when prev_close is not null and prev_close > 0
                           then (price - prev_close) / prev_close * 100 end
                  ) stored,
    as_of         timestamptz    not null,
    market_state  text check (market_state in
                      ('pre', 'open', 'post', 'closed', 'halted', 'unknown')),
    is_stale      boolean        not null default false,
    source_id     smallint       not null references sources (id),
    updated_at    timestamptz    not null default now()
);

create index latest_quote_stale_idx on latest_quote (is_stale) where is_stale;

-- ---------------------------------------------------------------------------
-- FX — Frankfurter publishes EUR-base; crosses are computed, not stored
-- ---------------------------------------------------------------------------
create table fx_daily (
    base      char(3)         not null,
    quote     char(3)         not null,
    rate_date date            not null,
    rate      numeric(20, 10) not null check (rate > 0),
    source_id smallint        not null references sources (id),
    primary key (base, quote, rate_date),
    constraint fx_daily_distinct check (base <> quote)
);

create index fx_daily_date_idx on fx_daily (rate_date);

create table fx_latest (
    base      char(3)         not null,
    quote     char(3)         not null,
    rate      numeric(20, 10) not null check (rate > 0),
    as_of     timestamptz     not null,
    source_id smallint        not null references sources (id),
    primary key (base, quote),
    constraint fx_latest_distinct check (base <> quote)
);

-- ---------------------------------------------------------------------------
-- corporate_actions — splits and dividends
-- ---------------------------------------------------------------------------
create table corporate_actions (
    id            bigint generated always as identity primary key,
    instrument_id integer     not null references instruments (id) on delete cascade,
    kind          text        not null check (kind in ('split', 'dividend')),
    ex_date       date        not null,
    ratio         numeric(18, 8) check (ratio is null or ratio > 0),  -- splits: new/old
    amount        numeric(18, 6) check (amount is null or amount >= 0), -- dividends: per share
    currency      char(3),
    source_id     smallint    not null references sources (id),
    applied_at    timestamptz,                      -- when retroactively applied to history
    ingested_at   timestamptz not null default now(),

    unique (instrument_id, kind, ex_date),
    constraint corporate_actions_payload check (
        (kind = 'split'    and ratio  is not null) or
        (kind = 'dividend' and amount is not null)
    )
);

create index corporate_actions_pending_idx
    on corporate_actions (instrument_id) where applied_at is null;

-- ---------------------------------------------------------------------------
-- data_flags — operationalises rule 6's ">50% day-over-day moves flagged for review"
-- ---------------------------------------------------------------------------
create table data_flags (
    id            bigint generated always as identity primary key,
    instrument_id integer     references instruments (id) on delete cascade,
    trade_date    date,
    kind          text        not null check (kind in
                      ('jump_gt_50pct', 'negative_price', 'zero_price', 'zero_volume',
                       'unit_suspect', 'stale_quote', 'isin_conflict', 'figi_unresolved')),
    detail        jsonb,
    resolved      boolean     not null default false,
    created_at    timestamptz not null default now()
);

create index data_flags_open_idx on data_flags (kind, created_at desc) where not resolved;

-- ---------------------------------------------------------------------------
-- job_runs — rule 12: an entry every time, success or failure
-- ---------------------------------------------------------------------------
create table job_runs (
    id             bigint generated always as identity primary key,
    job            text        not null,
    started_at     timestamptz not null default now(),
    finished_at    timestamptz,
    status         text        not null default 'running'
                       check (status in ('running', 'ok', 'partial', 'failed')),
    items_ok       integer     not null default 0,
    items_failed   integer     not null default 0,
    rows_written   bigint      not null default 0,
    notes          jsonb,
    github_run_url text
);

create index job_runs_job_started_idx on job_runs (job, started_at desc);

-- ---------------------------------------------------------------------------
-- Row-level security.
-- Supabase exposes `public` to the anon key, so RLS is mandatory, not optional.
-- service_role bypasses RLS entirely; that is what GitHub Actions uses to write.
-- ---------------------------------------------------------------------------
alter table sources           enable row level security;
alter table instruments       enable row level security;
alter table daily_prices      enable row level security;
alter table intraday_bars     enable row level security;
alter table latest_quote      enable row level security;
alter table fx_daily          enable row level security;
alter table fx_latest         enable row level security;
alter table corporate_actions enable row level security;
alter table job_runs          enable row level security;
alter table data_flags        enable row level security;

-- Public-readable tables (the read API uses the anon key).
create policy anon_read on sources           for select to anon using (true);
create policy anon_read on instruments       for select to anon using (is_active);
create policy anon_read on daily_prices      for select to anon using (true);
create policy anon_read on intraday_bars     for select to anon using (true);
create policy anon_read on latest_quote      for select to anon using (true);
create policy anon_read on fx_daily          for select to anon using (true);
create policy anon_read on fx_latest         for select to anon using (true);
create policy anon_read on corporate_actions for select to anon using (true);

-- job_runs powers /v1/health, so it is readable; data_flags is internal (no policy = deny).
create policy anon_read on job_runs for select to anon using (true);

commit;
