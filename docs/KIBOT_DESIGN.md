# Kibot as a fallback source — design proposal

Status: **built and run.** `pricedb.sources.kibot` + `pricedb.archive`, 58 tests, and
`ASTR` archived privately on 26 Dec 2026 (934 unadjusted / 934 split-adjusted / 765 fully
adjusted rows, 2020-10-06 to 2024-07-17, 42 KB). `CBSX` returns `404 Symbol Not Found`
from Kibot, so it remains unaddable from any source. Sections corrected against the live
run are marked **measured**. Written 26 Dec 2026 from
`KIBOT_HANDOVER.md` (verified against the live API that day) plus `kibot_test.py` and
`astr_chart.py`. Everything the handover established is taken as given and not
re-derived.

This document exists because the handover was written as if for a greenfield database,
and this repo is not greenfield. It reconciles the two, and it names one licence problem
and one licence *relief* that the handover did not connect.

---

## 1. What Kibot changes, and what it does not

Kibot is the first source checked that **keeps delisted history** and serves a **genuine
unadjusted series**. Both matter here:

- `ASTR` is an open item in `CLAUDE.md` — 765 adjusted / 934 unadjusted rows, ending
  2024-07-17, its real last trading day.
- `close` in this database is **split-adjusted**, and `CLAUDE.md` records the consequence
  as a correctness bug: when a new split lands, the provider rewrites all past rows while
  EOD rewrites only the fetched window, so the series splices two scales. A stable
  unadjusted base is the thing that makes that detectable rather than merely flagged.
- `action=adjustments` is blocked on guest, but splits derive **exactly** from the
  adjusted/unadjusted ratio. That is an *independent* check on the 2,235 Yahoo splits
  already stored.

What Kibot does **not** change:

- **US only.** 819 of 1,690 instruments (ARCX 298, XNYS 347, XNAS 174) are in scope.
  The other 871 — Xetra, London, Euronext, SIX, the Nordics — are untouched, so Kibot
  cannot become *the* source, only a second one for half the universe.
- **Paid tiers may add nothing.** Guest already returns full daily depth. A subscription
  buys *permission to pull many symbols*, not more data (handover §8).

---

## 2. The licence, which decides the shape of everything below

`CLAUDE.md` already records the general finding: **paying a data provider does not buy
redistribution**, and no provider checked permits a public unauthenticated API at any
tier. Kibot is the same shape, and its wording is unusually specific:

> the price data itself may not be sent to visitors or app users

…with tables, series and downloadable price lists excluded, and charts-as-pictures
allowed. That is a precise description of what `/v1/history` does. **A paid subscription
does not fix it** — the subscription clause and the redistribution clause are separate,
and only the first is about bulk pulls.

Two things follow that the handover did not join up.

### 2.1 The relief: the gap-fill use needs no subscription

The handover calls the paid subscription "a hard gate on the project". It is a hard gate
on *ingesting a universe*. Kibot's own access page allows "a script pulling a few symbols
on a schedule" and excludes only "pulling many symbols, even once". **A delisted gap-fill
is a few symbols** — `ASTR` is one, `ASTR` + `CBSX` is two. That sits inside the guest
licence as the licence itself describes it, and needs no purchase.

So the gate binds on option B below and not on option C, which is the option that matches
what was actually asked for.

### 2.2 The escalation: a paid account is identifiable

`BRIEF.md` §2 already accepts redistribution risk for Yahoo and Stooq. Kibot is not the
same risk wearing a different name, and the difference should be decided deliberately:

| | Yahoo / Stooq | Kibot (paid) |
|---|---|---|
| Relationship | none; anonymous scraping of a public endpoint | a contract, signed and paid |
| Who you are to them | an IP | a named customer with a card on file |
| The prohibition | general ToS boilerplate | a specific written clause, quoted above |
| Scope limit | none stated | **two computers** |

Breaching a term you agreed to by name is a different category from scraping a public
endpoint, and it is worth saying out loud before a card goes on file.

### 2.3 The two-computer scope rules out CI

> Scope is two computers. A production server plus a dev laptop is already both.

GitHub Actions runners are ephemeral and a different machine every run. **Kibot pulls
should therefore not run in Actions at all** — they run locally on a licensed machine and
push the result. That is not a detail: it means Kibot ingestion cannot be scheduled the
way `eod.yml` is, which makes it a poor fit for a maintained universe and a good fit for
one-off gap-fills. It reinforces option C below on mechanical grounds, independent of the
licence argument.

