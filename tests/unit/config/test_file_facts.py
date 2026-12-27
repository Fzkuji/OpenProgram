"""The persistent reader reuses per-file work, but never decides whether a check passes."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

from scripts.testing import file_facts


@pytest.fixture
def snapshot(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(sys, "pycache_prefix", str(tmp_path / "bytecode"))
    checker = tmp_path / "check.py"
    checker.write_text("version = 1", encoding="utf-8")
    calls = []

    def read(name, text):
        calls.append(name)
        if text == "error":
            raise SyntaxError(name)
        return [name, text.upper()]

    def scan(**sources):
        return dict(file_facts.scan_files(sources.items(), read, checker=str(checker)))

    return scan, calls, checker


def test_reuse_requires_the_same_path_content_and_reader(snapshot):
    scan, calls, checker = snapshot
    first = scan(one="abc", two="def")
    assert scan(two="def", one="abc") == first
    assert calls == ["one", "two"]
    calls.clear()
    assert scan(one="abd", renamed="def") == {"one": ["one", "ABD"], "renamed": ["renamed", "DEF"]}
    assert calls == ["one", "renamed"]
    assert set(scan(renamed="def")) == {"renamed"}
    assert calls == ["one", "renamed"]
    checker.write_text("version = 2", encoding="utf-8")
    scan(renamed="def")
    assert calls == ["one", "renamed", "renamed"]


def test_a_damaged_entry_or_unavailable_storage_means_recompute(snapshot, monkeypatch, tmp_path):
    scan, calls, checker = snapshot
    first = scan(one="abc")
    (saved,) = file_facts.cache_folder().glob("*.facts")
    saved.write_bytes(saved.read_bytes().replace(b"ABC", b"BAD"))
    assert scan(one="abc") == first
    monkeypatch.setattr(file_facts, "cache_folder", lambda: checker)
    assert scan(one="abc") == first  # a regular file cannot hold a snapshot
    checker.unlink()
    assert scan(one="abc") == first  # the checker itself cannot be read
    assert calls == ["one"] * 4


def test_a_reader_error_propagates_and_does_not_replace_the_previous_snapshot(snapshot):
    scan, calls, _ = snapshot
    first = scan(one="abc")
    with pytest.raises(SyntaxError, match="two"):
        scan(one="xyz", two="error")
    assert scan(one="abc") == first
    assert calls == ["one", "one", "two"]


def test_pruning_compiled_files_keeps_the_checked_snapshot(snapshot, tmp_path):
    from scripts.testing.gate import prune_bytecode

    scan, calls, _ = snapshot
    first = scan(one="abc")
    cache = Path(sys.pycache_prefix)
    unrelated = cache / "unrelated.pyc"
    unrelated.touch()
    prune_bytecode(cache, [tmp_path / "checkout"])
    assert not unrelated.exists()
    assert scan(one="abc") == first
    assert calls == ["one"]
