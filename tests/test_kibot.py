"""The Kibot adapter.

The interesting risks here are not parsing. They are the three the handover was written to
stop, each of which fails by producing plausible numbers rather than an error:

* **errors arrive as HTTP 200**, so anything that trusts a status code reads an error
  message as a price series;
* **row counts differ between variants**, so a join on index silently shifts one series
  against another;
* **the split factor read off the overnight price jump is wrong** — "1-for-13" for a
  1-for-15, because the stock moved 13% that day too.

Plus two corrections this module makes to the handover's own reference snippet: it pairs
the *fully* adjusted variant with unadjusted, which mixes dividends into the ratio, and it
detects reverse splits only.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from pricedb.models import SourceCurrency
from pricedb.sources.base import SourceError, TemporarySourceError
from pricedb.sources.kibot import (
    KibotSource,
    classify,
    derive_splits,
    is_error,
    parse_csv,
    ratio_anomalies,
    ratio_series,
    response_code,
)


def rows(*triples) -> list[dict[str, object]]:
    """`(iso_date, close, volume)` -> parsed-row shape."""
    return [
        {
            "date": date.fromisoformat(d),
            "open": D(str(c)),
            "high": D(str(c)),
            "low": D(str(c)),
            "close": D(str(c)),
            "volume": v,
        }
        for d, c, v in triples
    ]


def series(start: str, closes: list[str]) -> list[dict[str, object]]:
    """One row per weekday from `start`, with the given closes.

    Split detection compares the ratio's *level* either side of a candidate date, so a
    fixture needs real sessions on both sides -- a three-row series cannot express
    "the level changed and stayed changed", which is the thing being tested.
    """
    day, out = date.fromisoformat(start), []
    for close in closes:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        out.append(
            {
                "date": day,
                "open": D(close),
                "high": D(close),
                "low": D(close),
                "close": D(close),
                "volume": 1000,
            }
        )
        day += timedelta(days=1)
    return out


def fake_source(bodies: dict[str, str], **kw) -> KibotSource:
    """A KibotSource whose transport returns a canned body per variant flag."""
    calls: list[str] = []

    def opener(url: str, timeout: float) -> str:
        calls.append(url)
        if "unadjusted=1" in url:
            return bodies["unadjusted"]
        if "splitadjusted=1" in url:
            return bodies["split"]
        return bodies["adjusted"]

    src = KibotSource(
        "guest", "guest", pause=0, base_delay=0, opener=opener, sleeper=lambda _: None, **kw
    )
    src.calls = calls          # type: ignore[attr-defined]
    return src


# ------------------------------------------------------------ errors are HTTP 200 ---
@pytest.mark.parametrize(
    "body",
    [
        "404 Symbol Not Found",
        "402 Unauthorized. 'guest' account is not authorized for X",
        "400 Bad Request. Invalid Period.",
        "403 Login Failed",
        "429 data budget exceeded",
        "401 Not Logged In",
    ],
)
def test_error_bodies_are_detected_without_a_status_code(body):
    assert is_error(body)
    assert response_code(body) == body[:3]


def test_a_price_row_is_not_mistaken_for_a_status_code():
    """`12/26/2026,...` starts with digits; the slash at index 2 is what saves it."""
    assert not is_error("12/26/2026,1.0,2.0,0.5,1.5,1000")
    assert response_code("12/26/2026,1.0,2.0,0.5,1.5,1000") is None


def test_an_empty_body_is_neither_an_error_nor_data():
    """It is the silent failure the body log exists for, so it must not read as success."""
    assert response_code("") is None
    assert not is_error("")


def test_200_is_not_an_error():
    assert not is_error("200 OK")


def test_permanent_and_retryable_errors_are_told_apart():
    assert isinstance(classify("404 Symbol Not Found"), SourceError)
    assert not isinstance(classify("404 Symbol Not Found"), TemporarySourceError)
    assert isinstance(classify("429 data budget"), TemporarySourceError)
    assert isinstance(classify("401 Not Logged In"), TemporarySourceError)


def test_403_is_split_by_its_message():
    """`Login Failed` aborts; `Connection limit exceeded` is worth a backoff."""
    assert not isinstance(classify("403 Login Failed"), TemporarySourceError)
    assert isinstance(classify("403 Connection limit exceeded"), TemporarySourceError)


def test_login_accepts_407_already_logged_in():
    """A prior session inside the 20-minute idle window is not a failure."""
    src = fake_source({}, )
    src._opener = lambda url, timeout: "407 Already logged in for 3 minutes as 'guest'"
    assert src.login().startswith("407")


def test_login_still_rejects_bad_credentials():
    src = fake_source({})
    src._opener = lambda url, timeout: "403 Login Failed"
    with pytest.raises(SourceError):
        src.login()


def test_a_retryable_error_is_retried_then_gives_up():
    attempts = []

    def opener(url, timeout):
        attempts.append(url)
        return "429 data budget exceeded"

    src = KibotSource(opener=opener, pause=0, base_delay=0, sleeper=lambda _: None,
                      attempts=3)
    with pytest.raises(TemporarySourceError):
        src.fetch_variant("AAPL", "unadjusted")
    assert len(attempts) == 3


def test_a_permanent_error_is_not_retried():
    attempts = []

    def opener(url, timeout):
        attempts.append(url)
        return "404 Symbol Not Found"

    src = KibotSource(opener=opener, pause=0, base_delay=0, sleeper=lambda _: None,
                      attempts=4)
    with pytest.raises(SourceError):
        src.fetch_variant("NOPE", "unadjusted")
    assert len(attempts) == 1


def test_an_empty_response_raises_rather_than_returning_no_rows():
    src = KibotSource(opener=lambda u, t: "", pause=0, base_delay=0,
                      sleeper=lambda _: None)
    with pytest.raises(SourceError, match="no parseable rows"):
        src.fetch_variant("AAPL", "unadjusted")


# ------------------------------------------------------------------------ parsing ---
def test_parses_headerless_mmddyyyy_csv():
    body = "12/24/2026,1.10,1.20,1.05,1.15,5000\n12/26/2026,1.15,1.30,1.10,1.25,6000\n"
    out = parse_csv(body)
    assert [r["date"] for r in out] == [date(2026, 12, 24), date(2026, 12, 26)]
    assert out[0]["close"] == D("1.15")
    assert out[1]["volume"] == 6000


def test_unusable_prices_become_none_rather_than_crashing():
    out = parse_csv("12/24/2026,0,1.20,1.05,-3,abc\n")
    assert out[0]["open"] is None and out[0]["close"] is None
    assert out[0]["volume"] is None


def test_no_credentials_appear_in_a_parsed_row():
    """Guards against a login body ever being parsed as data."""
    assert parse_csv("200 OK\nguesttick,1/1/2014,tickbidask,stocks\n") == []


# ------------------------------------------------- the join is on date, not index ---
def test_history_joins_variants_on_date_not_row_index():
    """ASTR's shape: unadjusted carries pre-merger rows the split series does not.

    A join on row index would pair 2021-07-01's split-adjusted close with the shell's
    2020-10-06 volume and produce a series that still looks like prices.
    """
    src = fake_source(
        {
            "unadjusted": (
                "10/06/2020,10.00,10.00,10.00,10.00,100\n"
                "10/07/2020,10.00,10.00,10.00,10.00,200\n"
                "07/01/2021,0.70,0.70,0.70,0.70,900\n"
            ),
            "split": "07/01/2021,10.50,10.50,10.50,10.50,60\n",
            "adjusted": "07/01/2021,9.90,9.90,9.90,9.90,60\n",
        }
    )
    bars = src.get_daily_history("ASTR")
    assert len(bars) == 1
    assert bars[0].trade_date == date(2021, 7, 1)
    assert bars[0].close == D("10.50")           # split-adjusted
    assert bars[0].adj_close == D("9.90")        # splits + dividends
    assert bars[0].volume == 900                 # from UNADJUSTED, not 60


def test_volume_comes_from_the_unadjusted_series():
    """The adjusted feed divides pre-split volume by the ratio (handover trap 1)."""
    src = fake_source(
        {
            "unadjusted": "01/02/2020,10.00,10.00,10.00,10.00,15000\n",
            "split": "01/02/2020,2.50,2.50,2.50,2.50,1000\n",
            "adjusted": "01/02/2020,2.40,2.40,2.40,2.40,1000\n",
        }
    )
    assert src.get_daily_history("X")[0].volume == 15000


def test_three_variants_are_fetched_once_and_reused():
    """`get_daily_history` then `get_corporate_actions` must cost 3 requests, not 5."""
    body = "01/02/2020,1,1,1,1,10\n"
    src = fake_source({"unadjusted": body, "split": body, "adjusted": body})
    src.get_daily_history("X")
    src.get_corporate_actions("X")
    assert len(src.calls) == 3          # type: ignore[attr-defined]


def test_a_row_without_a_close_is_not_a_row():
    src = fake_source(
        {
            "unadjusted": "01/02/2020,1,1,1,1,10\n01/03/2020,1,1,1,1,10\n",
            "split": "01/02/2020,1,1,1,,10\n01/03/2020,1,1,1,2,10\n",
            "adjusted": "01/03/2020,1,1,1,2,10\n",
        }
    )
    assert [b.trade_date for b in src.get_daily_history("X")] == [date(2020, 1, 3)]


# ------------------------------------------------------------------------ splits ---
def test_reverse_split_is_derived_exactly_from_the_ratio():
    """ASTR: ratio exactly 15.0 up to 2023-09-13, 1.0 from 2023-09-14 -> 1-for-15.

    The price-jump method gave "1-for-13" here because the stock also fell 13% that day.
    """
    unadj = series("2023-09-01", ["0.20"] * 8 + ["2.61"] * 8)
    split = series("2023-09-01", ["3.00"] * 8 + ["2.61"] * 8)
    out = derive_splits(split, unadj)
    assert len(out) == 1
    assert out[0].ex_date == unadj[8]["date"]
    assert out[0].ratio == pytest.approx(D(1) / D(15), rel=D("1e-6"))


def test_forward_split_is_derived_too():
    """The handover's snippet misses this: a 4-for-1 makes the ratio RISE, 0.25 -> 1.0.

    Its test is `prev > 1.05 and now < 1.05`, which assumes the ratio falls to 1.0 from
    above. True for a reverse split, backwards for a forward one -- and AAPL, the symbol
    the handover verified coverage against, has five forward splits.
    """
    unadj = series("2020-08-17", ["500.00"] * 8 + ["125.00"] * 8)
    split = series("2020-08-17", ["125.00"] * 16)
    out = derive_splits(split, unadj)
    assert len(out) == 1
    assert out[0].ex_date == unadj[8]["date"]
    assert out[0].ratio == pytest.approx(D(4), rel=D("1e-6"))


def test_several_splits_in_one_series_are_all_found():
    """Two 2-for-1s, far enough apart to be separable. See `SPLIT_WINDOW`."""
    unadj = series("2010-01-04", ["80.00"] * 10 + ["40.00"] * 10 + ["20.00"] * 10)
    split = series("2010-01-04", ["20.00"] * 30)
    out = derive_splits(split, unadj)
    assert [a.ex_date for a in out] == [unadj[10]["date"], unadj[20]["date"]]
    assert all(a.ratio == pytest.approx(D(2), rel=D("1e-6")) for a in out)


def test_a_one_session_close_disagreement_is_not_reported_as_a_split():
    """Measured on ASTR: the ratio is exactly 15.00000 except on two sessions a year.

    2021-11-26, the half session after US Thanksgiving, reads 14.46714 -- split-adjusted
    closes 162.9 where 15x unadjusted would be 168.9 -- then returns to 15.0 the next
    session. A point-to-point comparison called that two splits (one down, one back up);
    across the series it invented four. This is handover trap 4 surfacing as fake
    corporate actions.
    """
    unadj = series("2021-11-15", ["10.46"] * 5 + ["11.26"] + ["11.10"] * 5)
    split = series("2021-11-15", ["156.90"] * 5 + ["162.90"] + ["166.50"] * 5)
    assert derive_splits(split, unadj) == []


def test_that_same_disagreement_is_still_counted_and_reported():
    """Not corrected and not hidden: a reader should know the variants failed to agree."""
    unadj = series("2021-11-15", ["10.46"] * 5 + ["11.26"] + ["11.10"] * 5)
    split = series("2021-11-15", ["156.90"] * 5 + ["162.90"] + ["166.50"] * 5)
    notes = ratio_anomalies(ratio_series(split, unadj))
    assert any("disagree about the close" in n for n in notes)


def test_a_dividend_payer_yields_no_phantom_splits():
    """Why the split-only variant is paired with unadjusted and not the fully adjusted one.

    The fully adjusted series drifts against unadjusted at every ex-date. Pairing it the
    way the handover's snippet does would read each of those steps as a split; ASTR only
    looked clean because Astra never paid a dividend.
    """
    unadj = series("2020-01-02", ["100.00"] * 16)
    # split-only: no split ever happened, so it tracks unadjusted exactly.
    split = series("2020-01-02", ["100.00"] * 16)
    # fully adjusted: steps down before an ex-dividend date and up across it.
    fully = series("2020-01-02", ["97.00"] * 8 + ["100.00"] * 8)
    assert derive_splits(split, unadj) == []
    assert len(derive_splits(fully, unadj)) == 1      # the trap, for contrast


def test_no_overlapping_dates_is_reported_not_silently_empty():
    unadj = rows(("2020-01-02", "1", 1))
    split = rows(("2021-01-04", "1", 1))
    assert derive_splits(split, unadj) == []
    assert ratio_anomalies(ratio_series(split, unadj)) == [
        "no overlapping dates between the variants"
    ]


def test_a_ratio_that_does_not_end_at_one_is_flagged():
    """The newest rows need no adjustment; anything else means mismatched variants."""
    unadj = series("2020-01-02", ["10.00"] * 6)
    split = series("2020-01-02", ["30.00"] * 6)
    assert "ratio ends at 3, not 1.0" in ratio_anomalies(ratio_series(split, unadj))[0]


def test_a_clean_series_has_no_anomalies():
    unadj = series("2020-01-02", ["10.00", "11.00", "10.50", "10.80", "11.20", "11.10"])
    split = series("2020-01-02", ["10.00", "11.00", "10.50", "10.80", "11.20", "11.10"])
    assert ratio_anomalies(ratio_series(split, unadj)) == []


# -------------------------------------------------------------------- the rest ----
def test_source_currency_is_always_usd_major():
    assert KibotSource().get_source_currency("AAPL") == SourceCurrency("USD", "major")


def test_intraday_and_quotes_refuse_rather_than_returning_nothing():
    src = KibotSource()
    with pytest.raises(SourceError, match="daily-only"):
        src.get_intraday_bars(["AAPL"])
    with pytest.raises(SourceError, match="no quote endpoint"):
        src.get_quotes(["AAPL"])


def test_credentials_go_on_every_request_and_no_session_is_held():
    body = "01/02/2020,1,1,1,1,10\n"
    src = fake_source({"unadjusted": body, "split": body, "adjusted": body})
    src.get_daily_history("X")
    assert all("user=guest" in u and "password=guest" in u
               for u in src.calls)                     # type: ignore[attr-defined]
    assert not any("action=login" in u for u in src.calls)   # type: ignore[attr-defined]


def test_period_is_never_sent_alongside_startdate():
    """`period` is silently ignored when `startdate` is present, so only one is sent."""
    body = "01/02/2020,1,1,1,1,10\n"
    src = fake_source({"unadjusted": body, "split": body, "adjusted": body})
    src.fetch_variant("X", "unadjusted")
    url = src.calls[0]                                 # type: ignore[attr-defined]
    assert "startdate=" in url and "period=" not in url


def test_a_windowed_fetch_is_not_cached_as_the_whole_history():
    """A bounded request must not poison the cache the archive reads for full bodies."""
    body = "01/02/2020,1,1,1,1,10\n"
    src = fake_source({"unadjusted": body, "split": body, "adjusted": body})
    src.fetch_variant("X", "unadjusted", start=date(2020, 1, 1), end=date(2020, 1, 31))
    assert ("X", "unadjusted") not in src.raw
    src.fetch_variant("X", "unadjusted")
    assert ("X", "unadjusted") in src.raw


def test_an_unknown_variant_is_refused():
    with pytest.raises(SourceError, match="unknown Kibot variant"):
        KibotSource().fetch_variant("AAPL", "splitadjusted")
