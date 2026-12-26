"""The private Kibot archive.

Two properties carry the whole licence posture, and both are the kind that would stay
green while being quietly wrong:

* the archive must **refuse the served bucket**, because a misconfigured `R2_RAW_BUCKET`
  would put unservable data one handler away from `/v1/history`;
* it archives by **symbol, not slug**, because `ASTR` and `CBSX` have no FIGI of either
  kind and so cannot have a slug at all.

The rest is about the forensic trail: the bytes stored are the bytes Kibot sent, and the
variant row-count delta is reported rather than interpreted.
"""

from __future__ import annotations

import gzip
import json
from decimal import Decimal as D

import pytest

from pricedb.archive import (
    archive_symbol,
    archived_symbols,
    assert_private,
    key_meta,
    key_variant,
    run,
)
from pricedb.sources.kibot import KibotSource
from pricedb.storage import LocalStore

# ASTR's measured shape, 26 Dec 2026. `unadjusted` and `split` BOTH carry the pre-merger
# SPAC shell -- a flat $10.00 raw, $150.00 split-adjusted -- and it is the **fully
# adjusted** variant that begins at the merger. The handover reads the other way round,
# which is why these fixtures spell it out. The ratio is exactly 15 until the 1-for-15.
UNADJUSTED = (
    "10/06/2020,10.00,10.00,10.00,10.00,200000\n"
    "10/07/2020,10.00,10.00,10.00,10.00,12302\n"
    "09/13/2023,0.1664,0.1664,0.1664,0.1664,6423629\n"
    "09/14/2023,2.136,2.136,2.136,2.136,372632\n"
)
SPLIT = (
    "10/06/2020,150.00,150.00,150.00,150.00,13333\n"
    "10/07/2020,150.00,150.00,150.00,150.00,820\n"
    "09/13/2023,2.496,2.496,2.496,2.496,428242\n"
    "09/14/2023,2.136,2.136,2.136,2.136,372632\n"
)
ADJUSTED = (
    "09/13/2023,2.496,2.496,2.496,2.496,428242\n"
    "09/14/2023,2.136,2.136,2.136,2.136,372632\n"
)


def fake_source(bodies=None, **kw) -> KibotSource:
    bodies = bodies or {"unadjusted": UNADJUSTED, "split": SPLIT, "adjusted": ADJUSTED}

    def opener(url: str, timeout: float) -> str:
        if "unadjusted=1" in url:
            return bodies["unadjusted"]
        if "splitadjusted=1" in url:
            return bodies["split"]
        return bodies["adjusted"]

    return KibotSource(
        "guest", "guest", pause=0, base_delay=0, opener=opener,
        sleeper=lambda _: None, **kw,
    )


# ----------------------------------------------------- the bucket must be private ---
class _Bucketed:
    """Minimal stand-in for R2Store: what matters here is that it has a `bucket`."""

    def __init__(self, bucket: str) -> None:
        self.bucket = bucket

    def put(self, key, body, *, content_type, content_encoding=None):  # pragma: no cover
        raise AssertionError("should never be reached in these tests")

    def list(self, prefix):  # pragma: no cover
        return []


def test_archiving_into_the_served_bucket_is_refused(monkeypatch):
    monkeypatch.setenv("R2_BUCKET", "bumpy-prices")
    with pytest.raises(RuntimeError, match="Pages function is bound to"):
        assert_private(_Bucketed("bumpy-prices"))


def test_a_different_bucket_is_allowed(monkeypatch):
    monkeypatch.setenv("R2_BUCKET", "bumpy-prices")
    assert assert_private(_Bucketed("bumpy-kibot-raw")) is None


def test_a_local_directory_is_allowed(monkeypatch, tmp_path):
    """A folder on one of the two licensed machines is in scope; a served bucket is not."""
    monkeypatch.setenv("R2_BUCKET", "bumpy-prices")
    assert assert_private(LocalStore(tmp_path)) is None


