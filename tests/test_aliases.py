"""Deriving the alias layer.

Almost every test here is about something being **refused**. An alias points a chart at a
series the caller did not name, so the cost of a wrong one is a plausible-looking graph of
the wrong fund -- the exact failure mode this project keeps finding (`yfinance.isin`,
OpenFIGI `micCode`, `/v1/quotes` first-match, monthly bars served as daily). A missing
alias is only the 404 that was already there.

The sharpest case is `venue_map`. OpenFIGI's `compositeFIGI` is country-level, so one
composite spans many exchange codes, and measured 26 Dec 2026 **ARCX, XNAS and XNYS share
every one of theirs**. Any map built by assuming a code names a venue would file US
cross-listings under whichever MIC was convenient.
"""

from __future__ import annotations

import csv

import pytest

from pricedb import db
from pricedb.loadaliases import shadowed
from pricedb.universe.aliases import FIELDNAMES, derive, venue_map, write


def instrument(symbol, mic, composite, share_class, slug=None):
    return {
        "slug": slug or f"{composite.lower()}-{mic.lower()}",
        "composite_figi": composite,
        "mic": mic,
        "share_class_figi": share_class,
        "symbol": symbol,
        "name": f"{symbol} fund",
        "currency": "EUR",
    }


def listing(ticker, exch, composite):
    return {"ticker": ticker, "exchCode": exch, "compositeFIGI": composite}


#: What `venue_map` learns on the real universe, where we hold instruments on all of
#: these. A fixture holding one Xetra line could not learn what `LN` means -- correctly,
#: since the map comes from our own holdings -- so the venue cases below pass it in, and
#: `test_the_map_is_learned_end_to_end` covers the learning itself.
VENUES = {"GR": "XETR", "LN": "XLON", "NA": "XAMS", "IM": "MTAA", "SW": "XSWX"}


# The real iShares Core S&P 500 shape: we hold the Xetra line, London's CSPX is a
# separate composite we do not hold.
SXR8 = instrument("SXR8", "XETR", "BBG000QXM7S8", "BBG001T6CZQ3")
SXR8_ROWS = [
    listing("SXR8", "GR", "BBG000QXM7S8"),      # ours
    listing("CSPX", "LN", "BBG0015VQKL7"),      # London, not held
    listing("CSPX", "NA", "BBG006BGKYV7"),      # Amsterdam, not held
    listing("CSSPX", "IM", "BBG000QXM5Q4"),     # Milan, not held
    listing("CSPXL", "IX", "BBG009T0FVL0"),     # a multilateral line, no venue
]


# ----------------------------------------------------------------- venue_map ----
def test_venue_map_learns_a_code_from_our_own_holdings():
    rows = [SXR8]
    usable, _ = venue_map(rows, {"BBG001T6CZQ3": SXR8_ROWS})
    assert usable["GR"] == "XETR"


def test_venue_map_drops_a_code_claimed_by_two_venues():
    """Exactly what happens to every US code: ARCX, XNAS and XNYS are indistinguishable."""
    arcx = instrument("SPY", "ARCX", "BBG000BDTBL9", "BBG001S72SM3")
    xnas = instrument("QQQ", "XNAS", "BBG000BSWKH7", "BBG001S5SF91")
    listings = {
        "BBG001S72SM3": [listing("SPY", "US", "BBG000BDTBL9")],
        "BBG001S5SF91": [listing("QQQ", "US", "BBG000BSWKH7")],
    }
    usable, contested = venue_map([arcx, xnas], listings)
    assert "US" not in usable
    assert contested["US"] == {"ARCX", "XNAS"}


def test_venue_map_never_trusts_a_luxembourg_code_riding_a_german_composite():
    rows = [SXR8]
    usable, _ = venue_map(rows, {"BBG001T6CZQ3": SXR8_ROWS + [
        listing("SXR8", "LU", "BBG000QXM7S8"),
    ]})
    assert "LU" not in usable


