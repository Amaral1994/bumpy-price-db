"""Reference-data sources for the instrument universe.

None of these are price sources, so none sit behind the PriceSource adapter (rule 3).
What each one is trusted for:

  Wikipedia  index membership (tickers only — no list carries ISIN)
  Nasdaq     US listings with exchange, volume and market cap
  Xetra      authoritative ISIN, currency and ETF classification for Xetra-listed lines

Deliberately not used: yfinance's `.isin`, which returns valid-looking ISINs for
unrelated securities. See CLAUDE.md.
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass

import pandas as pd

from .net import fetch

XETRA_PAGE = "https://www.xetra.com/xetra-en/instruments/instruments"
XETRA_FALLBACK_CSV = (
    "https://www.cashmarket.deutsche-boerse.com/resource/blob/1528/"
    "98e84cfad93415c688affda268612810/data/t7-xetr-allTradableInstruments.csv"
)
NASDAQ_SCREENER = "https://api.nasdaq.com/api/screener/stocks?download=true&exchange={ex}"
NASDAQ_ETFS = "https://api.nasdaq.com/api/screener/etf?download=true"


@dataclass
class IndexSpec:
    name: str
    url: str
    mic: str
    ticker_cols: tuple[str, ...] = ("Ticker", "Symbol", "Ticker symbol")
    min_rows: int = 15


# National blue-chip indices, each with an unambiguous listing venue. Used in place of
# STOXX Europe 600 when that page yields no constituent table (it usually does not).
EU_INDICES: list[IndexSpec] = [
    IndexSpec("DAX",       "https://en.wikipedia.org/wiki/DAX", "XETR"),
    IndexSpec("CAC 40",    "https://en.wikipedia.org/wiki/CAC_40", "XPAR"),
    IndexSpec("AEX",       "https://en.wikipedia.org/wiki/AEX_index", "XAMS"),
    IndexSpec("BEL 20",    "https://en.wikipedia.org/wiki/BEL20", "XBRU"),
    IndexSpec("PSI",       "https://en.wikipedia.org/wiki/PSI-20", "XLIS"),
    IndexSpec("FTSE 100",  "https://en.wikipedia.org/wiki/FTSE_100_Index", "XLON", min_rows=90),
    IndexSpec("IBEX 35",   "https://en.wikipedia.org/wiki/IBEX_35", "XMAD"),
    IndexSpec("FTSE MIB",  "https://en.wikipedia.org/wiki/FTSE_MIB", "MTAA"),
    IndexSpec("SMI",       "https://en.wikipedia.org/wiki/Swiss_Market_Index", "XSWX"),
    IndexSpec("OMXS30",    "https://en.wikipedia.org/wiki/OMX_Stockholm_30", "XSTO"),
    IndexSpec("OMXC25",    "https://en.wikipedia.org/wiki/OMX_Copenhagen_25", "XCSE"),
    IndexSpec("OMXH25",    "https://en.wikipedia.org/wiki/OMX_Helsinki_25", "XHEL"),
    IndexSpec("ATX",       "https://en.wikipedia.org/wiki/Austrian_Traded_Index", "XWBO"),
    IndexSpec("ISEQ 20",   "https://en.wikipedia.org/wiki/ISEQ_20", "XDUB", min_rows=10),
    # Mid-caps. The brief called for STOXX Europe 600, whose membership is not published
    # on Wikipedia; national blue-chips alone reach only ~411 names, so these restore the
    # intended breadth.
    IndexSpec("MDAX",      "https://en.wikipedia.org/wiki/MDAX", "XETR", min_rows=40),
    IndexSpec("FTSE 250",  "https://en.wikipedia.org/wiki/FTSE_250_Index", "XLON",
              min_rows=200),
    IndexSpec("SMIM",      "https://en.wikipedia.org/wiki/SMI_MID", "XSWX", min_rows=15),
]

# The Wikipedia Nasdaq-100 article no longer carries a constituents table (checked
# 5 Dec 2026), so Nasdaq-100 membership is approximated by the largest Nasdaq-listed
# companies by market cap, taken from Nasdaq's own screener. The index is the 100 largest
# non-financial Nasdaq listings, so the overlap is near-total and the ~25 names it adds
# beyond the S&P 500 are exactly the large Nasdaq non-S&P constituents we want.
US_INDICES: list[IndexSpec] = [
    IndexSpec("S&P 500", "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", "",
              min_rows=400),
]
NDX_PROXY_SIZE = 100


def _pick_table(tables: list[pd.DataFrame], spec: IndexSpec) -> pd.DataFrame | None:
    """Choose the constituents table: has a ticker-ish column and enough rows."""
    best = None
    for t in tables:
        cols = {str(c).strip(): c for c in t.columns}
        hit = next((cols[k] for k in cols if k in spec.ticker_cols), None)
        if hit is None:
            hit = next(
                (cols[k] for k in cols if re.fullmatch(r"ticker.*|symbol.*", k, re.I)), None
            )
        if hit is None or len(t) < spec.min_rows:
            continue
        if best is None or len(t) > len(best[0]):
            best = (t, hit)
    if best is None:
        return None
    t, tcol = best
    name_col = next(
        (
            c for c in t.columns
            if re.fullmatch(r"company|security|name|company name", str(c).strip(), re.I)
        ),
        None,
    )
    out = pd.DataFrame({"ticker": t[tcol].astype(str).str.strip()})
    out["name"] = t[name_col].astype(str).str.strip() if name_col is not None else ""
    return out


def wikipedia_index(spec: IndexSpec) -> pd.DataFrame:
    """Constituent tickers for one index. Returns an empty frame if the page has no table."""
    html = fetch(spec.url, max_age=7 * 86_400).decode("utf-8", "replace")
    try:
        tables = pd.read_html(io.StringIO(html))
    except ValueError:
        return pd.DataFrame(columns=["ticker", "name"])
    picked = _pick_table(tables, spec)
    if picked is None:
        return pd.DataFrame(columns=["ticker", "name"])
    # Wikipedia ticker cells sometimes carry footnote markers or an exchange prefix.
    picked["ticker"] = (
        picked["ticker"]
        .str.replace(r"\[.*?\]", "", regex=True)
        .str.replace(r"^(?:[A-Z]{2,6}:\s*)", "", regex=True)
        .str.strip()
    )
    picked = picked[picked["ticker"].str.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,11}")]

    # Many index tables carry the Yahoo venue suffix, and some point at a venue other than
    # the index's home exchange. The suffix decides the MIC; a leftover dot is a share class.
    from .mics import split_venue_suffix

    split = [split_venue_suffix(t, spec.mic) for t in picked["ticker"]]
    picked = picked.assign(
        ticker=[t for t, _ in split],
        mic=[m for _, m in split],
        index_name=spec.name,
    )
    return picked.drop_duplicates(subset=["ticker"]).reset_index(drop=True)


def nasdaq_us_listings() -> pd.DataFrame:
    """All US-listed equities with operating MIC, volume and market cap."""
    from .mics import NASDAQ_SCREENER_MIC

    frames = []
    for ex, mic in NASDAQ_SCREENER_MIC.items():
        payload = json.loads(fetch(NASDAQ_SCREENER.format(ex=ex)))
        rows = payload["data"]["rows"]
        df = pd.DataFrame(rows)
        df["mic"] = mic
        frames.append(df)
    out = pd.concat(frames, ignore_index=True)
    out["symbol"] = out["symbol"].astype(str).str.strip().str.upper()
    out["marketCap"] = pd.to_numeric(out["marketCap"], errors="coerce")
    out["volume"] = pd.to_numeric(out["volume"], errors="coerce")
    out["lastsale"] = pd.to_numeric(
        out["lastsale"].astype(str).str.replace(r"[$,]", "", regex=True), errors="coerce"
    )
    return out


def nasdaq_us_etfs() -> pd.DataFrame:
    """US-listed ETF symbols. Carries no volume, so liquidity is measured separately."""
    payload = json.loads(fetch(NASDAQ_ETFS))
    data = payload["data"]
    rows = data.get("data") or data.get("rows") or []
    if isinstance(rows, dict):
        rows = rows.get("rows") or []
    df = pd.DataFrame(rows)
    df["symbol"] = df["symbol"].astype(str).str.strip().str.upper()
    df["name"] = df.get("companyName", pd.Series(dtype=str)).astype(str).str.strip()
    return df[["symbol", "name"]].drop_duplicates(subset=["symbol"])


def xetra_instruments() -> pd.DataFrame:
    """Xetra's published instrument file: authoritative ISIN, currency and type.

    The download sits behind a rotating blob path and the instruments page intermittently
    renders without the link, so fall back to the last known-good URL.
    """
    url = XETRA_FALLBACK_CSV
    try:
        page = fetch(XETRA_PAGE, max_age=86_400).decode("utf-8", "replace")
        hrefs = [h for h in re.findall(r'href="([^"]+)"', page) if h.lower().endswith(".csv")]
        if hrefs:
            url = hrefs[0] if hrefs[0].startswith("http") else "https://www.xetra.com" + hrefs[0]
    except RuntimeError:
        pass

    raw = fetch(url, max_age=86_400).decode("latin-1", "replace")
    df = pd.read_csv(io.StringIO(raw), sep=";", skiprows=2, low_memory=False)
    df.columns = [str(c).strip() for c in df.columns]
    keep = {
        "Instrument Status": "status",
        "Instrument": "name",
        "ISIN": "isin",
        "Mnemonic": "ticker",
        "MIC Code": "mic",
        "Instrument Type": "xetra_type",
        "Currency": "currency",
        "Primary Market MIC Code": "primary_mic",
    }
    missing = set(keep) - set(df.columns)
    if missing:
        raise RuntimeError(f"Xetra file is missing expected columns: {sorted(missing)}")
    out = df[list(keep)].rename(columns=keep)
    for c in out.columns:
        out[c] = out[c].astype(str).str.strip()
    return out[out["status"] == "Active"].reset_index(drop=True)


# --- manually requested listings -------------------------------------------------
#
# The four collectors above are index- and screener-driven, so they cover the venue a
# fund is *most* listed on and nothing else. A cross-listing someone actually holds --
# VWRL on London rather than VGWL on Xetra, the same fund under a different ticker --
# will never appear from them, however many names are added.
#
# These rows are therefore the manual additions, and they live here rather than in
# seed/universe.csv because the CSV is a build artefact: editing it alone means the next
# `universe.build` silently reverts the row (the same trap as YAHOO_OVERRIDES).
#
# `price_unit` is an optional override of the venue default and exists for exactly one
# reason: XLON defaults to `minor` because ordinary LSE shares quote in pence, but
# LSE-listed ETFs quote in GBP. Getting it wrong makes the stored price 100x too small
# (rule 7). The backfill re-asks the source and corrects the seed anyway, but
# `instruments.price_unit` is served to the app, so it should be right from the start.
# Set it only from a measured source currency string, never from a guess.
EXTRA_LISTINGS: list[dict[str, str]] = [
    {
        "ticker": "VWRL",
        "mic": "XLON",
        "name": "Vanguard FTSE All-World UCITS ETF",
        "isin": "IE00B3RBWM25",
        "currency": "GBP",
        "price_unit": "major",   # measured 21 Dec 2026: Yahoo reports GBP, not GBp
        "source_list": "manual",
    },
]


def extra_listings() -> pd.DataFrame:
    """Manually requested listings, as a candidate frame like the collectors return."""
    if not EXTRA_LISTINGS:
        return pd.DataFrame(
            columns=["ticker", "mic", "name", "isin", "currency", "price_unit",
                     "source_list"]
        )
    return pd.DataFrame(EXTRA_LISTINGS)
