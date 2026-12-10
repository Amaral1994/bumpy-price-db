import pytest

from pricedb.storage.local import LocalStore


def test_put_get_exists(tmp_path):
    s = LocalStore(tmp_path)
    obj = s.put("a/b/c.txt", b"hello", content_type="text/plain")
    assert obj.size == 5
    assert s.get("a/b/c.txt") == b"hello"
    assert s.exists("a/b/c.txt")


def test_get_missing_is_none(tmp_path):
    assert LocalStore(tmp_path).get("nope") is None
    assert not LocalStore(tmp_path).exists("nope")


def test_list_filters_by_prefix(tmp_path):
    s = LocalStore(tmp_path)
    s.put("history/x/native.full.ndjson.gz", b"1", content_type="t")
    s.put("history/x/manifest.json", b"2", content_type="t")
    s.put("jobs/run.json", b"3", content_type="t")
    keys = {o.key for o in s.list("history/")}
    assert keys == {"history/x/native.full.ndjson.gz", "history/x/manifest.json"}


@pytest.mark.parametrize("key", ["../escape", "/abs/path", "a/../../b"])
def test_unsafe_keys_are_refused(tmp_path, key):
    with pytest.raises(ValueError):
        LocalStore(tmp_path).put(key, b"x", content_type="t")
