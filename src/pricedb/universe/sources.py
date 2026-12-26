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
# `currency` and `price_unit` are MEASURED per row, never inferred from the venue.
# Measured 24 Dec 2026 across these 25 London ETF lines: 14 GBP, 8 GBp, 2 USD, 1 EUR.
# So there is no LSE default worth having -- a venue guess would be 100x wrong (rule 7)
# for a third of them and wrong-currency for two. The backfill re-asks the source and
# corrects the seed, but `instruments.price_unit` is served to the app, so it must be
# right from the start. Set it only from a measured source currency string.
EXTRA_LISTINGS: list[dict[str, str]] = [
    # Added 26 Dec 2026 on request, so a delisted holding can be charted at all. ASTR is
    # the one listing in this file with **no FIGI of either kind**: measured the same day,
    # OpenFIGI has withdrawn its composite and never carried a share class for it, so
    # `slug_key` keys the slug on the ticker (0014). That is weaker than rule 4 wants --
    # a ticker is reassigned by exchanges and a FIGI is not -- and is stated here rather
    # than inferred because `astr-xnas` becomes an R2 object path the moment anything is
    # written under it.
    #
    # `security_type` is declared for the same reason: resolution cannot supply it when
    # the identity does not exist, and `make_record` refuses a row with no type.
    #
    # History comes from Kibot, whose licence forbids sending price data to app users at
    # every tier. Serving it is an accepted risk the user took on 26 Dec 2026, recorded in
    # `sources.redistribution_ok = false` rather than in a comment alone.
    {
        "ticker": "ASTR",
        "mic": "XNAS",
        "name": "Astra Space, Inc.",
        "isin": "US04634X2027",
        "currency": "USD",
        "price_unit": "major",
        "slug_key": "astr",
        "security_type": "Common Stock",
        "source_list": "manual",
    },
    {
        "ticker": "VWRL",
        "mic": "XLON",
        "name": "Vanguard FTSE All-World UCITS ETF",
        "isin": "IE00B3RBWM25",
        "currency": "GBP",
        "price_unit": "major",   # measured 21 Dec 2026: Yahoo reports GBP, not GBp
        "source_list": "manual",
    },
    # Added 24 Dec 2026: London lines of funds already held on Xetra, promoted because
    # Yahoo carries materially deeper history on the London line (1.3 to 15.1 years
    # more). Every one was cross-checked two ways -- OpenFIGI ID_ISIN enumeration and
    # (ticker, XLON) ticker resolution returned the same compositeFIGI for all 25 -- and
    # each shares its `share_class_figi` with the Xetra line it supersedes (rule 4).
    # The Xetra lines stay; these are additional listings, not replacements.
    {
        "ticker": "SEMG",
        "mic": "XLON",
        "name": "Amundi MSCI Semiconductors ESG Screened UCITS ETF",
        "isin": "LU1900066033",
        "currency": "GBP",
        "price_unit": "minor",
        "source_list": "manual",
    },
    {
        "ticker": "SP5L",
        "mic": "XLON",
        "name": "Amundi Core S&P 500 Swap UCITS ETF Acc",
        "isin": "LU1135865084",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "COMG",
        "mic": "XLON",
        "name": "Amundi Bloomberg Equal-weight Commodity ex-Agriculture UCITS ETF",
        "isin": "LU1829218749",
        "currency": "GBP",
        "price_unit": "minor",
        "source_list": "manual",
    },
    {
        "ticker": "LSPX",
        "mic": "XLON",
        "name": "Amundi Core S&P 500 Swap UCITS ETF Dist",
        "isin": "LU0496786657",
        "currency": "GBP",
        "price_unit": "minor",
        "source_list": "manual",
    },
    {
        "ticker": "CEUR",
        "mic": "XLON",
        "name": "Amundi MSCI Europe ESG Broad CTB UCITS ETF",
        "isin": "LU1681042609",
        "currency": "GBP",
        "price_unit": "minor",
        "source_list": "manual",
    },
    {
        "ticker": "ISF",
        "mic": "XLON",
        "name": "iShares Core FTSE 100 UCITS ETF",
        "isin": "IE0005042456",
        "currency": "GBP",
        "price_unit": "minor",
        "source_list": "manual",
    },
    {
        "ticker": "NASL",
        "mic": "XLON",
        "name": "Amundi Core Nasdaq-100 Swap UCITS ETF Acc",
        "isin": "LU1829221024",
        "currency": "GBP",
        "price_unit": "minor",
        "source_list": "manual",
    },
    {
        "ticker": "MSRU",
        "mic": "XLON",
        "name": "Amundi MSCI Emerging Markets SRI PAB UCITS ETF",
        "isin": "LU1861138961",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "MSED",
        "mic": "XLON",
        "name": "Amundi Core EURO STOXX 50 UCITS ETF",
        "isin": "LU1681047236",
        "currency": "GBP",
        "price_unit": "minor",
        "source_list": "manual",
    },
    {
        "ticker": "VUAG",
        "mic": "XLON",
        "name": "Vanguard S&P 500 UCITS ETF Acc",
        "isin": "IE00BFMXXD54",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "VUSA",
        "mic": "XLON",
        "name": "Vanguard S&P 500 UCITS ETF Dist",
        "isin": "IE00B3XXRP09",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "VHYL",
        "mic": "XLON",
        "name": "Vanguard FTSE All-World High Dividend Yield UCITS ETF",
        "isin": "IE00B8GKDB10",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "XWHS",
        "mic": "XLON",
        "name": "Xtrackers MSCI World Health Care UCITS ETF",
        "isin": "IE00BM67HK77",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "XWES",
        "mic": "XLON",
        "name": "Xtrackers MSCI World Energy UCITS ETF",
        "isin": "IE00BM67HM91",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "XWCS",
        "mic": "XLON",
        "name": "Xtrackers MSCI World Consumer Staples UCITS ETF",
        "isin": "IE00BM67HN09",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "XXTW",
        "mic": "XLON",
        "name": "Xtrackers MSCI World Information Technology UCITS ETF",
        "isin": "IE00BM67HT60",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "VNRT",
        "mic": "XLON",
        "name": "Vanguard FTSE North America UCITS ETF",
        "isin": "IE00BKX55R35",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "HMWO",
        "mic": "XLON",
        "name": "HSBC MSCI World UCITS ETF",
        "isin": "IE00B4X9L533",
        "currency": "GBP",
        "price_unit": "minor",
        "source_list": "manual",
    },
    {
        "ticker": "TDGB",
        "mic": "XLON",
        "name": "VanEck Morningstar Developed Markets Dividend Leaders UCITS ETF",
        "isin": "NL0011683594",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "EWSP",
        "mic": "XLON",
        "name": "iShares S&P 500 Equal Weight UCITS ETF",
        "isin": "IE000MLMNYS0",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "EXCS",
        "mic": "XLON",
        "name": "iShares MSCI EM ex-China UCITS ETF",
        "isin": "IE00BMG6Z448",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "SPXS",
        "mic": "XLON",
        "name": "Invesco S&P 500 UCITS ETF Acc",
        "isin": "IE00B3YCGJ38",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "JMRE",
        "mic": "XLON",
        "name": "JPMorgan Global Emerging Markets Research Enhanced Equity UCITS ETF",
        "isin": "IE00BF4G6Z54",
        "currency": "GBP",
        "price_unit": "minor",
        "source_list": "manual",
    },
    {
        "ticker": "XNDX",
        "mic": "XLON",
        "name": "Xtrackers Nasdaq 100 Swap UCITS ETF",
        "isin": "IE000EXUE0G2",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    # Added 26 Dec 2026 on request, from a holdings export: 18 positions the universe
    # did not cover. `currency` and `price_unit` are MEASURED per row from the source's
    # own currency string (rule 7), not inferred -- which is why VFEM carries an explicit
    # `major`: it is the one London line here, and the XLON venue default is `minor`.
    #
    # Three of these needed the resolver widened rather than a row added, and both
    # changes are in `figi.py`:
    #   NIO, XPEV, CMPS  securityType "ADR", which `classify` refused outright.
    #   BRK.B            OpenFIGI writes it `BRK/B` (Bloomberg's dot-as-slash), so the
    #                    bare query returned nothing and no dotted ticker had ever
    #                    reached the seed.
    # EUNL is the Frankfurt line by the user's choice; VFEM is London because Yahoo
    # carries 3,685 bars from 2012-05-22 there against 2,323 from 2017-10-26 on Xetra.
    {
        "ticker": "EUNL",
        "mic": "XETR",
        "name": "iShares Core MSCI World UCITS ETF USD (Acc)",
        "isin": "IE00B4L5Y983",
        "currency": "EUR",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "VFEM",
        "mic": "XLON",
        "name": "Vanguard FTSE Emerging Markets UCITS ETF",
        "isin": "IE00B3VVMM84",
        "currency": "GBP",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "BRK.B",
        "mic": "XNYS",
        "name": "Berkshire Hathaway Inc. Class B",
        "isin": "US0846707026",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "GME",
        "mic": "XNYS",
        "name": "GameStop Corp. Class A",
        "isin": "US36467W1099",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "AMC",
        "mic": "XNYS",
        "name": "AMC Entertainment Holdings Inc. Class A",
        "isin": "US00165C3025",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "SPCE",
        "mic": "XNYS",
        "name": "Virgin Galactic Holdings Inc.",
        "isin": "US92766K4031",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "NIO",
        "mic": "XNYS",
        "name": "NIO Inc. ADR",
        "isin": "US62914V1061",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "XPEV",
        "mic": "XNYS",
        "name": "XPeng Inc. ADR",
        "isin": "US98422D1054",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "RDW",
        "mic": "XNYS",
        "name": "Redwire Corporation",
        "isin": "US75776W1036",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "PL",
        "mic": "XNYS",
        "name": "Planet Labs PBC",
        "isin": "US72703X1063",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "MVIS",
        "mic": "XNAS",
        "name": "MicroVision Inc.",
        "isin": "US5949604038",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "TSAT",
        "mic": "XNAS",
        "name": "Telesat Corporation",
        "isin": "CA8795123097",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "CGC",
        "mic": "XNAS",
        "name": "Canopy Growth Corporation",
        "isin": "CA1380357048",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "ACB",
        "mic": "XNAS",
        "name": "Aurora Cannabis Inc.",
        "isin": "CA05156X8504",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "DFTX",
        "mic": "XNAS",
        "name": "Definium Therapeutics Inc.",
        "isin": "CA24477V1058",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "TLRY",
        "mic": "XNAS",
        "name": "Tilray Brands Inc.",
        "isin": "US88688T2096",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "CMPS",
        "mic": "XNAS",
        "name": "COMPASS Pathways plc ADR",
        "isin": "US20451W1018",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    {
        "ticker": "RKLB",
        "mic": "XNAS",
        "name": "Rocket Lab Corporation",
        "isin": "US7731211089",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "manual",
    },
    # --- delisted, keyed on the share class (26 Dec 2026) -------------------------
    # Iridium's Nasdaq composite FIGI has been WITHDRAWN: OpenFIGI answers "No
    # identifier found" for (IRDM, US) and for the bare ticker, and an exhaustive
    # /v3/search returns only the two Milan lines (exchCodes IM and IF, composite
    # BBG01TNY4GR6) plus Iridium debt. So rule 4's (compositeFIGI, MIC) cannot be
    # formed, and keying on the Milan composite would store Nasdaq USD prices under a
    # Milan identity -- the IHG.L mistake made deliberately.
    #
    # The share class BBG001T21JT7 survives the delisting and is what the slug keys
    # on. `key_figi` says so explicitly rather than letting anything infer it.
    # Prices come from a manual CSV export (sources.CsvSource), because Yahoo
    # silently downgraded this symbol to MONTHLY bars; see CLAUDE.md.
    {
        "ticker": "IRDM",
        "mic": "XNAS",
        "name": "Iridium Communications Inc",
        "isin": "US46269C1027",
        "currency": "USD",
        "price_unit": "major",
        "source_list": "holdings_request",
        "key_figi": "BBG001T21JT7",
        "share_class_figi": "BBG001T21JT7",
        "security_type": "Common Stock",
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
