"""Exchange metadata keyed by ISO 10383 operating MIC.

`price_unit` is the *default* for the venue, not a guarantee. LSE quotes most ordinary
shares in pence (GBp) but many LSE-listed ETFs quote in GBP or USD, and Yahoo is
inconsistent about it. Rule 7 requires normalising minor units before any FX conversion,
so P2 reconciles this per instrument against the price source and raises a
`unit_suspect` data_flag on disagreement.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Exchange:
    mic: str
    name: str
    country: str
    currency: str
    timezone: str
    calendar: str          # exchange_calendars code
    price_unit: str = "major"


EXCHANGES: dict[str, Exchange] = {
    e.mic: e
    for e in [
        # --- United States ---
        Exchange("XNYS", "New York Stock Exchange", "US", "USD", "America/New_York", "XNYS"),
        Exchange("XNAS", "Nasdaq Stock Market", "US", "USD", "America/New_York", "XNAS"),
        Exchange("XASE", "NYSE American", "US", "USD", "America/New_York", "XNYS"),
        Exchange("ARCX", "NYSE Arca", "US", "USD", "America/New_York", "XNYS"),
        # --- Germany ---
        Exchange("XETR", "Xetra", "DE", "EUR", "Europe/Berlin", "XETR"),
        # --- Euronext ---
        Exchange("XPAR", "Euronext Paris", "FR", "EUR", "Europe/Paris", "XPAR"),
        Exchange("XAMS", "Euronext Amsterdam", "NL", "EUR", "Europe/Amsterdam", "XAMS"),
        Exchange("XBRU", "Euronext Brussels", "BE", "EUR", "Europe/Brussels", "XBRU"),
        Exchange("XLIS", "Euronext Lisbon", "PT", "EUR", "Europe/Lisbon", "XLIS"),
        Exchange("XDUB", "Euronext Dublin", "IE", "EUR", "Europe/Dublin", "XDUB"),
        Exchange("XOSL", "Euronext Oslo Bors", "NO", "NOK", "Europe/Oslo", "XOSL"),
        # --- United Kingdom: GBp, see module docstring ---
        Exchange("XLON", "London Stock Exchange", "GB", "GBP", "Europe/London", "XLON", "minor"),
        # --- Switzerland ---
        Exchange("XSWX", "SIX Swiss Exchange", "CH", "CHF", "Europe/Zurich", "XSWX"),
        Exchange("XVTX", "SIX Swiss Exchange (blue chips)", "CH", "CHF", "Europe/Zurich", "XSWX"),
        # --- Italy ---
        Exchange("MTAA", "Borsa Italiana (Euronext Milan)", "IT", "EUR", "Europe/Rome", "XMIL"),
        # --- Iberia / Nordics / CEE / AT ---
        Exchange("XMAD", "Bolsa de Madrid", "ES", "EUR", "Europe/Madrid", "XMAD"),
        Exchange("XSTO", "Nasdaq Stockholm", "SE", "SEK", "Europe/Stockholm", "XSTO"),
        Exchange("XCSE", "Nasdaq Copenhagen", "DK", "DKK", "Europe/Copenhagen", "XCSE"),
        Exchange("XHEL", "Nasdaq Helsinki", "FI", "EUR", "Europe/Helsinki", "XHEL"),
        Exchange("XWBO", "Wiener Boerse", "AT", "EUR", "Europe/Vienna", "XWBO"),
        Exchange("XWAR", "Warsaw Stock Exchange", "PL", "PLN", "Europe/Warsaw", "XWAR"),
        Exchange("XPRA", "Prague Stock Exchange", "CZ", "CZK", "Europe/Prague", "XPRA"),
    ]
}

# Nasdaq screener's `exchange` query value -> operating MIC
NASDAQ_SCREENER_MIC = {"NASDAQ": "XNAS", "NYSE": "XNYS", "AMEX": "XASE"}

# Operating MIC -> Yahoo suffix. US symbols carry no suffix.
YAHOO_SUFFIX = {
    "XNYS": "", "XNAS": "", "XASE": "", "ARCX": "",
    "XETR": ".DE", "XPAR": ".PA", "XAMS": ".AS", "XBRU": ".BR", "XLIS": ".LS",
    "XDUB": ".IR", "XLON": ".L", "XSWX": ".SW", "XVTX": ".SW", "MTAA": ".MI",
    "XMAD": ".MC", "XSTO": ".ST", "XCSE": ".CO", "XHEL": ".HE", "XOSL": ".OL",
    "XWBO": ".VI", "XWAR": ".WA", "XPRA": ".PR",
}

# Reverse of YAHOO_SUFFIX, for reading a venue out of a ticker. Several Wikipedia index
# tables give members by their primary listing rather than the index's home exchange
# (the DAX page lists Airbus as AIR.PA, the CAC 40 page lists ArcelorMittal as MT.AS),
# so the suffix is the authority on venue, not the index the name came from.
SUFFIX_MIC = {
    ".DE": "XETR", ".PA": "XPAR", ".AS": "XAMS", ".BR": "XBRU", ".LS": "XLIS",
    ".IR": "XDUB", ".L": "XLON", ".SW": "XSWX", ".MI": "MTAA", ".MC": "XMAD",
    ".ST": "XSTO", ".CO": "XCSE", ".HE": "XHEL", ".OL": "XOSL", ".VI": "XWBO",
    ".WA": "XWAR", ".PR": "XPRA",
}

# OpenFIGI will not resolve US names from the operating MIC (XNAS returns no match).
# `exchCode: "US"` resolves the composite reliably. See CLAUDE.md gotchas.
US_MICS = {"XNYS", "XNAS", "XASE", "ARCX"}


# Bloomberg exchange codes per operating MIC -- the only reliable way to tell a venue's
# own listing from a same-ticker line elsewhere.
#
# **`micCode` does not restrict OpenFIGI to the venue.** A query for micCode XLON returns
# rows on LN (London), XL and E1 (multilateral venues) and EU (a pan-European composite),
# and the venue's own line is not reliably first. Filtering on these codes is what makes
# the choice deterministic; see `figi.pick`.
#
# Derived empirically on 19 Dec 2026 from the 1,646-row universe rather than assumed:
# for every row whose stored identity was already consistent, the chosen match's
# exchCode was tallied per MIC. Each venue resolved to a single code except XETR, which
# legitimately uses two (GT 256, GY 86).
VENUE_EXCH_CODES: dict[str, frozenset[str]] = {
    "ARCX": frozenset({"US"}),
    "XNAS": frozenset({"US"}),
    "XNYS": frozenset({"US"}),
    "XASE": frozenset({"US"}),
    "MTAA": frozenset({"IM"}),
    "XAMS": frozenset({"NA"}),
    "XBRU": frozenset({"BB"}),
    "XCSE": frozenset({"DC"}),
    "XETR": frozenset({"GT", "GY"}),
    "XHEL": frozenset({"FH"}),
    "XLIS": frozenset({"PL"}),
    "XLON": frozenset({"LN"}),
    "XMAD": frozenset({"SQ"}),
    "XPAR": frozenset({"FP"}),
    "XSTO": frozenset({"SS"}),
    "XSWX": frozenset({"SE"}),
}


# Yahoo disambiguates a share class that lists in several countries with a country
# suffix the ticker itself does not carry, and the derivation below cannot invent it.
# A bare NDA.CO fails with YFTzMissingError -- which reads as "delisted" and is not.
# Keyed by (ticker, MIC) so the same ticker on another venue is unaffected.
YAHOO_OVERRIDES: dict[tuple[str, str], str] = {
    ("NDA", "XCSE"): "NDA-DK.CO",   # Nordea Bank Abp: also -FI.HE and -SE.ST
    # An EMPTY override means "Yahoo has no usable series for this listing", which is the
    # signal `backfill.live_rows` reads to hold an instrument back from EOD and intraday.
    # ASTR delisted in 2024 and Yahoo 404s it; its history came from Kibot instead.
    ("ASTR", "XNAS"): "",
}


def yahoo_symbol(ticker: str, mic: str) -> str:
    """Map a canonical ticker + MIC to a Yahoo symbol (a mapping column, never a key)."""
    override = YAHOO_OVERRIDES.get((ticker, mic))
    # `is not None`, not truthiness: an empty override is a deliberate statement that
    # Yahoo has nothing usable here, and falling through would hand EOD a symbol to ask
    # about every night -- the one thing a finished, imported series must be spared.
    if override is not None:
        return override
    # Yahoo writes share-class dots as dashes everywhere: BRK.B -> BRK-B, BT.A -> BT-A.L
    return f"{ticker.replace('.', '-')}{YAHOO_SUFFIX.get(mic, '')}"


def split_venue_suffix(ticker: str, fallback_mic: str) -> tuple[str, str]:
    """Split a possibly venue-suffixed ticker into (canonical ticker, operating MIC).

    A suffix in SUFFIX_MIC marks the venue and wins over `fallback_mic`. Any other dot is
    a share-class marker (LSE's BT.A) and is left intact.
    """
    for suffix, mic in SUFFIX_MIC.items():
        if ticker.upper().endswith(suffix):
            return ticker[: -len(suffix)], mic
    return ticker, fallback_mic