### 2.4 One clause that is better than every paid option researched

> Data already downloaded is yours to keep permanently, including after a subscription
> lapses. There is no delete-on-termination clause.

`CLAUDE.md` records that Tiingo, Intrinio and Sharadar all require deletion on
cancellation, and that Sharadar's keep-rights vest only after twelve paid months. Kibot
has no such clause. **Kibot is the best retention terms found so far.** It solves the
problem that killed the other paid options and does not solve the one that killed them
all. Worth recording so it is not re-derived.

---

## 3. Three postures — pick one before any code

| | What Kibot is used for | Licence | Fixes ASTR? | Needs paid? |
|---|---|---|---|---|
| **A. Private only** | validation, split cross-check, unadjusted base. Never served. | clean — internal use is allowed outright | no | no |
| **B. Full peer source** | a second adapter for all 819 US instruments, served | breach, at universe scale | yes | **yes** |
| **C. Delisted gap-fill only** ← recommended | only series no other source has; those are served | breach, but of a handful of dead tickers | yes | no (§2.1) |

**Recommendation: C**, with A's cross-check run alongside it for free.

C is what was actually asked for — a fallback for when the existing sources fail, not a
replacement. It is also the smallest exposure: a few hundred rows of a ticker that stopped
trading in 2024, versus 819 live instruments. And per §2.1 it needs no purchase, so the
decision is reversible at no cost.

A is strictly licence-clean and is worth doing **whatever is chosen**: we hold both Yahoo
and Kibot series for 819 instruments, and comparing them is internal analysis. Agreement
to the cent across that overlap would independently verify a large part of the database —
the same class of check that made the IRDM import safe (85 month-ends, exactly to the
cent). This is the highest-value licence-clean thing Kibot offers and it is available today
on guest, a few symbols at a time.

---

## 4. Schema

**No new tables.** The handover proposes `symbols` / `prices` / `splits` / `fetch_log`;
this repo already has all four under different names, and building the proposed set would
stand up a second, symbol-keyed database beside the existing FIGI-keyed one — against
rule 4 (`(compositeFIGI, MIC)` is the key; provider symbols are mapping columns only) and
rule 8 (R2 is the system of record; Postgres holds the hot slice).

| Handover table | Already exists as | Note |
|---|---|---|
| `symbols(symbol PK, …)` | `instruments` (slug PK) | add `kibot_symbol` as a **mapping column** in `seed/universe.csv`, beside `yahoo_symbol` / `stooq_symbol` |
| `prices(symbol, date, variant, …)` | R2 `history/{slug}/{cur}.{full,recent}.ndjson.z` + `daily_prices` 2y slice | rules 8–9 |
| `splits(symbol, effective_date, factor, derived_from)` | `corporate_actions` | Kibot-derived rows carry `source='kibot'` |
| `fetch_log(…)` | `job_runs` (jsonb notes) + `data_flags` | the handover's "log the first ~100 chars of every body" goes in `job_runs.notes` |

The total schema change is therefore:

1. One `sources` row — `('kibot', 'Kibot', 'price', false, …)`, `redistribution_ok` **false**,
   with the §2 reasoning in `notes`. Licensing posture stays in data where it cannot be
   forgotten, as with `manual_csv` in 0009.
2. One seed column, `kibot_symbol`. Blank for the 871 non-US rows. Per the `YAHOO_OVERRIDES`
   gotcha, any override lives in `universe/mics.py`, never hand-edited into the CSV.
3. One `HISTORY_FLOOR` entry per imported predecessor entity — see §6.

### 4.1 The one genuinely new store: a private landing zone

The existing R2 layout has no slot for a third price variant — each object is one currency,
with split-adjusted in element 4 and fully-adjusted in element 5. Kibot's **unadjusted**
series is the source of truth per the handover, and it has nowhere to go.

Proposal: a **separate R2 bucket**, `bumpy-kibot-raw`, laid out as

```
kibot/{symbol}/{variant}.ndjson.gz     variant ∈ {unadjusted, split, adjusted}
kibot/{symbol}/meta.json               rows per variant, first/last date, fetched_at,
                                       response-body prefixes, derived splits
```

A **separate bucket, not a prefix**, on purpose: the Pages Function's `HISTORY` binding
grants a whole bucket, so a `private/` prefix in the existing bucket would be one code
change away from being served. A bucket with no Pages binding is a structural guarantee
rather than a convention — which is the right strength of guarantee for the only data here
that is contractually forbidden to serve. Buckets are free; storage is account-wide and
currently at 610 MB of 10 GB.