def test_run_checks_the_bucket_before_making_any_request(monkeypatch):
    monkeypatch.setenv("R2_BUCKET", "bumpy-prices")
    with pytest.raises(RuntimeError):
        run(["ASTR"], store=_Bucketed("bumpy-prices"), source=fake_source())


# --------------------------------------------------------------------- the writes ---
def test_archives_three_variants_and_a_meta(tmp_path):
    store = LocalStore(tmp_path)
    res = archive_symbol(fake_source(), store, "astr")

    assert res.status == "ok"
    assert res.symbol == "ASTR"          # keyed by symbol, upper-cased
    for variant in ("unadjusted", "split", "adjusted"):
        assert store.exists(key_variant("ASTR", variant))
    assert store.exists(key_meta("ASTR"))


def test_the_stored_bytes_are_the_bytes_kibot_sent(tmp_path):
    """Not a re-serialisation: the raw body is the stable record, so it is kept verbatim."""
    store = LocalStore(tmp_path)
    archive_symbol(fake_source(), store, "ASTR")
    stored = gzip.decompress(store.get(key_variant("ASTR", "unadjusted"))).decode()
    assert stored == UNADJUSTED


def test_re_archiving_an_unchanged_series_produces_identical_bytes(tmp_path):
    """Deterministic gzip, so an unchanged archive is byte-comparable across runs."""
    a, b = LocalStore(tmp_path / "a"), LocalStore(tmp_path / "b")
    archive_symbol(fake_source(), a, "ASTR")
    archive_symbol(fake_source(), b, "ASTR")
    assert a.get(key_variant("ASTR", "split")) == b.get(key_variant("ASTR", "split"))


def test_meta_records_the_licence_and_that_it_is_not_served(tmp_path):
    store = LocalStore(tmp_path)
    archive_symbol(fake_source(), store, "ASTR")
    meta = json.loads(store.get(key_meta("ASTR")))
    assert meta["served"] is False
    assert "Redistribution forbidden" in meta["licence"]
    assert meta["source"] == "kibot"


def test_meta_records_per_variant_rows_and_dates(tmp_path):
    store = LocalStore(tmp_path)
    archive_symbol(fake_source(), store, "ASTR")
    meta = json.loads(store.get(key_meta("ASTR")))
    assert meta["variants"]["unadjusted"]["rows"] == 4
    assert meta["variants"]["split"]["rows"] == 4
    assert meta["variants"]["adjusted"]["rows"] == 2
    assert meta["variants"]["unadjusted"]["first_date"] == "2020-10-06"
    assert meta["variants"]["split"]["first_date"] == "2020-10-06"
    assert meta["variants"]["adjusted"]["first_date"] == "2023-09-13"


def test_meta_keeps_a_body_prefix_for_every_variant(tmp_path):
    """Errors are HTTP 200, so the body is the only record of what actually came back."""
    store = LocalStore(tmp_path)
    archive_symbol(fake_source(), store, "ASTR")
    meta = json.loads(store.get(key_meta("ASTR")))
    assert meta["variants"]["split"]["body_prefix"].startswith("10/06/2020,150.00,")


def test_the_derived_split_lands_in_meta(tmp_path):
    store = LocalStore(tmp_path)
    archive_symbol(fake_source(), store, "ASTR")
    meta = json.loads(store.get(key_meta("ASTR")))
    assert len(meta["splits"]) == 1
    assert meta["splits"][0]["ex_date"] == "2023-09-14"
    assert meta["splits"][0]["ratio"].startswith("0.0666")      # 1-for-15


