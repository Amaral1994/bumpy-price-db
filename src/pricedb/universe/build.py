"""Build seed/universe.csv — the instrument universe.

Composition (see seed/README.md for provenance and counts):
    US stocks     S&P 500 + Nasdaq-100 tickers, joined to Nasdaq listings for MIC
    EU stocks     national blue-chip indices, each with an unambiguous venue
    US ETFs       Nasdaq ETF list, top N by average dollar volume
    UCITS ETFs    Xetra ETF lines (authoritative ISIN + currency), top N by dollar volume

Identity comes from OpenFIGI (rule 4). Rows that fail to resolve are written to
seed/unresolved.csv rather than guessed at, and never enter the universe.

    python -m pricedb.universe.build --us-etfs 300 --ucits-etfs 300
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

from ..identifiers import isin_valid
from . import figi, liquidity, sources
from .mics import EXCHANGES, yahoo_symbol

SEED = Path("seed/universe.csv")
UNRESOLVED = Path("seed/unresolved.csv")

STOOQ_SUFFIX = {
    "XNYS": ".us", "XNAS": ".us", "XASE": ".us", "ARCX": ".us",
    "XETR": ".de", "XLON": ".uk", "XPAR": ".fr", "XAMS": ".nl", "XBRU": ".be",
    "XLIS": ".pt", "MTAA": ".it", "XMAD": ".es", "XSWX": ".ch", "XSTO": ".se",
    "XCSE": ".dk", "XHEL": ".fi", "XOSL": ".no", "XWBO": ".at", "XDUB": ".ie",
    "XWAR": ".pl", "XPRA": ".cz",
}


def _val(x: object) -> str | None:
    """Normalise a possibly-missing cell to a clean string or None.

    pandas yields NaN for absent cells, and NaN is *truthy* — so `row.currency or default`
    silently keeps the NaN. That bug left 1,487 of 1,749 seed rows with no currency.
    """
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return None
    s = str(x).strip()
    return s or None


def _collect_us_stocks() -> pd.DataFrame:
    members: set[str] = set()
    for spec in sources.US_INDICES:
        df = sources.wikipedia_index(spec)
        print(f"  {spec.name:12} {len(df):5} tickers")
        members |= set(df["ticker"])

    listings = sources.nasdaq_us_listings()

    # Nasdaq-100 proxy: largest Nasdaq-listed names by market cap (see sources.US_INDICES).
    ndx = (
        listings[listings["mic"] == "XNAS"]
        .sort_values("marketCap", ascending=False)
        .head(sources.NDX_PROXY_SIZE)
    )
    print(f"  {'Nasdaq-100*':12} {len(ndx):5} tickers  (top-marketcap proxy)")
    members |= set(ndx["symbol"])

    hit = listings[listings["symbol"].isin(members)].copy()
    hit = hit.sort_values("marketCap", ascending=False).drop_duplicates("symbol")
    print(f"  matched to Nasdaq listings: {len(hit)}/{len(members)}")
    return pd.DataFrame({
        "ticker": hit["symbol"],
        "name": hit["name"].str.replace(r"\s+(Common Stock|Class [A-Z]).*$", "", regex=True),
        "mic": hit["mic"],
        "source_list": "sp500+ndx100",
    })


def _collect_eu_stocks() -> pd.DataFrame:
    rows = []
    for spec in sources.EU_INDICES:
        df = sources.wikipedia_index(spec)
        print(f"  {spec.name:12} {len(df):5} tickers  ({spec.mic})")
        if df.empty:
            continue
        df = df.assign(source_list=spec.name.lower().replace(" ", ""))
        rows.append(df[["ticker", "name", "mic", "source_list"]])
    if not rows:
        return pd.DataFrame(columns=["ticker", "name", "mic", "source_list"])
    out = pd.concat(rows, ignore_index=True)
    return out.drop_duplicates(subset=["ticker", "mic"]).reset_index(drop=True)


def _collect_us_etfs(top: int) -> pd.DataFrame:
    cands = sources.nasdaq_us_etfs()
    print(f"  Nasdaq ETF candidates: {len(cands)}")
    adv = liquidity.average_dollar_volume(cands["symbol"].tolist())
    cands = cands.assign(adv=adv.values).dropna(subset=["adv"])
    cands = cands.sort_values("adv", ascending=False).head(top)
    print(f"  kept top {len(cands)} by average dollar volume")
    # Nasdaq's screener does not say which venue; most US ETFs list on NYSE Arca.
    return pd.DataFrame({
        "ticker": cands["symbol"], "name": cands["name"],
        "mic": "ARCX", "source_list": "us_etf_top",
    })


def _collect_ucits_etfs(top: int) -> pd.DataFrame:
    xetra = sources.xetra_instruments()
    etfs = xetra[xetra["xetra_type"] == "ETF"].copy()
    print(f"  Xetra ETF lines: {len(etfs)} ({etfs['isin'].nunique()} ISINs)")
    ysyms = [yahoo_symbol(t, "XETR") for t in etfs["ticker"]]
    adv = liquidity.average_dollar_volume(ysyms)
    etfs = etfs.assign(adv=adv.values).dropna(subset=["adv"])
    etfs = etfs.sort_values("adv", ascending=False).head(top)
    print(f"  kept top {len(etfs)} by average dollar volume")
    return pd.DataFrame({
        "ticker": etfs["ticker"], "name": etfs["name"], "mic": "XETR",
        "isin": etfs["isin"], "currency": etfs["currency"], "source_list": "ucits_etf_top",
    })


def make_record(
    *, ticker: str, mic: str, name: object, isin: object, currency: object,
    source_list: object, info: dict, price_unit: object = None,
) -> tuple[dict | None, dict | None]:
    """Build one universe row from a candidate plus its resolved identity.

    Returns (record, rejection) -- exactly one of which is None. Shared by the full
    rebuild and by `universe.add`, so a manually added listing is shaped by the same
    rules as a generated one rather than by a hand-written CSV line.
    """
    cfigi, stype = info.get("composite_figi"), info.get("security_type")
    itype = figi.classify(stype)

    # Normally the slug is keyed on the composite FIGI (rule 4). `key_figi` is the
    # documented exception for a listing whose composite OpenFIGI has **withdrawn**:
    # a delisted line still has a share class, and that is what the slug keys on
    # instead. It is never inferred -- a caller has to state it, because `slug` is an
    # R2 object path and cannot be changed once anything is written under it.
    # `slug_key` is the second, wider exception, and the last one: a listing whose
    # composite AND share class have both been withdrawn has no FIGI to key on at all
    # (measured on ASTR, 26 Dec 2026 -- see CLAUDE.md). It keys on the ticker instead,
    # which is weaker than rule 4 wants and is why it must be stated, never inferred.
    #
    # It comes LAST, after the real composite. Put first it would let a stray `slug_key`
    # silently re-key a live instrument onto its ticker -- and `slug` is an R2 object
    # path, so that is not a mistake anything can undo.
    key = info.get("key_figi") or cfigi or info.get("slug_key")
    if not key or not itype:
        reason = info.get("rejected") or (
            "no_figi" if not key else f"type_not_wanted:{stype}"
        )
        return None, {"ticker": ticker, "mic": mic, "source_list": source_list,
                      "composite_figi": cfigi, "security_type": stype, "reason": reason}
    ex = EXCHANGES[mic]

    # Only keep an ISIN that actually validates. A structurally valid but wrong ISIN
    # is worse than none at all (see CLAUDE.md on yfinance.isin).
    isin_v = _val(isin)
    bad = None
    if isin_v and not isin_valid(isin_v):
        bad = {"ticker": ticker, "mic": mic, "source_list": source_list,
               "composite_figi": cfigi, "security_type": stype,
               "reason": f"isin_invalid:{isin_v}"}
        isin_v = None

    rec = {
        "slug": f"{key}-{mic}".lower(),
        "composite_figi": cfigi,
        "mic": mic,
        "figi": info.get("figi"),
        "share_class_figi": info.get("share_class_figi"),
        "mic_segment": None,
        "isin": isin_v,
        "symbol": ticker,
        "name": (_val(name) or info.get("name") or "").strip()[:200],
        "type": itype,
        "country": ex.country,
        "currency": _val(currency) or ex.currency,
        # The venue default is a guess; an explicit override is a measurement (rule 7).
        "price_unit": _val(price_unit) or ex.price_unit,
        "timezone": ex.timezone,
        "calendar": ex.calendar,
        "yahoo_symbol": yahoo_symbol(ticker, mic),
        "stooq_symbol": f"{ticker.lower()}{STOOQ_SUFFIX.get(mic, '')}",
        "source_list": source_list,
    }
    return rec, bad


def build(us_etfs: int, ucits_etfs: int) -> pd.DataFrame:
    print("US stocks")
    us = _collect_us_stocks()
    print("EU stocks")
    eu = _collect_eu_stocks()
    print("US ETFs")
    ue = _collect_us_etfs(us_etfs)
    print("UCITS ETFs")
    uc = _collect_ucits_etfs(ucits_etfs)

    ex = sources.extra_listings()
    if len(ex):
        print(f"manual listings: {len(ex)}")

    # Manual rows go last so drop_duplicates keeps a generated row if one already covers
    # the pair -- a manual addition should never silently restate what the lists produce.
    cand = pd.concat([us, eu, ue, uc, ex], ignore_index=True)
    for col in ("isin", "currency", "price_unit"):
        if col not in cand:
            cand[col] = None
    cand = cand.drop_duplicates(subset=["ticker", "mic"]).reset_index(drop=True)
    print(f"\ncandidates before identity resolution: {len(cand)}")

    print("\nResolving identity via OpenFIGI")
    pairs = list(zip(cand["ticker"], cand["mic"], strict=True))
    # The constituent-list name is an independent check on which same-ticker security
    # OpenFIGI actually returned; see figi.pick.
    ident = figi.resolve(
        pairs,
        names={
            (t, m): n
            for (t, m), n in zip(pairs, cand["name"], strict=True)
            if isinstance(n, str) and n.strip()
        },
    )

    recs, bad = [], []
    for row in cand.itertuples(index=False):
        rec, rej = make_record(
            ticker=row.ticker, mic=row.mic, name=row.name, isin=row.isin,
            currency=row.currency, source_list=row.source_list,
            price_unit=getattr(row, "price_unit", None),
            info=ident.get((row.ticker, row.mic), {}),
        )
        if rej:
            bad.append(rej)
        if rec:
            recs.append(rec)

    uni = pd.DataFrame(recs).drop_duplicates(subset=["slug"]).reset_index(drop=True)
    SEED.parent.mkdir(exist_ok=True)
    uni.to_csv(SEED, index=False)
    pd.DataFrame(bad).to_csv(UNRESOLVED, index=False)
    return uni


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--us-etfs", type=int, default=300)
    ap.add_argument("--ucits-etfs", type=int, default=300)
    args = ap.parse_args()

    uni = build(args.us_etfs, args.ucits_etfs)

    print(f"\n{'=' * 60}\nuniverse: {len(uni)} listings -> {SEED}")
    print(f"\nby type:\n{uni['type'].value_counts().to_string()}")
    print(f"\nby MIC:\n{uni['mic'].value_counts().to_string()}")
    print(f"\nby currency:\n{uni['currency'].value_counts().to_string()}")
    print(f"\nISIN present: {uni['isin'].notna().sum()}/{len(uni)}")
    print(f"share_class_figi present: {uni['share_class_figi'].notna().sum()}/{len(uni)}")
    dup = uni[uni["share_class_figi"].notna()].duplicated("share_class_figi", keep=False).sum()
    print(f"rows sharing a share class (cross-listings): {dup}")


if __name__ == "__main__":
    main()