# -------------------------------------------------------------------- derive ----
def test_the_london_line_of_a_fund_we_hold_becomes_an_alias():
    aliases, why = derive([SXR8], {"BBG001T6CZQ3": SXR8_ROWS}, venues=VENUES)
    by_pair = {(a["symbol"], a["mic"]): a for a in aliases}
    assert ("CSPX", "XLON") in by_pair
    assert by_pair[("CSPX", "XLON")]["target_slug"] == "bbg000qxm7s8-xetr"
    assert by_pair[("CSPX", "XLON")]["candidate_figi"] == "BBG0015VQKL7"
    assert why["aliased"] == 3          # CSPX.XLON, CSPX.XAMS, CSSPX.MTAA


def test_the_listing_we_already_hold_is_not_an_alias_of_itself():
    aliases, why = derive([SXR8], {"BBG001T6CZQ3": SXR8_ROWS}, venues=VENUES)
    assert ("SXR8", "XETR") not in {(a["symbol"], a["mic"]) for a in aliases}
    assert why["already_held"] == 1


def test_a_row_whose_venue_cannot_be_identified_is_skipped():
    aliases, why = derive([SXR8], {"BBG001T6CZQ3": SXR8_ROWS}, venues=VENUES)
    assert "CSPXL" not in {a["symbol"] for a in aliases}
    assert why["venue_not_identifiable"] == 1


def test_an_alias_never_shadows_a_real_listing():
    """We hold London's CSPX too, so CSPX.XLON must not become a pointer elsewhere."""
    cspx = instrument("CSPX", "XLON", "BBG0015VQKL7", "BBG001T6CZQ3")
    # Two listings of the share class are now held, so nothing is aliased at all -- but
    # the stronger statement is the one worth pinning:
    aliases, _ = derive([SXR8, cspx], {"BBG001T6CZQ3": SXR8_ROWS}, venues=VENUES)
    assert ("CSPX", "XLON") not in {(a["symbol"], a["mic"]) for a in aliases}


def test_shadowing_is_refused_on_its_own_merits():
    """The shadow rule, isolated from the `already_held` rule that usually fires first.

    We hold a real `CSPX.XLON` whose composite is NOT the one SXR8's share class reports
    for London -- which is what a drifted or restated FIGI looks like. The candidate is
    therefore not "already held", its venue is known, and its target is unambiguous, so
    nothing but the shadow rule stands between it and hiding a listing that has prices.
    """
    real = instrument("CSPX", "XLON", "BBGREALCSPX1", "BBGOTHERCLASS")
    aliases, why = derive([SXR8, real], {
        "BBG001T6CZQ3": SXR8_ROWS,
        "BBGOTHERCLASS": [listing("CSPX", "LN", "BBGREALCSPX1")],
    }, venues=VENUES)
    assert ("CSPX", "XLON") not in {(a["symbol"], a["mic"]) for a in aliases}
    assert why["would_shadow_real_listing"] == 1


def test_a_share_class_we_hold_twice_yields_no_aliases():
    """The target is not a single answer, and OpenFIGI returns no currency to break the tie."""
    vgwl = instrument("VGWL", "XETR", "BBG003BKXN63", "BBG003242134")
    vwrl = instrument("VWRL", "XLON", "BBG0032423S3", "BBG003242134")
    rows_for_class = [
        listing("VGWL", "GR", "BBG003BKXN63"),
        listing("VWRL", "LN", "BBG0032423S3"),
        listing("VWRL", "NA", "BBG004N6GFY4"),
    ]
    aliases, why = derive([vgwl, vwrl], {"BBG003242134": rows_for_class}, venues=VENUES)
    assert aliases == []
    assert why["several_listings_held"] == 1


def test_two_funds_colliding_on_one_ticker_and_venue_produce_no_alias():
    """Neither can win, so neither is emitted -- the fourth 'first match wins' refusal."""
    a = instrument("AAA", "XETR", "BBG00000000A", "BBGCLASSA")
    b = instrument("BBB", "XETR", "BBG00000000B", "BBGCLASSB")
    listings = {
        "BBGCLASSA": [listing("AAA", "GR", "BBG00000000A"),
                      listing("ZZZ", "LN", "BBG00000000C")],
        "BBGCLASSB": [listing("BBB", "GR", "BBG00000000B"),
                      listing("ZZZ", "LN", "BBG00000000D")],
    }
    aliases, why = derive([a, b], listings, venues=VENUES)
    assert ("ZZZ", "XLON") not in {(x["symbol"], x["mic"]) for x in aliases}
    assert why["candidate_collision"] == 1
    # The first candidate was counted before the clash was known; the tally must not
    # claim an alias the file does not contain.
    assert why["aliased"] == len(aliases) == 0


