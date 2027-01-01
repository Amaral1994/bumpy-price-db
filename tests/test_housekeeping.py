"""Housekeeping: the backup is the only copy of metadata, and pruning deletes for real."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime

import pytest

from pricedb import housekeeping
from pricedb.storage.local import LocalStore

NOW = datetime(2026, 12, 19, tzinfo=UTC)


def _summary(store: LocalStore, stamp: str) -> None:
    store.put(
        f"jobs/backfill/{stamp}.json",
        json.dumps({"items": []}).encode(),
        content_type="application/json",
    )


class _Cur:
    """Minimal cursor: records statements and replays scripted rows."""

    def __init__(self, rows=(), rowcount=0):
        self._rows = list(rows)
        self.rowcount = rowcount
        self.statements: list[str] = []

    def execute(self, sql, params=None):
        self.statements.append(" ".join(sql.split()))
        self._params = params

    def fetchone(self):
        return (1,)

    def __iter__(self):
        return iter(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Conn:
    def __init__(self, cur):
        self._cur = cur
        self.commits = 0

    def cursor(self):
        return self._cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def test_backup_writes_gzipped_ndjson_one_row_per_line(tmp_path):
    store = LocalStore(tmp_path)
    cur = _Cur(rows=[({"id": 1, "slug": "a-xnys"},), ({"id": 2, "slug": "b-xetr"},)])
    rows, size = housekeeping.backup_table(_Conn(cur), store, "instruments", "20261219")

    assert rows == 2
    assert size > 0
    body = store.get("backups/20261219/instruments.ndjson.gz")
    lines = gzip.decompress(body).strip().splitlines()
    assert [json.loads(line)["slug"] for line in lines] == ["a-xnys", "b-xetr"]


def test_backup_is_byte_identical_for_identical_input(tmp_path):
    """mtime=0 keeps the dump deterministic, so an unchanged table does not churn R2."""
    store = LocalStore(tmp_path)
    rows = [({"id": 1},)]
    housekeeping.backup_table(_Conn(_Cur(rows=rows)), store, "sources", "a")
    housekeeping.backup_table(_Conn(_Cur(rows=rows)), store, "sources", "b")
    assert store.get("backups/a/sources.ndjson.gz") == store.get("backups/b/sources.ndjson.gz")


def test_prune_keeps_the_newest_summary_however_old_it_is(tmp_path):
    """loaddb reads the latest summary for flags. A quiet month must not erase it."""
    store = LocalStore(tmp_path)
    _summary(store, "20240101T000000Z")
    assert housekeeping.prune_summaries(store, now=NOW) == 0
    assert store.exists("jobs/backfill/20240101T000000Z.json")


def test_prune_deletes_stale_summaries_and_keeps_recent_ones(tmp_path):
    store = LocalStore(tmp_path)
    for stamp in ("20240101T000000Z", "20240601T000000Z", "20261218T000000Z"):
        _summary(store, stamp)

    assert housekeeping.prune_summaries(store, now=NOW) == 2
    assert not store.exists("jobs/backfill/20240101T000000Z.json")
    assert not store.exists("jobs/backfill/20240601T000000Z.json")
    assert store.exists("jobs/backfill/20261218T000000Z.json")


def test_prune_is_a_no_op_on_an_empty_bucket(tmp_path):
    assert housekeeping.prune_summaries(LocalStore(tmp_path), now=NOW) == 0


def test_backup_table_names_are_a_fixed_list_not_caller_supplied():
    """backup_table interpolates the table name into SQL, so the list must be closed."""
    assert housekeeping.BACKUP_TABLES == (
        "instruments", "sources", "corporate_actions", "data_flags",
    )
    for name in housekeeping.BACKUP_TABLES:
        assert name.isidentifier(), name


def test_instruments_is_backed_up_because_slugs_cannot_be_rederived():
    # Rule 4: slug is immutable and R2 paths depend on it. Losing the table orphans history.
    assert "instruments" in housekeeping.BACKUP_TABLES


@pytest.mark.parametrize("retention", [housekeeping.JOB_RUN_RETENTION_DAYS,
                                       housekeeping.SUMMARY_RETENTION_DAYS])
def test_retention_windows_are_sane(retention):
    assert 7 <= retention <= 365


def test_flag_kinds_in_code_are_all_allowed_by_the_schema():
    """A kind the CHECK rejects fails the whole loaddb transaction for that instrument.
    0001 had no 'no_adj_close', which is why backfill filed those as 'unit_suspect'."""
    import re
    from pathlib import Path

    # The newest `kind in (...)` list across the migrations is the live constraint.
    sql = "".join(p.read_text() for p in sorted(Path("db/migrations").glob("*.sql")))
    lists = re.findall(r"kind\s+in\s*\(([^)]*)\)", sql)
    assert lists, "no kind CHECK found in the migrations"
    flag_lists = [g for g in lists if "split" not in g]
    assert flag_lists, "no data_flags kind CHECK found in the migrations"
    allowed = set(re.findall(r"'([a-z_]+)'", flag_lists[-1]))

    # Two tables have a `kind` CHECK, and the grep below cannot tell them apart: a
    # corporate action is also written as {"kind": "split", ...}. Splitting them here
    # turns what was a false positive into a second real check.
    action_kinds = set()
    for group in lists:
        values = set(re.findall(r"'([a-z_]+)'", group))
        if "split" in values:
            action_kinds = values
    assert action_kinds, "no corporate_actions kind CHECK found in the migrations"
    assert "dividend" in action_kinds

    used = set()
    for path in Path("src/pricedb").glob("*.py"):
        used |= set(re.findall(r'"kind":\s*"([a-z_]+)"', path.read_text()))

    assert used, "no kinds found -- the pattern stopped matching"
    # Whatever is not a corporate action must be a data flag the schema permits.
    flags = used - action_kinds
    assert flags, "no flag kinds found -- the pattern stopped matching"
    assert flags <= allowed, f"kinds not permitted by the schema: {sorted(flags - allowed)}"


def test_currency_and_unit_mismatches_are_distinguishable():
    """A unit disagreement is a convention difference on the same security; a currency
    disagreement may mean the source is serving a different listing entirely (measured:
    Yahoo returns the NYSE ADR under IHG.L). They must not share one flag kind."""
    import re
    from pathlib import Path

    src = Path("src/pricedb/backfill.py").read_text()
    assert "currency_mismatch" in src
    assert 'declared.currency != seed_currency' in src

    sql = "".join(p.read_text() for p in sorted(Path("db/migrations").glob("*.sql")))
    allowed = set(re.findall(r"'([a-z_]+)'", re.findall(r"kind\s+in\s*\(([^)]*)\)", sql)[-1]))
    assert {"unit_suspect", "currency_mismatch", "no_adj_close"} <= allowed


def test_universe_has_no_known_dead_listings():
    """Two BEL 20 rows could never be priced: Delta Lloyd's composite FIGI is dead, and
    Ahold Delhaize's Brussels line has no Yahoo feed while its Amsterdam line is already
    seeded. Re-adding either makes the backfill fail three times on every full run."""
    import csv
    from pathlib import Path

    slugs = {r["slug"] for r in csv.DictReader(Path("seed/universe.csv").open(newline=""))}
    assert "bbg00424ssq0-xbru" not in slugs, "Delta Lloyd is delisted"
    assert "bbg00dghm1g2-xbru" not in slugs, "duplicates bbg000bbbbr6-xams with no source"

    excluded = Path("seed/unresolved.csv").read_text()
    assert "BBG00424SSQ0" in excluded and "BBG00DGHM1G2" in excluded, "audit trail missing"


def test_nordic_symbols_use_yahoo_share_class_format():
    """Nordea lists in three countries and Yahoo disambiguates with a -XX suffix.
    A bare NDA.CO raises YFTzMissingError, which reads as 'delisted' and is not."""
    import csv
    from pathlib import Path

    rows = {r["slug"]: r for r in csv.DictReader(Path("seed/universe.csv").open(newline=""))}
    assert rows["bbg00lwmjf87-xcse"]["yahoo_symbol"] == "NDA-DK.CO"


def test_resume_is_derived_from_the_store_not_a_local_file(tmp_path):
    """.cache/ is ephemeral on a GitHub runner, so a state file cannot carry resume across
    workflow runs -- every run restarted from scratch while claiming to resume. The
    manifest is written last, so its presence is the completion marker."""
    from pricedb import backfill
    from pricedb.history import key_manifest, key_series

    store = LocalStore(tmp_path)
    store.put(key_series("a-xnys", "native", "full"), b"x", content_type="application/x-ndjson")
    store.put(key_manifest("a-xnys"), b"{}", content_type="application/json")
    # Half-written: series present, manifest absent. Must be retried, not skipped.
    store.put(key_series("b-xetr", "native", "full"), b"x", content_type="application/x-ndjson")

    assert backfill.completed_slugs(store) == {"a-xnys"}


def test_something_scheduled_writes_the_hot_slice():
    """R2 is the system of record, but every JSON endpoint reads Postgres. eod.py writes
    R2 only, so if no scheduled workflow runs loaddb then instruments.last_date freezes and
    /v1/health slowly reports every venue as behind -- a missing pipeline stage disguised
    as a stale market."""
    import re
    from pathlib import Path

    scheduled = [
        p for p in Path(".github/workflows").glob("*.yml")
        if re.search(r"^on:.*?^\s*schedule:", p.read_text(), re.S | re.M)
    ]
    assert scheduled, "no scheduled workflows found -- the pattern stopped matching"
    assert any("pricedb.loaddb" in p.read_text() for p in scheduled), (
        "no scheduled workflow runs loaddb; daily_prices and instruments.last_date "
        "would never advance"
    )


def test_eod_itself_has_no_database_path():
    """Pins the reason the step above exists: eod.py is R2-only by design, so the hot
    slice must be filled by something else in the same run."""
    from pathlib import Path

    src = Path("src/pricedb/eod.py").read_text()
    assert "psycopg" not in src
    assert "db." not in src.replace("pricedb.", "")


def test_long_jobs_log_live_rather_than_at_exit():
    """A job the runner kills must still have logged what it did.

    Python block-buffers stdout when it is piped. The EOD run that hit its timeout had
    printed its instrument count, its fetch tally and its retry progress -- all of it
    died in the buffer, so a 90-minute run left one stderr line to diagnose from.
    """
    from pathlib import Path

    import yaml

    for name in ("eod", "backfill", "load-db", "load-aliases", "intraday", "housekeeping"):
        wf = yaml.safe_load(Path(f".github/workflows/{name}.yml").read_text())
        steps = [
            s for job in wf["jobs"].values() for s in job["steps"]
            if "python -m pricedb" in str(s.get("run", ""))
        ]
        assert steps, f"{name}.yml runs no pricedb job"
        for step in steps:
            assert str(step.get("env", {}).get("PYTHONUNBUFFERED")) == "1", (
                f"{name}.yml: {step.get('name')} buffers its output"
            )


def test_a_second_eod_pass_cannot_write_an_open_session():
    """The midday catch-up is only safe while the guard exists.

    EOD's window ends at today, and at 12:00 UTC European markets are open, so without
    drop_unfinished_sessions Yahoo's partial bar would be stored as that day's close.
    If someone removes the guard, this says which schedule depends on it.
    """
    from pathlib import Path

    import yaml

    wf = yaml.safe_load(Path(".github/workflows/eod.yml").read_text())
    crons = {c["cron"] for c in wf[True]["schedule"]}
    src = Path("src/pricedb/eod.py").read_text()

    if len(crons) > 1:
        assert "drop_unfinished_sessions" in src, (
            "eod.yml fires more than once a day but the open-session guard is gone"
        )
    assert wf["concurrency"]["group"], "two schedules need the overlap guard"
    assert wf["concurrency"]["cancel-in-progress"] is False, (
        "a queued EOD must wait, not cancel one mid-write"
    )


def test_the_catch_up_pass_runs_the_day_after_a_session():
    """Sessions are Mon-Fri, so the pass that catches late closes must be Tue-Sat."""
    from pathlib import Path

    import yaml

    wf = yaml.safe_load(Path(".github/workflows/eod.yml").read_text())
    crons = [c["cron"] for c in wf[True]["schedule"]]
    assert "0 23 * * 1-5" in crons, "primary pass after the US close"
    assert "0 12 * * 2-6" in crons, "catch-up covers session day D on D+1"


def test_a_limited_eod_run_does_not_pay_for_a_full_load():
    """`limit` must reach the load step, not only the EOD step.

    Until 19 Dec 2026 a 60-instrument test run still loaded all 1,646 into Postgres --
    about 45 minutes -- so the cheap thing to test was gated behind the expensive thing
    it does not exercise.
    """
    from pathlib import Path

    wf = Path(".github/workflows/eod.yml").read_text()
    load = wf.split("Load the hot slice from R2", 1)[1]
    assert "pricedb.loaddb" in load
    assert "inputs.limit" in load.split("report-failure", 1)[0], (
        "the load step must honour the same limit as the EOD step"
    )


def test_ruff_exempts_only_the_two_reference_scripts():
    """CI runs `ruff check .` over the whole repo, not just `src/`.

    That is how 13 lint errors shipped in the Kibot reference scripts: they were linted
    by CI and not by the narrower command used while writing them. The scripts are
    exempt on purpose -- they are kept verbatim as the record of what the provider's
    behaviour was verified against -- but an exemption list is exactly the thing that
    grows until it covers something that matters, so it is pinned here.
    """
    import tomllib
    from pathlib import Path

    conf = tomllib.loads(Path("pyproject.toml").read_text())
    assert set(conf["tool"]["ruff"].get("extend-exclude", [])) == {
        "astr_chart.py", "kibot_test.py"
    }


def test_ci_lints_the_whole_repository():
    """A narrower target would let the next root-level script break CI unseen."""
    from pathlib import Path

    import yaml

    wf = yaml.safe_load(Path(".github/workflows/ci.yml").read_text())
    runs = [s.get("run", "") for job in wf["jobs"].values() for s in job["steps"]]
    assert any(r.strip() == "ruff check ." for r in runs), runs
