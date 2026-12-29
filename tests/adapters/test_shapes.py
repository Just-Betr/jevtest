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
