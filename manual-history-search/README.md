# Manually imported history

One CSV per instrument, named `{symbol}.csv`, for series that **no source we can reach
serves**. These are read by `pricedb.sources.csvfile.CsvSource` and written to R2 by the
ordinary backfill, so an imported series is normalised, validated, FX-converted and
recorded with `source = manual_csv` exactly like any other (rules 3 and 5).

```bash
python -m pricedb.backfill --slug <slug> --csv-dir manual-history-search --store r2 --no-resume
```

A file here is **not refreshed** by the EOD or intraday jobs. These instruments are
delisted: there is nothing to refresh.

## Format

Any CSV with a date column and a close column. `Open`, `High`, `Low` and `Volume` are
used when present. A Google Sheets `GOOGLEFINANCE(..., "all", ...)` export works as
downloaded.

**Dates are inferred, never assumed.** A spreadsheet export carries the exporting
machine's locale, so `02/01/2020` is 2 January in Lisbon and 1 February in New York. The
parser tries both orderings and keeps the one that lands every row on a weekday; if both
work, it refuses the file rather than guessing. Re-export with ISO-8601 dates to remove
the question. Day-of-week is the only signal available, so a file with very few rows may
legitimately be refused as ambiguous.

There is no adjusted close in these exports, so `adj_close` is written **null** rather
than copied from `close` — copying it would assert a dividend adjustment nobody made.
Every imported instrument therefore carries a `no_adj_close` flag, which is accurate.

## Provenance

| File | Source | Retrieved | Verified against |
|---|---|---|---|
| `IRDM.csv` | Google Sheets `GOOGLEFINANCE("NASDAQ:IRDM", "all", …)` | 2026-12-26 | Yahoo's surviving monthly series — 85 month-end closes, **exact to the cent** |

### Why IRDM is here

Iridium Communications delisted on 2026-12-16. Yahoo still answers `range=max` for the
ticker, but with `dataGranularity: "1mo"` — 226 monthly bars dressed as a price series,
where `interval=1d` returns one row. Writing those into a daily series would have
produced a chart with years of plausible, silently wrong daily closes. OpenFIGI has
withdrawn the Nasdaq composite FIGI, so the row keys on its **share class** instead
(`bbg001t21jt7-xnas`); see migration `0009`.

Iridium never split, so split-adjusted and unadjusted closes are the same number and the
adjustment basis is unambiguous — which is why this import could be verified at all.

### Licensing

`sources.redistribution_ok` is **false** for `manual_csv`. An import is only ever as
redistributable as wherever the file came from, and this one came from Google Finance,
whose terms do not grant redistribution. That is the same accepted risk `BRIEF.md` §2
already takes for Yahoo and it is recorded here so nobody has to rediscover it. Note the
repository is public, so a file committed here is itself published.
