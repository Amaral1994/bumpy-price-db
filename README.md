# bumpy-price-db

A free market-price database and read API feeding an investment-tracking mobile app.
Stocks and ETFs on US and European exchanges, in their native trading currency, with as
much daily history as the sources will give, plus FX rates so the app can convert.

**It runs at $0/month.** Not "cheap" — zero. Everything below sits inside a free tier, and
the design is shaped by those limits more than by anything else.

**Live API:** <https://bumpy-price-api.pages.dev> · start at
[`/v1/health`](https://bumpy-price-api.pages.dev/v1/health)

---

## How it works, in one picture

```
    GitHub Actions  (free on public repos — the scheduler and all the compute)
    ├── backfill    manual, resumable: years of history per instrument
    ├── eod         nightly: yesterday's closes
    ├── intraday    every 30 min during market hours
    └── housekeeping nightly: back up metadata, prune what grows forever
             │
             ├──────────────► Cloudflare R2  ── all history, as gzipped text
             │                                  (the system of record)
             └──────────────► Supabase Postgres ── only the recent slice
                                                   (2 years daily, 5 days intraday)
                      │
    Cloudflare Pages Function  ── the public read API ──►  mobile app
```

Three ideas explain most of the code:

1. **History lives in files, not in the database.** Supabase's free tier allows 500 MB of
   storage but only **5 GB of egress a month** — reads, not size, are the real ceiling.
   Serving decades of prices from Postgres would exhaust it in days. So history is written
   to R2 as compressed files and streamed straight to clients, and Postgres keeps only
   what a "what's it worth today" screen needs.

2. **The API barely does any work.** A free Cloudflare function gets **10 ms of CPU** per
   request and that number cannot be raised. So `/v1/history` does not read, parse, or
   re-encode anything — it opens two files in R2 and passes the bytes through untouched.
   This is also why the format is gzipped text rather than Parquet: parsing would not fit.

3. **Nothing is trusted to be correct.** Free price sources are wrong in specific,
   documented ways — negative values, prices off by a factor of 100, symbols that vanish
   from a batch and reappear on retry. Every one that has actually been observed is
   written down in `CLAUDE.md` under "Known gotchas", with the measurement that found it.

---

## Where to look

| If you want to… | Read |
|---|---|
| Use the API | [`docs/API.md`](docs/API.md) — every endpoint, with examples |
| Set it up from scratch | [`docs/SETUP.md`](docs/SETUP.md) — accounts, keys, first run |
| Understand a decision | [`CLAUDE.md`](CLAUDE.md) — rules, budget ledger, gotchas |
| Know what was asked for | [`BRIEF.md`](BRIEF.md) — the original requirements |
| Know what's in the universe | [`seed/README.md`](seed/README.md) — and what's missing |

`CLAUDE.md` is the one to read if you only read one. It holds the free-tier budget with
measured usage, and the list of things that have gone wrong and why.

---

## Running it yourself

You need a Supabase project, a Cloudflare R2 bucket, and a GitHub repo. All free.
[`docs/SETUP.md`](docs/SETUP.md) walks through it step by step, including where each key
is found. The short version:

```bash
python3 -m venv .venv && .venv/bin/python -m pip install -r requirements-dev.txt
cp .env.example .env            # fill in — this file is gitignored and must stay that way
.venv/bin/python -m pytest      # 184 tests, no network, no credentials
```

Then, once the eight secrets are in GitHub:

| Order | Workflow | What it does |
|---|---|---|
| 1 | **Verify credentials** | proves all eight secrets work from a runner |
| 2 | **Apply migrations** | creates the schema (dry-run by default) |
| 3 | **Backfill** | downloads history into R2 — 50 instruments at a time, resumable |
| 4 | **Load hot slice** | copies the recent slice from R2 into Postgres |

After that `eod`, `intraday`, `housekeeping` and `monitor` run on their own schedules.
Run them from the repo's **Actions** tab; nothing needs to run on your own machine.

### Checking it's healthy

```bash
curl -s https://bumpy-price-api.pages.dev/v1/health | python3 -m json.tool
```

`status: ok` means every market has printed recently and no job has failed. If anything
is wrong, the `monitor` workflow opens a GitHub issue — so a broken cron shows up as a
notification rather than as silence.

---

## A note on the data

Prices come from Yahoo Finance and Stooq, whose terms do not permit redistribution.
`BRIEF.md` §2 accepts that risk for a hobby project; it would not be acceptable for a
product. Every price row records which source it came from, and every source sits behind
the same small adapter interface, so a licensed provider can be dropped in without
changing the schema or the API.

Instruments are keyed by **FIGI**, not ISIN — ISIN reference data is itself licensed and
has no free bulk source, and FIGI is an open standard that can be redistributed. The
reasoning, and the measurements behind it, are in `CLAUDE.md` rule 4.

---

## Layout

```
db/migrations/      Postgres schema, applied in order and tracked
seed/               universe.csv (committed) + unresolved.csv audit trail
src/pricedb/
  sources/          one adapter per provider — no provider call lives outside these
  universe/         seed builder: index lists, OpenFIGI identity, Xetra reference data
  storage/          R2 and local object stores behind one interface
  backfill.py       history → R2, resumable
  eod.py            nightly close update
  intraday.py       30-minute bars during market hours
  loaddb.py         R2 → Postgres hot slice
  housekeeping.py   metadata backup + pruning
api/
  functions/v1/     the read API, one file per endpoint
  lib/              caching, Supabase access, symbol resolution
scripts/            credential checks, migration runner, cache smoke test
tests/
```

## Licence

Code is MIT. The price data is not ours to licence — see the note above.
