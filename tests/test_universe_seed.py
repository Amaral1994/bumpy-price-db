

# ------------------------------------------------ figi.pick (19 Dec 2026)

def _m(name, figi, exch, stype="Common Stock"):
    return {"name": name, "compositeFIGI": figi, "exchCode": exch, "securityType": stype}


def test_the_venues_own_listing_wins_even_when_it_is_last():
    """The measured EWG case: micCode=XLON returns the German ETF first, Eurowag fourth.

    Taking data[0] stored an iShares FIGI under a slug claiming Eurowag on XLON -- and
    `slug` is immutable, so the wrong key would have been permanent.
    """
    from pricedb.universe.figi import pick

    matches = [
        _m("ISHARES MSCI GERMANY ETF", "BBG003P7WFC8", "EU", "ETP"),
        _m("ISHARES MSCI GERMANY ETF", "BBG00LYMXVG5", "XL", "ETP"),
        _m("ISHARES MSCI GERMANY ETF", "BBG00LYMXVG5", "E1", "ETP"),
        _m("EUROWAG GROUP PLC", "BBG012V9MKQ3", "LN"),
    ]
    chosen, reason = pick(matches, "Eurowag", mic="XLON")
    assert reason is None
    assert chosen["compositeFIGI"] == "BBG012V9MKQ3"


def test_identically_named_lines_do_not_make_a_row_ambiguous():
    """ULVR returns four rows all named UNILEVER PLC, so the name separates nothing.

    A first version of `pick` scored names and refused ties -- which looked right on EWG
    and would have dropped Unilever. The venue's exchCode is the discriminator.
    """
    from pricedb.universe.figi import pick

    matches = [
        _m("UNILEVER PLC", "BBG000C0M876", "LN"),
        _m("UNILEVER PLC", "BBG000N8V9H4", "XL"),
        _m("UNILEVER PLC", "BBG000N8V9H4", "E1"),
        _m("UNILEVER PLC", "BBG000N8XT79", "EU"),
    ]
    chosen, reason = pick(matches, "Unilever", mic="XLON")
    assert reason is None
    assert chosen["compositeFIGI"] == "BBG000C0M876"


def test_a_name_suffix_cannot_outvote_the_venue():
    """The UTG false positive: `UNITE GROUP PLC` (E1) outscored `UNITE GROUP PLC/THE` (LN).

    Name-first scoring called the seed wrong when it was right, which is how an audit
    comes to over-report. Filtering to LN first makes the suffix irrelevant.
    """
    from pricedb.universe.figi import pick

    matches = [
        _m("UNITE GROUP PLC/THE", "BBG000BWQ506", "LN"),
        _m("UNITE GROUP PLC/THE", "BBG000JR06Q7", "XL"),
        _m("UNITE GROUP PLC", "BBG000JR06Q7", "E1"),
        _m("UNITE GROUP PLC/THE", "BBG000JR2KQ4", "EU"),
    ]
    chosen, reason = pick(matches, "Unite Group", mic="XLON")
    assert reason is None
    assert chosen["compositeFIGI"] == "BBG000BWQ506"


def test_one_listing_described_twice_is_not_a_choice():
    """XL and E1 commonly share a composite FIGI; collapsing them avoids a false tie."""
    from pricedb.universe.figi import pick

    matches = [_m("ACME PLC", "BBG000000001", "GT"), _m("ACME PLC", "BBG000000001", "GY")]
    chosen, reason = pick(matches, None, mic="XETR")
    assert reason is None and chosen["compositeFIGI"] == "BBG000000001"


def test_a_ticker_that_resolves_nowhere_on_the_venue_is_refused():
    """Guessing from another venue's line is exactly the EWG failure."""
    from pricedb.universe.figi import pick

    chosen, reason = pick(
        [_m("ISHARES MSCI GERMANY ETF", "BBG003P7WFC8", "EU", "ETP")], "Eurowag",
        mic="XLON",
    )
    assert chosen is None and reason == "no_listing_on_venue"


def test_two_different_securities_on_one_venue_fall_back_to_the_name():
    from pricedb.universe.figi import pick

    matches = [_m("ARCHER-DANIELS-MIDLAND CO", "BBG000N7QPZ6", "LN"),
               _m("ADMIRAL GROUP PLC", "BBG000PG2G17", "LN")]
    chosen, reason = pick(matches, "Admiral Group", mic="XLON")
    assert reason is None and chosen["compositeFIGI"] == "BBG000PG2G17"


def test_two_same_venue_securities_scoring_alike_are_refused():
    from pricedb.universe.figi import pick

    matches = [_m("ACME CORP A", "BBG000000001", "LN"),
               _m("ACME CORP B", "BBG000000002", "LN")]
    chosen, reason = pick(matches, "Acme Corp", mic="XLON")
    assert chosen is None and reason.startswith("ambiguous")


def test_an_unknown_mic_falls_back_to_the_name_alone():
    """No code list for a venue must not mean "reject everything" -- only "be careful"."""
    from pricedb.universe.figi import pick

    chosen, reason = pick([_m("ACME PLC", "BBG000000001", "ZZ")], "Acme", mic="XZZZ")
    assert reason is None and chosen["compositeFIGI"] == "BBG000000001"


def test_no_matches_is_reported_as_no_figi():
    from pricedb.universe.figi import pick

    assert pick([], "Anything", mic="XLON") == (None, "no_figi")


def test_every_seeded_mic_has_a_venue_code():
    """A missing MIC silently disables the venue filter, which is how this bug worked."""
    import csv

    from pricedb.universe.mics import VENUE_EXCH_CODES

    mics = {r["mic"] for r in csv.DictReader(open("seed/universe.csv"))}
    assert not (mics - set(VENUE_EXCH_CODES)), "seeded MIC with no exchCode mapping"
