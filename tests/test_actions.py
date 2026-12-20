"""Corporate-action ingest.

The table and the upsert shipped in P3 with no caller, so these tests cover the part that
was missing: turning provider actions into rows worth storing, and refusing the ones that
are not.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

from pricedb.actions import RATIO_MAX, action_rows, sane
from pricedb.models import CorporateAction


def split(day: str, ratio) -> CorporateAction:
    return CorporateAction("split", date.fromisoformat(day), ratio=D(str(ratio)))


def dividend(day: str, amount) -> CorporateAction:
    return CorporateAction("dividend", date.fromisoformat(day), amount=D(str(amount)))


def test_a_normal_split_and_dividend_are_kept():
    assert sane(split("2020-08-31", 4))
    assert sane(dividend("2026-11-07", "0.26"))


def test_a_split_with_no_ratio_is_refused():
    # The schema's own CHECK would reject it; failing here keeps the job's count honest
    # instead of turning one bad row into a failed transaction.
    assert not sane(CorporateAction("split", date(2020, 8, 31)))


def test_a_zero_or_negative_dividend_is_refused():
    assert not sane(dividend("2026-11-07", 0))
    assert not sane(dividend("2026-11-07", "-1.5"))


def test_an_absurd_ratio_is_refused_rather_than_stored():
    # A provider artefact, not a corporate action. Rule 6: do not write what would be
    # worse than absent -- this one would rescale a whole chart.
    assert not sane(split("2020-08-31", RATIO_MAX * 10))
    assert not sane(split("2020-08-31", 0))


def test_a_reverse_split_is_a_real_action():
    assert sane(split("2019-05-01", "0.05"))  # 1-for-20


def test_rows_carry_currency_on_dividends_only():
    rows = action_rows(7, [split("2020-08-31", 4), dividend("2026-11-07", "0.26")], 1, "USD")
    by_kind = {r[1]: r for r in rows}
    assert by_kind["split"][3] == D("4")      # ratio set
    assert by_kind["split"][4] is None        # amount unset
    assert by_kind["split"][5] is None        # a ratio has no currency
    assert by_kind["dividend"][3] is None
    assert by_kind["dividend"][4] == D("0.26")
    assert by_kind["dividend"][5] == "USD"


def test_unsound_actions_never_reach_the_rows():
    actions = [split("2020-08-31", 4), split("2021-01-01", 0), dividend("2026-01-01", 0)]
    rows = action_rows(7, actions, 1, "USD")
    assert len(rows) == 1
    assert rows[0][2] == date(2020, 8, 31)


def test_every_row_matches_the_upsert_arity():
    from pricedb.db import UPSERT_ACTION

    rows = action_rows(7, [split("2020-08-31", 4)], 1, "USD")
    assert len(rows[0]) == UPSERT_ACTION.count("%s")
