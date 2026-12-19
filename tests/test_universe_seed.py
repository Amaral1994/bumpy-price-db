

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
    chosen, reason = pick(matches, "Eurowag")
    assert reason is None
    assert chosen["compositeFIGI"] == "BBG012V9MKQ3"


def test_the_shaftesbury_case():
    from pricedb.universe.figi import pick

    matches = [
        _m("AMUND CAC 40 DAILY -1X INVER", "BBG000BM9BB2", "XL", "ETP"),
        _m("AMUND CAC 40 DAILY -1X INVER", "BBG000BM9BB2", "E1", "ETP"),
        _m("SHAFTESBURY CAPITAL PLC", "BBG000QGZPH3", "LN", "REIT"),
    ]
    chosen, _ = pick(matches, "Shaftesbury Capital")
    assert chosen["compositeFIGI"] == "BBG000QGZPH3"


def test_corporate_form_noise_does_not_sink_a_real_match():
    from pricedb.universe.figi import pick

    chosen, reason = pick([_m("UNILEVER PLC", "BBG000C0M876", "LN")], "Unilever")
    assert reason is None and chosen["compositeFIGI"] == "BBG000C0M876"


def test_nothing_resembling_the_name_is_left_unresolved():
    """Better an unresolved.csv entry than a confidently wrong immutable key."""
    from pricedb.universe.figi import pick

    chosen, reason = pick([_m("ISHARES MSCI GERMANY ETF", "BBG003P7WFC8", "EU", "ETP")],
                          "Eurowag")
    assert chosen is None
    assert reason is not None and reason.startswith("name_mismatch")


def test_two_different_securities_scoring_alike_are_refused():
    from pricedb.universe.figi import pick

    matches = [_m("ACME CORP A", "BBG000000001", "LN"),
               _m("ACME CORP B", "BBG000000002", "LN")]
    chosen, reason = pick(matches, "Acme Corp")
    assert chosen is None and reason.startswith("ambiguous")


def test_one_match_with_no_name_to_check_is_still_accepted():
    """A single candidate is unambiguous; only a choice needs a discriminator."""
    from pricedb.universe.figi import pick

    chosen, reason = pick([_m("WHATEVER PLC", "BBG000000003", "LN")], None)
    assert reason is None and chosen["compositeFIGI"] == "BBG000000003"
    assert pick([_m("A", "BBG1", "LN"), _m("B", "BBG2", "LN")], None) == (
        None, "ambiguous:no_name")


def test_no_matches_is_reported_as_no_figi():
    from pricedb.universe.figi import pick

    assert pick([], "Anything") == (None, "no_figi")
