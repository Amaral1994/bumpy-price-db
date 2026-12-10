# bumpy-price-db

A free market-price database and read API feeding an investment-tracking mobile app.
Stocks and ETFs on US and European exchanges, in their native trading currency, with
maximum available daily history and FX rates for conversion. Runs at $0/month.

- **`BRIEF.md`** — the requirements.
- **`CLAUDE.md`** — the rules, the free-tier budget ledger, and phase progress. It wins
  where it conflicts with the brief; it carries the corrections found during research.
- **`seed/README.md`** — what is in the instrument universe and what is missing.

A full setup guide for a non-expert lands in P6. What exists today:

## Layout

```
db/migrations/      Postgres schema
seed/               universe.csv (committed) + unresolved.csv audit trail
src/pricedb/
  identifiers.py    ISIN / FIGI validation
  universe/         seed builder: index lists, OpenFIGI identity, Xetra reference data
scripts/            migration runner, pages.dev cache smoke test
infra/              Cloudflare Pages Function for the cache smoke test
tests/
```

## Local setup

```bash
python3 -m venv .venv && .venv/bin/python -m pip install -r requirements-dev.txt
cp .env.example .env     # fill in; never commit it
.venv/bin/python -m pytest
```

## Applying the schema

```bash
DATABASE_URL=postgresql://... python scripts/apply_migrations.py --dry-run
```

Drop `--dry-run` to apply. Each migration runs once, in its own transaction, tracked in
`schema_migrations`. Editing an applied migration is refused — add a new one.

## Rebuilding the universe

```bash
PYTHONPATH=src python -m pricedb.universe.build --us-etfs 300 --ucits-etfs 300
```