def test_a_share_class_that_was_never_enumerated_is_counted_not_guessed():
    aliases, why = derive([SXR8], {}, venues=VENUES)
    assert aliases == []
    assert why["share_class_not_enumerated"] == 1


def test_derive_is_deterministic():
    first, _ = derive([SXR8], {"BBG001T6CZQ3": SXR8_ROWS}, venues=VENUES)
    second, _ = derive([SXR8], {"BBG001T6CZQ3": list(reversed(SXR8_ROWS))}, venues=VENUES)
    assert first == second


def test_the_map_is_learned_end_to_end():
    """No injected map: holding a London line is what teaches the generator `LN`."""
    london = instrument("VWRL", "XLON", "BBG0032423S3", "BBG003242134")
    listings = {
        "BBG001T6CZQ3": SXR8_ROWS,
        "BBG003242134": [listing("VWRL", "LN", "BBG0032423S3")],
    }
    aliases, _ = derive([SXR8, london], listings)
    assert ("CSPX", "XLON") in {(a["symbol"], a["mic"]) for a in aliases}


def test_without_a_london_holding_the_london_line_cannot_be_placed():
    """The refusal that keeps US cross-listings out, on a venue easy to reason about.

    We hold nothing on XLON here, so `LN` was never learned and the London candidate has
    no venue. Four of the five rows are refused for that reason; the fifth is ours.
    """
    aliases, why = derive([SXR8], {"BBG001T6CZQ3": SXR8_ROWS})
    assert aliases == []
    assert why["venue_not_identifiable"] == 4
    assert why["already_held"] == 1


# ----------------------------------------------------------------- the file ----
def test_written_csv_round_trips(tmp_path):
    aliases, _ = derive([SXR8], {"BBG001T6CZQ3": SXR8_ROWS}, venues=VENUES)
    path = tmp_path / "aliases.csv"
    assert write(aliases, path) == len(aliases)
    with path.open(newline="", encoding="utf-8-sig") as f:
        back = list(csv.DictReader(f))
    assert back == aliases
    assert list(back[0]) == list(FIELDNAMES)


def test_the_file_is_crlf_like_the_universe_seed(tmp_path):
    """`universe.csv` is CRLF and pandas writes LF; mixing them made a 1,647-line diff."""
    path = tmp_path / "aliases.csv"
    write([{k: "x" for k in FIELDNAMES}], path)
    assert b"\r\n" in path.read_bytes()
    assert b"\n\n" not in path.read_bytes()


# -------------------------------------------------------------------- loading ----
def test_alias_rows_resolves_the_target_slug():
    rows, skipped = db.alias_rows(
        [{"symbol": "cspx", "mic": "XLON", "target_slug": "s1",
          "share_class_figi": "bbg001t6czq3", "candidate_figi": "bbg0015vqkl7",
          "source": "openfigi"}],
        {"s1": 42},
    )
    assert rows == [("CSPX", "XLON", 42, "BBG001T6CZQ3", "BBG0015VQKL7", "openfigi")]
    assert skipped == []


def test_an_alias_whose_target_is_not_loaded_is_dropped_and_reported():
    rows, skipped = db.alias_rows(
        [{"symbol": "CSPX", "mic": "XLON", "target_slug": "missing",
          "share_class_figi": "A", "candidate_figi": "B", "source": "openfigi"}],
        {},
    )
    assert rows == []
    assert skipped == ["missing"]


def test_loader_refuses_a_file_that_would_shadow_a_real_listing(tmp_path):
    seed = tmp_path / "universe.csv"
    with seed.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["symbol", "mic"])
        w.writeheader()
        w.writerow({"symbol": "CSPX", "mic": "XLON"})
    clashes = shadowed([{"symbol": "CSPX", "mic": "XLON"}], seed)
    assert len(clashes) == 1


