"""The orphan set must be derived, and must never over-reach.

`retire` deletes real price history, so its blast radius is defined entirely by what it
refuses to consider: anything outside `history/`, and anything whose slug is still in the
universe. A slug is an immutable R2 path (rule 4), so this tool exists only because 15
seeded identities were wrong and had to be retired.
"""

from pricedb.retire import orphans, slugs_in_store
from pricedb.storage.local import LocalStore


def _seed(store, keys):
    for k in keys:
        store.put(k, b"x", content_type="application/octet-stream")


def test_only_slugs_missing_from_the_universe_are_orphans(tmp_path):
    store = LocalStore(str(tmp_path))
    _seed(store, [
        "history/keep-xlon/native.full.ndjson.gz",
        "history/keep-xlon/manifest.json",
        "history/gone-xlon/native.full.ndjson.gz",
        "history/gone-xlon/EUR.recent.ndjson.gz",
    ])
    got = orphans(store, {"keep-xlon"})
    assert set(got) == {"gone-xlon"}
    assert len(got["gone-xlon"]) == 2


def test_nothing_outside_history_is_ever_considered(tmp_path):
    """A prefix delete that reached `backups/` would destroy the only catalogue backup."""
    store = LocalStore(str(tmp_path))
    _seed(store, [
        "backups/20261219/instruments.ndjson.gz",
        "jobs/eod/20261219T230000Z.json",
        "history/gone-xlon/native.full.ndjson.gz",
    ])
    assert set(orphans(store, set())) == {"gone-xlon"}


def test_an_interrupted_backfill_is_not_an_orphan(tmp_path):
    """Slugs come from object keys, not manifests.

    An instrument interrupted mid-backfill has data files and no manifest yet -- deriving
    the set from manifests would call it an orphan and delete work in progress.
    """
    store = LocalStore(str(tmp_path))
    _seed(store, ["history/partial-xlon/native.full.ndjson.gz"])
    assert slugs_in_store(store) == {
        "partial-xlon": ["history/partial-xlon/native.full.ndjson.gz"]
    }
    assert orphans(store, {"partial-xlon"}) == {}


def test_a_stray_object_at_the_history_root_is_skipped(tmp_path):
    """`history/foo` with no slug directory names no instrument; it is not deletable here."""
    store = LocalStore(str(tmp_path))
    _seed(store, ["history/stray.json"])
    assert slugs_in_store(store) == {}


def test_an_empty_universe_yields_everything_and_so_must_block_apply(tmp_path):
    """Documents why `main` refuses on an empty universe: the set is not self-limiting."""
    store = LocalStore(str(tmp_path))
    _seed(store, ["history/a-xlon/native.full.ndjson.gz",
                  "history/b-xlon/native.full.ndjson.gz"])
    assert set(orphans(store, set())) == {"a-xlon", "b-xlon"}


def test_superseded_needs_the_replacement_to_be_there(tmp_path):
    """The safety property: a legacy part is only deletable once its `.z` exists."""
    from pricedb.retire import superseded

    store = LocalStore(tmp_path)
    _seed(store, [
        # Migrated: both forms present.
        "history/done-xlon/native.full.ndjson.gz",
        "history/done-xlon/native.full.ndjson.z",
        # Not migrated yet -- the only copy of this series.
        "history/waiting-xlon/native.full.ndjson.gz",
        # Already clean.
        "history/new-xlon/native.recent.ndjson.z",
    ])
    assert superseded(store) == ["history/done-xlon/native.full.ndjson.gz"]


def test_superseded_ignores_everything_outside_history(tmp_path):
    from pricedb.retire import superseded

    store = LocalStore(tmp_path)
    _seed(store, [
        "backups/20261219/instruments.ndjson.gz",
        "backups/20261219/instruments.ndjson.z",
    ])
    assert superseded(store) == []
