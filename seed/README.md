# Instrument universe seed

`universe.csv` is generated, but **committed** — the repo is the record of what the
universe is, and a rebuild depends on upstream pages that change. Rebuild with:

```bash
PYTHONPATH=src python -m pricedb.universe.build --us-etfs 300 --ucits-etfs 300
```

A cold build takes ~25 min (the ETF liquidity pass dominates). Everything upstream is
cached in `.cache/`, so re-runs are fast and cost no upstream requests.

## What is in it: 1,648 listings

| | stocks | ETFs | total |
|---|---|---|---|
| | 1,086 | 562 | **1,648** |

| Source list | In seed | Dropped |
|---|---|---|
| S&P 500 + Nasdaq-100 proxy | 504 | 13 |
| Most-traded US ETFs | 298 | 2 |
| Most-traded UCITS ETFs (Xetra) | 262 | 38 |
| FTSE 250 | 160 | 90 |
| FTSE 100 | 86 | 14 |
| MDAX | 44 | 3 |
| FTSE MIB | 40 | 0 |
| CAC 40 | 39 | 0 |
| DAX | 37 | 3 |
| IBEX 35 | 35 | 0 |
| SMIM | 24 | 0 |
| AEX | 23 | 1 |
| OMX Helsinki 25 | 23 | 2 |
| SMI | 20 | 0 |
| PSI | 17 | 1 |
| OMX Copenhagen 25 | 17 | 0 |
| BEL 20 | 11 | 10 |
| OMX Stockholm 30 | 8 | 22 |

`unresolved.csv` records every dropped candidate and why. Nothing is ever guessed at: a
row without a resolved identity does not enter the universe.

## Provenance

| Field | Source | Notes |
|---|---|---|
| `composite_figi`, `figi`, `share_class_figi` | OpenFIGI | the natural key (rule 4) |
| `type` | OpenFIGI `securityType` | `ETP` → etf; `Common Stock`/`REIT` → stock |
| `name` | index list, else OpenFIGI | |
| `isin` | Xetra reference file | **262/1,648 only** — see below |
| `currency` | Xetra file where known, else MIC default | |
| `mic` | the ticker's venue suffix, else the index's home exchange | |
| `symbol` | index constituent lists | venue suffix stripped |
| `yahoo_symbol`, `stooq_symbol` | derived from `(symbol, mic)` | mapping columns, never keys |
| `timezone`, `country`, `calendar`, `price_unit` | `pricedb.universe.mics` | |

Index membership comes from Wikipedia, which carries **no ISIN on any constituent table**.

## Known gaps, and why

- **ISIN covers 262 of 1,648 rows (the Xetra ETFs).** No free source covers the rest:
  Euronext's instrument endpoint is behind antibot protection, LSE and SIX publish no free
  bulk file, and US ISIN requires licensed CUSIP data. This is why rule 4 keys on FIGI.
  `isin` is a nullable enrichment column and nothing depends on it.
- **No STOXX Europe 600.** Its membership is not published on Wikipedia. National
  blue-chip plus mid-cap indices stand in, which is also why each European row has an
  unambiguous venue.
- **OMX Stockholm 30 resolves only 8 of 30.** Swedish tickers carry a share class
  (`ERIC B`, `VOLV B`) that OpenFIGI expects in a different form. Fixable; not yet fixed.
- **BEL 20 resolves 11 of 21.** Its Wikipedia table includes delisted names (Ablynx,
  Befimmo) and foreign listings (ING, Engie). OpenFIGI correctly rejects them.
- **ATX and ISEQ 20 contribute nothing** — neither Wikipedia page has a constituent table.
- **Nasdaq-100 is a proxy**: the 100 largest Nasdaq listings by market cap, because the
  Wikipedia article no longer carries a constituents table. The index is the 100 largest
  non-financial Nasdaq names, so overlap is near-total.
- **Cross-listings are not seeded.** 20 share classes appear on more than one venue
  (40 rows) as a by-product. Deliberate expansion across Xetra/LSE/Euronext is deferred;
  `share_class_figi` makes it derivable without re-deriving any identity.
- **95 UK investment trusts excluded** (`Closed-End Fund`), along with 7 ADRs, 5
  preference shares and 2 certificate lines. BRIEF.md §2 excludes funds. To admit
  investment trusts, add `"Closed-End Fund"` to `STOCK_TYPES` in `pricedb.universe.figi`.
- **`currency` and `price_unit` are unverified outside Xetra.** They come from the venue
  default, and 246 LSE rows are marked `minor` (pence) on that basis. Rule 7 makes this
  dangerous: a wrong unit is a 100x error in every converted variant. P2 must reconcile
  both against the price source and raise a `unit_suspect` flag on disagreement.
- **Ticker+MIC resolution is not infallible.** `EDV` on XLON resolved to a closed-end
  fund rather than Endeavour Mining. It was excluded by the type filter, but the class of
  error is real: a wrong ticker can resolve to a valid, wrong instrument.