def test_loader_passes_a_clean_file(tmp_path):
    seed = tmp_path / "universe.csv"
    with seed.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["symbol", "mic"])
        w.writeheader()
        w.writerow({"symbol": "SXR8", "mic": "XETR"})
    assert shadowed([{"symbol": "CSPX", "mic": "XLON"}], seed) == []


@pytest.mark.parametrize("statement", ["UPSERT_ALIAS", "CLEAR_ALIASES"])
def test_alias_statements_parse(statement):
    pglast = pytest.importorskip("pglast")
    pglast.parse_sql(getattr(db, statement).replace("%s", "null"))


# ------------------------------------------------------------- US venues ----
def test_a_code_any_us_venue_claims_is_unusable_even_when_it_looks_unique():
    """ARCX/XNAS/XNYS share every code, so 1:1 means thin holdings, not a fact.

    Measured 26 Dec 2026: `UW` mapped to XNAS and `UQ` to ARCX purely because our universe
    held nothing else on those codes, which put `LOGI.XNAS` -- a liquid USD listing --
    onto a CHF slug.
    """
    nasdaq = instrument("LOGI", "XNAS", "BBG000BQNBN4", "BBG001S9T9J6")
    six = instrument("LOGN", "XSWX", "BBG000CYR5S0", "BBG001S9T9J6")
    listings = {
        "BBG001S9T9J6": [
            listing("LOGI", "UW", "BBG000BQNBN4"),   # only XNAS claims UW here
            listing("LOGN", "SW", "BBG000CYR5S0"),
        ],
    }
    usable, contested = venue_map([nasdaq, six], listings)
    assert "UW" not in usable
    assert "UW" in contested
    assert usable["SW"] == "XSWX"


def test_no_alias_is_ever_placed_on_a_us_venue():
    six = instrument("LOGN", "XSWX", "BBG000CYR5S0", "BBG001S9T9J6")
    listings = {
        "BBG001S9T9J6": [
            listing("LOGN", "SW", "BBG000CYR5S0"),
            listing("LOGI", "UW", "BBG000BQNBN4"),
        ],
    }
    aliases, _ = derive([six], listings)
    assert not [a for a in aliases if a["mic"] in {"XNAS", "XNYS", "ARCX", "XASE"}]


def test_a_us_target_is_still_allowed():
    """The exclusion is about inferring a US venue, not about serving one."""
    uber = instrument("UBER", "XNYS", "BBG002B04MT8", "BBG002B04MV6")
    listings = {
        "BBG002B04MV6": [
            listing("UBER", "UN", "BBG002B04MT8"),
            listing("0A1U", "LN", "BBG00PY6RWJ7"),
        ],
    }
    aliases, _ = derive([uber], listings, venues={"LN": "XLON"})
    assert [(a["symbol"], a["mic"]) for a in aliases] == [("0A1U", "XLON")]


def test_a_deliberately_unserved_listing_is_never_aliased(tmp_path):
    """`unresolved.csv` rows exist in Postgres but not in the seed.

    0005 deactivated them rather than deleting them, so a generator reading only the seed
    cannot see them -- which is how `AD.XBRU` reached the live table on 27 Dec 2026 and
    was caught by `check_db.py`. An alias there would route around a deliberate decision
    not to serve that listing, and serve Amsterdam prices under a Brussels ticker.
    """
    from pricedb.universe import aliases as mod

    unresolved = tmp_path / "unresolved.csv"
    with unresolved.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["ticker", "mic", "reason"])
        w.writeheader()
        w.writerow({"ticker": "CSPX", "mic": "XLON", "reason": "no_source_for_venue"})

    assert mod.excluded_pairs(unresolved) == {("CSPX", "XLON")}

    emitted, why = derive(
        [SXR8], {"BBG001T6CZQ3": SXR8_ROWS}, venues=VENUES, unresolved=unresolved
    )
    assert ("CSPX", "XLON") not in {(a["symbol"], a["mic"]) for a in emitted}
    assert why["would_shadow_real_listing"] == 1


def test_a_missing_unresolved_file_is_not_an_error(tmp_path):
    from pricedb.universe import aliases as mod

    assert mod.excluded_pairs(tmp_path / "nope.csv") == set()
