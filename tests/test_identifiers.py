from pricedb.identifiers import figi_valid, isin_valid


def test_isin_accepts_known_good():
    for isin in ("US0378331005", "NL0010273215", "FR0000121014", "IE00B4L5Y983",
                 "IT0003132476", "US78462F1030"):
        assert isin_valid(isin), isin


def test_isin_rejects_malformed():
    for bad in (None, "", "US037833100", "US03783310055", "0S0378331005",
                "US037833100X", "NET000PLEN01"):
        assert not isin_valid(bad), bad


def test_isin_rejects_wrong_check_digit():
    # US0378331005 is Apple; every *other* final digit must fail.
    good = "US0378331005"
    assert isin_valid(good)
    for d in "0123456789":
        if d != good[-1]:
            assert not isin_valid(good[:-1] + d), d


def test_figi_valid():
    for good in ("BBG000B9XRY4", "BBG001T5K109", "BBG00PQQJ374"):
        assert figi_valid(good), good
    for bad in (
        None, "",
        "BBG000B9XRY",       # too short
        "XXX000B9XRY4",      # wrong prefix
        "BBG000B9XRYA",      # check digit must be numeric
        "BBG000B9ARY4",      # vowel in the body
    ):
        assert not figi_valid(bad), bad