Under posture C, a served instrument *also* goes through the normal path — `backfill_one`
writes the usual R2 variants and `loaddb` fills the hot slice — so the raw bucket is an
archive and an audit trail, not a second serving path.

---

## 5. The adapter

`src/pricedb/sources/kibot.py`, implementing `PriceSource` (rule 3). No provider call
outside it.

```python
class KibotSource:
    code = "kibot"
    symbol_column = "kibot_symbol"
```

### 5.1 Requests per symbol: three, and why

To store a row in this database's existing format we need split-adjusted as `close` and
fully-adjusted as `adj_close` (`CLAUDE.md`: "There is no raw close. `close` is
split-adjusted; `adj_close` adds dividends"). To hold a stable source of truth we need
unadjusted. That is all three variants:

| Request | Maps to |
|---|---|
| `&splitadjusted=1` | `DailyBar.close` |
| *(no flag — fully adjusted)* | `DailyBar.adj_close` |
| `&unadjusted=1` | source of truth in the raw bucket; **`DailyBar.volume`** |

Volume comes from the unadjusted series because the adjusted feed divides pre-split volume
by the split ratio (handover trap 1).

**The three are not reducible to one.** Rebuilding split-adjusted from unadjusted × derived
splits looks tempting and is wrong: handover trap 4 measured ASTR's 2021-07-01 close at
192.303 where 15× unadjusted gives 193.50. So the ratio is used **only as a split detector**,
never as a reconstruction rule, and each variant is stored as fetched.

At 2 s between requests that is ~6 s per symbol — 18 s for ASTR + CBSX, ~2.5 h for the
819 US instruments.

### 5.2 Joining the variants

On **date, never row index** (handover trap 2). Row counts legitimately differ, and the
difference is informative — see §6. Dates present in one variant and absent from the other
are expected; the join is a full outer join keyed on date, and a row missing its
split-adjusted close is dropped under rule 6 rather than back-filled.

### 5.3 Protocol methods

| Method | Behaviour |
|---|---|
| `get_daily_history` | the three-variant pull above, joined on date |
| `get_corporate_actions` | splits derived by the ratio method, in two stages — see below. Dividends are *approximable* from `adjusted/splitadjusted` but that is unverified; splits only |
| `get_source_currency` | `SourceCurrency("USD", "major")` — Kibot is US-only, so rule 7 reconciliation is trivial but still a real cross-check against the seed |
| `get_daily_bars` | `&period=N` with no `startdate`, 5–10 day overlap, upsert. Only needed under posture B |
| `get_intraday_bars`, `get_quotes` | `raise SourceError` — intraday is not available on guest |

### 5.3a Split derivation needed two corrections, then a third — **measured**

The handover's reference snippet pairs the **fully adjusted** variant with unadjusted and
tests `prev > 1.05 and now < 1.05`. Three things are wrong with that as a general rule, and
only the first two were visible before running it:

1. **It folds dividends into the ratio.** The ratio was exactly `15.0000` for ASTR only
   because Astra never paid one. The **split-only** variant is what makes this exact, and
   it costs nothing because `get_daily_history` fetches it anyway.
2. **It only finds reverse splits.** The test assumes the ratio falls *to* 1.0 from above.
   True for ASTR (15 → 1); backwards for a forward split — AAPL's 4-for-1 makes the ratio
   *rise*, 0.25 → 1.0. Any change in level is a split, in either direction.
3. **A point-to-point comparison invents splits.** Fixing 1 and 2 and running it reported
   **five splits for ASTR, of which one is real.** The ratio is exactly `15.00000` on every
   session but two per year, where it reads `14.46714`: on 2021-11-26, split-adjusted closes
   162.9 against unadjusted 11.26, where 15× would be 168.9 — then it returns to 15.0 the
   next session. Those dates are the half sessions after US Thanksgiving, and this is
   handover trap 4 ("OHLC and close can disagree slightly between variants") surfacing as
   **fake corporate actions**.

So detection is two-stage, and both stages are necessary:

* **the point-to-point change locates the boundary**, exactly. A median window alone cannot:
  centred four sessions before a split it already sees a post-split majority and dates the
  split four sessions early, which is what it did to two 2-for-1s in testing;
* **medians either side confirm a change of level**, which is what a split is. A single
  session that disagrees and reverts does not move either median, so the four phantoms drop
  out while the real 1-for-15 survives.

The cost is that two splits within five sessions of each other read as one. No issuer does
that, and the alternative is inventing splits. The disagreeing sessions are **counted and
reported** rather than corrected — the archive stores what was served, and a reader should
know how often the variants fail to reconcile.

### 5.4 Error handling — the handover's rules, as code

- **Never branch on HTTP status.** `is_error(body)`: leading three characters are digits
  and not `2xx`. A data row always begins `MM/DD/YYYY`, so the slash at index 2 keeps real
  data out of this test.
- **An empty body is its own case** — neither an error nor data. It is the silent failure
  the body-prefix log exists to catch, and it must not be mistaken for "no rows".
- **No session.** Credentials go on every request (handover §2, recommended for a batch
  ingester). If `action=login` is ever used, `200` and `407` are both success.
- Error mapping: `404`/`402`/`400` → `SourceError` (skip the symbol, rule 12).
  `401`/`403`/`429` → `TemporarySourceError` with backoff 1, 2, 4, 8 s.
- Serial, 1–2 s pause. **Not** five parallel connections just because the limit allows it.
- Checkpointing is already free: `backfill.completed_slugs` derives the resume set from R2
  manifests, which is what made resume work in CI at all.

---

## 6. ASTR specifically — two blockers before any ingest

### 6.1 It has no key — measured 26 Dec 2026, and this is decisive

Checked against OpenFIGI directly. **ASTR has no composite FIGI and no share-class FIGI**,
so 0009's escape hatch does not reach it:

| Query | Result |
|---|---|
| `TICKER ASTR` + `exchCode US` | *No identifier found* |
| `TICKER ASTR` + `micCode XNAS` / `XNGS` | *No identifier found* |
| `BASE_TICKER ASTR` + `Common Stock` | 28 rows, **not one of them Astra Space** |
| search `"Astra Space"` + `exchCode US` | 100 rows, **all Equity Options**, every `shareClassFIGI` null |
| search `"Astra Space"` (unfiltered) | two EURO MTN debt lines, `shareClassFIGI` null |
| search `"Holicity"` (the SPAC predecessor) | **0 rows** |
| `TICKER CBSX` + `exchCode US` | *No identifier found* |
| Kibot `action=history&symbol=CBSX` | **`404 Symbol Not Found`** (measured) |

`IRDM` was rescuable because the **share class survived** a delisting (`BBG001T21JT7`), and
0009 keys the slug on that. For ASTR there is no share class to key on: the only surviving
Astra Space identities are debt and equity options, and none of them carries one. 0009's own
check — that one FIGI or the other sits behind every immutable slug — therefore fails.

**So the blocker for ASTR was never only the data.** It is a two-part problem — identity and
prices — and Kibot supplies only the second. `CLAUDE.md` records the first half already
(*No identifier found* by ticker and by ISIN); what is new is that the **share-class
fallback is gone too**, which is what made IRDM work and what 0009 was built for. CBSX is
the same.

Three ways forward, and the choice is not the adapter's to make:

1. **Private bucket only** (§4.1). The series is fetched, archived and never served, so no
   slug and no schema change are needed. Available today, costs nothing, preserves the data,
   and keeps every other option open. **Recommended as the immediate step.**
2. **Widen rule 4 again** — a third `identity_kind` for a listing with no FIGI at all, keyed
   on `(ticker, MIC)` plus a delisting date. This is a real widening and wants its own
   decision: `slug` is immutable and an R2 object path, and §6.1a below shows precisely how
   little a bare ticker is worth as a key.
3. **Leave ASTR unaddable**, as it is now.

Option 1 is what was built and run. **CBSX gains nothing from Kibot either way**: it 404s
there as well, so it has no identity *and* no prices, and nothing short of a licensed
history export the user already holds will change that.

#### 6.1a A fourth sighting of "first match wins"

Worth recording because the pattern keeps recurring under new names. Bare `TICKER ASTR` and
`BASE_TICKER ASTR` both return confident, well-formed `Common Stock` rows — for **five
unrelated companies on five continents**:

```
BBG000BMW7L4  ASTRA ENTERPRISE PCL          (Thailand)   <- data[0]
BBG000CNNK69  ASTRAZENECA PHARMA INDIA LTD  (India)
BBG0029H3T01  ASTRAEA SA                    (Malta)
BBG010LL6Y70  ASTRA EXPLORATION INC         (Canada)
BBG01JRXN2X9  ASTRA GROUP PJSC              (Russia)
```

`data[0]` is a Thai company. Resolving ASTR without a MIC would have stored Bangkok prices
under a slug claiming Astra Space — the `BA` → Boeing shape exactly, after `yfinance.isin`,
OpenFIGI `micCode`, and our own `/v1/quotes`.

**The existing guardrail held**: `figi.resolve` requires a MIC, and with `micCode: XNAS` the
answer is *No identifier found* rather than a guess, which is the correct refusal. This is
evidence the "always require a MIC; never infer one" rule is load-bearing, not a nicety.

Note also that mapping and search disagree about scope: `exchCode: US` returns nothing from
`/v3/mapping` but 100 option rows from `/v3/search`. An absence from one is not an absence.

### 6.2 It is another SPAC — and the shell is **not** excluded for free — **measured**

The handover reports 934 unadjusted rows against 765 adjusted, "because the unadjusted
series includes the pre-merger SPAC shell while the adjusted series starts at the merger".
A first version of this design read that as *the split-adjusted series starts at the
merger*, and so claimed the shell was excluded for free by driving the join off that
variant. **That is wrong.** Measured 26 Dec 2026:

| variant | rows | first date |
|---|---|---|
| `unadjusted` | 934 | 2020-10-06 |
| `split` | **934** | **2020-10-06** |
| `adjusted` | 765 | 2021-07-01 |

It is the **fully adjusted** variant that begins at the merger. The shell is present in
both of the others, at 15× the cash-trust price — a flat **$150.00** — and the only thing
missing across those 169 rows is `adj_close`.

So a served Kibot instrument still needs a `HISTORY_FLOOR` entry, exactly as `IRDM` does.
Storing a cash trust under the operating company's identity is the venue mistake in
another dress, and this is the second time the shape has come up:

```python
HISTORY_FLOOR = {
    ...
    "<astr-slug>": date(2021, 7, 1),   # ASTR  Holicity Inc before this
}
```

Nothing applies that today, because posture C archives ASTR rather than serving it and the
archive stores the series as served. `pricedb.archive` instead **reports which variant is
short and by how much**, comparing every variant against the longest rather than assuming
which one that is — the assumption is precisely what went wrong here. The live run says:

```
adjusted is 169 row(s) shorter than unadjusted and starts 2021-07-01 against 2020-10-06;
check for a predecessor entity before trusting the deep end -- a served instrument would
need a HISTORY_FLOOR entry
```

**The general lesson, which is the same one `CLAUDE.md` already records twice:** a row
count, a first date or an index is evidence about the *shape* of a series, never about its
*content*. "`max(frame.index)` is not evidence that a close exists" and "`chart` returning
bars is not evidence of daily bars" are the same sentence about different fields. Here it
was "the short variant is the split-adjusted one", believed from prose rather than checked,
and it would have shipped 169 flat rows of a cash trust as Astra Space prices.

## 7. Validation on every Kibot ingest

`normalise.validate_series` already enforces rule 6, so these are the Kibot-specific
additions:

1. **Ratio sanity.** The adjusted/unadjusted ratio must be non-increasing and end at
   `1.0`. A rising ratio, or one below 1.0, means the variants were mismatched — most
   likely joined wrongly.
2. **Split agreement.** Derived splits must match `corporate_actions` where Yahoo also has
   the instrument. A disagreement is a finding either way.
3. **Variant row-count delta**, reported rather than silently tolerated — §6.2 is why.
4. **Close-vs-close tolerance, never equality** (handover trap 4). Assert on open/high/low,
   or on close with a tolerance; do not build an equality assertion across variants.
5. **First row vs known first trading day**, where one is known — Kibot returned the exact
   first trading day for all four tickers tested.
6. The handover's own checks — duplicate dates, ascending order, zero/negative OHLC, zero
   volume, largest calendar gap — are in `kibot_test.py` and overlap `validate_series`.
   The genuine 7-day 2001-09-10 → 2001-09-17 gap is correct data, not a defect.

---

## 8. Open questions

- **The `429` data budget is undocumented.** Nine requests across two sessions drew no
  throttling at all, which says nothing about where the limit is. Discover it empirically
  before anything larger than a handful of symbols, and back off hard.
- **Dividend derivation from three variants** is plausible algebra and unverified. Not
  promised above.
- **The close/volume discrepancy between variants** (trap 4) is unexplained upstream.
- **`CBSX`** was not tested against Kibot. The handover only establishes that ASTR returns.