def test_the_short_variant_is_named_rather_than_assumed(tmp_path):
    """It is the FULLY ADJUSTED series that starts at the merger, not the split-adjusted one.

    The handover's wording invites the opposite conclusion, and a first version of
    `get_daily_history` relied on it -- claiming the SPAC shell was excluded for free when
    it is in fact served under both other variants at 15x the cash-trust price. So the
    check compares every variant against the longest and says which one is short.
    """
    store = LocalStore(tmp_path)
    res = archive_symbol(fake_source(), store, "ASTR")
    note = next(n for n in res.checks if n.startswith("adjusted is"))
    assert "2 row(s) shorter" in note
    assert "predecessor entity" in note
    assert "HISTORY_FLOOR" in note
    # ...and nothing claims unadjusted or split is the short one.
    assert not any(n.startswith(("unadjusted is", "split is")) for n in res.checks)


def test_the_spac_shell_is_not_silently_dropped_from_history(tmp_path):
    """Rule 4's lesson, restated: a predecessor entity must be excluded deliberately."""
    bars = fake_source().get_daily_history("ASTR")
    assert bars[0].trade_date.year == 2020          # the shell is present
    assert bars[0].close == D("150")                # at 15x the $10 trust price
    assert bars[0].adj_close is None                # adjusted series does not reach it
    assert bars[0].volume == 200000                 # volume from UNADJUSTED, not 13333


def test_a_clean_symbol_reports_no_checks(tmp_path):
    body = "01/02/2020,1,1,1,1,10\n01/03/2020,1,1,1,1,10\n"
    store = LocalStore(tmp_path)
    res = archive_symbol(
        fake_source({"unadjusted": body, "split": body, "adjusted": body}), store, "X"
    )
    assert res.checks == []


# ------------------------------------------------------------------ resume & rule 12 ---
def test_resume_derives_from_the_store_not_a_state_file(tmp_path):
    store = LocalStore(tmp_path)
    archive_symbol(fake_source(), store, "ASTR")
    assert archived_symbols(store) == {"ASTR"}

    src = fake_source()
    run(["ASTR"], store=store, source=src)
    assert src.raw == {}          # nothing re-fetched


def test_no_resume_refetches(tmp_path):
    store = LocalStore(tmp_path)
    archive_symbol(fake_source(), store, "ASTR")
    src = fake_source()
    run(["ASTR"], store=store, source=src, resume=False)
    assert src.raw != {}


def test_a_half_written_symbol_is_retried(tmp_path):
    """`meta.json` is written last, so its absence means the symbol did not finish."""
    store = LocalStore(tmp_path)
    archive_symbol(fake_source(), store, "ASTR")
    store.delete(key_meta("ASTR"))
    assert archived_symbols(store) == set()


def test_one_failing_symbol_does_not_stop_the_rest(tmp_path):
    """Rule 12. CBSX is the real case: 404 at Kibot, while ASTR returns."""

    def opener(url: str, timeout: float) -> str:
        if "symbol=CBSX" in url:
            return "404 Symbol Not Found"
        if "unadjusted=1" in url:
            return UNADJUSTED
        return SPLIT

    src = KibotSource("guest", "guest", pause=0, base_delay=0, opener=opener,
                      sleeper=lambda _: None)
    results = run(["CBSX", "ASTR"], store=LocalStore(tmp_path), source=src)

    assert [(r.symbol, r.status) for r in results] == [
        ("CBSX", "failed"), ("ASTR", "ok"),
    ]
    assert "404" in results[0].error


def test_a_failed_symbol_writes_nothing(tmp_path):
    store = LocalStore(tmp_path)
    src = KibotSource("guest", "guest", pause=0, base_delay=0,
                      opener=lambda u, t: "404 Symbol Not Found",
                      sleeper=lambda _: None)
    run(["CBSX"], store=store, source=src)
    assert store.list("kibot/") == []


def test_no_slug_is_needed_anywhere(tmp_path):
    """The point of the whole module: ASTR has no FIGI, so it can never have a slug."""
    store = LocalStore(tmp_path)
    archive_symbol(fake_source(), store, "ASTR")
    assert all(obj.key.startswith("kibot/ASTR/") for obj in store.list("kibot/"))
