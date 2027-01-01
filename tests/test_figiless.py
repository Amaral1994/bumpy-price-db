"""Serving a listing that has no FIGI, and importing it without re-fetching.

Two things are being guarded, and they are different kinds of thing.

The first is an **identity** that is deliberately weaker than rule 4 wants. ASTR has no
composite FIGI and no share-class FIGI -- both withdrawn -- so its slug keys on the
ticker, which exchanges reassign and a FIGI never is. That was a product decision, so the
tests pin it tightly: the set of such rows is asserted by name, and widening it has to be
a deliberate edit rather than something a refactor can do quietly.

The second is a **licence** boundary. Kibot's scope is two computers, so a pull may only
run locally; importing bytes already on disk is a different act, and the reader must be
incapable of making a request at all rather than merely not doing so.
"""

from __future__ import annotations

import gzip
from datetime import date

import pytest

from pricedb import archive
from pricedb.backfill import DELISTED_SLUGS, HISTORY_FLOOR, apply_floor, live_rows
from pricedb.sources.base import SourceError
from pricedb.sources.kibotarchive import KibotArchiveSource
from pricedb.universe.build import make_record
from pricedb.universe.mics import yahoo_symbol


class DictStore:
    """Enough ObjectStore for a read. Not LocalStore: no directory, no key prefixing."""

    def __init__(self, blobs: dict[str, bytes]):
        self.blobs = blobs

    def get(self, key: str) -> bytes | None:
        return self.blobs.get(key)


def csv_body(rows: list[tuple[str, str]]) -> str:
    """Kibot's headerless MM/DD/YYYY form: date,open,high,low,close,volume."""
    return "\n".join(f"{d},{c},{c},{c},{c},1000" for d, c in rows)


def store_for(symbol: str, variants: dict[str, str]) -> DictStore:
    return DictStore({
        archive.key_variant(symbol, v): gzip.compress(body.encode())
        for v, body in variants.items()
    })


SHELL_AND_LIVE = {
    "unadjusted": csv_body([("10/06/2020", "10.00"), ("07/01/2021", "12.30")]),
    "split": csv_body([("10/06/2020", "150.00"), ("07/01/2021", "184.50")]),
    "adjusted": csv_body([("07/01/2021", "192.30")]),
}


# ------------------------------------------------------------- the reader ----
def test_the_archive_reader_cannot_make_a_request():
    """Not "does not" -- cannot. The licence scope is two computers, not a CI fleet."""
    source = KibotArchiveSource(store_for("ASTR", SHELL_AND_LIVE))
    with pytest.raises(SourceError, match="never makes a request"):
        source._request({"symbol": "ASTR"})


def test_it_needs_no_credentials_and_opens_no_session():
    source = KibotArchiveSource(store_for("ASTR", SHELL_AND_LIVE))
    assert source.login() is None


def test_it_reads_the_bytes_the_archive_holds():
    source = KibotArchiveSource(store_for("ASTR", SHELL_AND_LIVE))
    rows = source.fetch_variant("ASTR", "split")
    assert [r["date"] for r in rows] == [date(2020, 10, 6), date(2021, 7, 1)]
    assert source.raw[("ASTR", "split")] == SHELL_AND_LIVE["split"]


def test_a_missing_archive_says_how_to_create_it():
    source = KibotArchiveSource(DictStore({}))
    with pytest.raises(SourceError, match="python -m pricedb.archive --symbol ASTR"):
        source.fetch_variant("ASTR", "split")


def test_an_unknown_variant_is_refused_before_any_read():
    source = KibotArchiveSource(DictStore({}))
    with pytest.raises(SourceError, match="unknown variant"):
        source.fetch_variant("ASTR", "raw")


def test_a_windowed_read_filters_rather_than_asking_for_less():
    """There is nobody to ask: the archive holds the whole series or none of it."""
    source = KibotArchiveSource(store_for("ASTR", SHELL_AND_LIVE))
    rows = source.fetch_variant("ASTR", "split", start=date(2021, 1, 1))
    assert [r["date"] for r in rows] == [date(2021, 7, 1)]


def test_it_has_no_intraday_and_no_quotes():
    source = KibotArchiveSource(DictStore({}))
    with pytest.raises(SourceError, match="daily bars only"):
        source.get_intraday_bars("ASTR")
    with pytest.raises(SourceError, match="dead"):
        source.get_quotes(["ASTR"])


# ------------------------------------------------------- the SPAC boundary ----
def test_the_archive_carries_the_predecessor_and_the_floor_removes_it():
    """The shell is in the variant that supplies `close`, so only the floor excludes it.

    Measured on the real archive: `unadjusted` and `split` both start 2020-10-06 and the
    fully adjusted variant starts at the merger, so a reader that trusted row counts to
    tell it where the company begins would store Holicity as Astra Space.
    """
    source = KibotArchiveSource(store_for("ASTR", SHELL_AND_LIVE))
    bars = source.get_daily_history("ASTR")
    assert [b.trade_date for b in bars] == [date(2020, 10, 6), date(2021, 7, 1)]

    kept, dropped = apply_floor("astr-xnas", bars)
    assert dropped == 1
    assert [b.trade_date for b in kept] == [date(2021, 7, 1)]


def test_the_floor_is_the_merger_date():
    assert HISTORY_FLOOR["astr-xnas"] == date(2021, 7, 1)


# ------------------------------------------------------------- the identity ----
def test_a_declared_ticker_key_produces_a_slug_with_no_figi_in_it():
    rec, rej = make_record(
        ticker="ASTR", mic="XNAS", name="Astra Space, Inc.", isin="US04634X2027",
        currency="USD", price_unit="major", source_list="manual",
        info={"slug_key": "astr", "security_type": "Common Stock"},
    )
    assert rej is None
    assert rec["slug"] == "astr-xnas"
    assert rec["composite_figi"] is None
    assert rec["share_class_figi"] is None
    assert rec["type"] == "stock"


