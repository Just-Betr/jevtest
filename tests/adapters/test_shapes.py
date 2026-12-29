from concurrent.futures import ThreadPoolExecutor

import pytest

from jevtest.adapters.shapes import is_json_object, is_list, is_mapping, objects_by_key, replace_text


def test_shapes():
    assert is_mapping({1: "a"}) and not is_mapping([1])
    assert is_json_object({"a": 1}) and not is_json_object("a")
    assert is_list([1]) and not is_list({"a": 1})


def test_objects_by_key():
    assert objects_by_key({"q": {"a": 1}}) == {"q": {"a": 1}}
    assert objects_by_key({"q": {"a": 1}, "r": 2}) is None
    assert objects_by_key(["q"]) is None


def test_a_file_is_replaced_whole_or_not_at_all(tmp_path, monkeypatch):
    kept = tmp_path / "kept.json"
    link = tmp_path / "link.json"
    link.symlink_to(kept)
    replace_text(link, "old é")
    assert link.is_symlink() and kept.read_text(encoding="utf-8") == "old é"

    def stopped(self, target):
        raise KeyboardInterrupt

    monkeypatch.setattr(type(kept), "replace", stopped)
    with pytest.raises(KeyboardInterrupt):
        replace_text(kept, "new")
    assert kept.read_text(encoding="utf-8") == "old é" and sorted(tmp_path.iterdir()) == [kept, link]


def test_replacing_a_file_keeps_its_access(tmp_path):
    f = tmp_path / "a.json"
    f.write_text("old")
    f.chmod(0o664)
    replace_text(f, "new")
    assert f.read_text() == "new" and f.stat().st_mode & 0o777 == 0o664


def test_a_read_only_file_is_not_replaced(tmp_path):
    f = tmp_path / "a.json"
    f.write_text("old")
    f.chmod(0o444)
    with pytest.raises(PermissionError):
        replace_text(f, "new")
    assert f.read_text() == "old" and list(tmp_path.iterdir()) == [f]


def test_two_threads_can_replace_one_file(tmp_path):
    f = tmp_path / "a.json"
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda i: replace_text(f, str(i)), range(400)))
    assert f.read_text().isdigit() and list(tmp_path.iterdir()) == [f]