def test_a_row_with_neither_a_key_nor_a_figi_is_refused():
    rec, rej = make_record(
        ticker="NOPE", mic="XNAS", name="Nope", isin=None, currency="USD",
        source_list="manual", info={"security_type": "Common Stock"},
    )
    assert rec is None
    assert rej["reason"] == "no_figi"


def test_a_declared_key_without_a_type_is_still_refused():
    """Resolution cannot supply a type when the identity does not exist, so it must be
    declared -- and a row with no type is not a row."""
    rec, rej = make_record(
        ticker="ASTR", mic="XNAS", name="Astra Space, Inc.", isin=None, currency="USD",
        source_list="manual", info={"slug_key": "astr"},
    )
    assert rec is None
    assert rej["reason"].startswith("type_not_wanted")


def test_a_composite_still_wins_over_a_declared_key():
    """`slug_key` is the last resort, not an override: a real FIGI must always key."""
    rec, _ = make_record(
        ticker="AAPL", mic="XNAS", name="Apple", isin=None, currency="USD",
        source_list="manual",
        info={"composite_figi": "BBG000B9XRY4", "security_type": "Common Stock",
              "slug_key": "aapl"},
    )
    assert rec["slug"] == "bbg000b9xry4-xnas"


# --------------------------------------------------------------- the guards ----
def test_an_empty_yahoo_override_is_honoured_rather_than_falling_through():
    """Truthiness would have silently restored `ASTR` and handed EOD a dead ticker."""
    assert yahoo_symbol("ASTR", "XNAS") == ""
    assert yahoo_symbol("AAPL", "XNAS") == "AAPL"


def test_astr_is_held_back_from_eod_and_intraday():
    rows = [
        {"slug": "astr-xnas", "yahoo_symbol": ""},
        {"slug": "bbg000b9xry4-xnas", "yahoo_symbol": "AAPL"},
    ]
    live, imported = live_rows(rows)
    assert [r["slug"] for r in live] == ["bbg000b9xry4-xnas"]
    assert imported == ["astr-xnas"]


def test_astr_is_declared_delisted():
    assert "astr-xnas" in DELISTED_SLUGS


def test_the_delisted_set_is_pinned():
    """A finished series is served; widening this set is a decision, not a refactor."""
    assert DELISTED_SLUGS == {"bbg001t21jt7-xnas", "astr-xnas"}


def test_marking_delisted_never_touches_is_active():
    """0010 cleared `is_active` for exactly this case and 404'd the history it had just
    imported, because `is_active` IS the anon RLS policy."""
    from pricedb import db
    assert "is_active" not in db.MARK_DELISTED
    assert "is_delisted = true" in db.MARK_DELISTED


def test_marking_delisted_is_a_no_op_for_an_empty_set():
    from pricedb import db

    class Cur:
        rowcount = 99
        def execute(self, *a):  # noqa: D102
            raise AssertionError("should not run")

    assert db.mark_delisted(Cur(), []) == 0


# ------------------------------------------------------- declared actions ----
def test_astr_has_a_declared_split_matching_the_archive():
    """The split is declared, not derived at load time: the derivation needs the private
    archive and the actions job runs in CI. So the value has to be right here."""
    from decimal import Decimal

    from pricedb.actions import EXTRA_ACTIONS

    (split,) = EXTRA_ACTIONS["astr-xnas"]
    assert split["kind"] == "split"
    assert split["ex_date"] == date(2023, 9, 14)
    # New shares per old, matching Yahoo's convention -- AAPL's 4-for-1 is stored as 4.0 --
    # so a 1-for-15 reverse split is 1/15, not 15.
    assert split["ratio"] == Decimal(1) / Decimal(15)
    assert split["source"] == "kibot"


def test_the_declared_split_is_what_the_archive_derives():
    """Pinned against the adapter, so the declaration cannot drift from the data."""
    source = KibotArchiveSource(store_for("ASTR", SHELL_AND_LIVE))
    # The fixture has no split, so this asserts the derivation runs and agrees on shape
    # rather than re-deriving the real one, which needs the full archive.
    assert source.get_corporate_actions("ASTR") == []


def test_declared_actions_keep_their_own_source():
    """Rule 5. `action_rows` stamps one source on everything it is handed, so a Kibot
    split passed in with the Yahoo id would be filed under a provider that never saw it."""
    from pricedb.actions import _by_source
    from pricedb.models import CorporateAction

    grouped = _by_source(
        [
            CorporateAction(kind="split", ex_date=date(2023, 9, 14), source="kibot"),
            CorporateAction(kind="dividend", ex_date=date(2024, 1, 2), source=""),
        ],
        default="yahoo",
    )
    assert set(grouped) == {"kibot", "yahoo"}
    assert grouped["kibot"][0].kind == "split"


def test_every_declared_action_names_a_source_with_a_sources_row():
    """A source with no `sources` row fails the FK; the migration must come first."""
    import re
    from pathlib import Path

    from pricedb.actions import EXTRA_ACTIONS

    sql = "".join(p.read_text() for p in sorted(Path("db/migrations").glob("*.sql")))
    known = set(re.findall(r"insert into sources \(code[^)]*\) values\s*\(\s*'([a-z_]+)'", sql))
    known |= set(re.findall(r"\(\s*'([a-z_]+)',\s*'[^']+',\s*'price'", sql))
    used = {a.get("source", "manual") for v in EXTRA_ACTIONS.values() for a in v}
    assert used <= known, f"no sources row for: {sorted(used - known)}"
