"""What a search in the code index reads, and that it finds what reading every symbol finds."""
from __future__ import annotations

import random
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from openprogram.state import code_index
from openprogram.state.code_index import RepoCodeIndex

WORDS = ["get", "load", "user", "tax", "index", "parse", "token", "store", "cache", "build", "render", "node", "graph",
         "file", "session", "turn", "Config", "Error", "http", "Request", "write", "close"]


def _name(rnd: random.Random) -> str:
    words = rnd.sample(WORDS, rnd.randint(1, 4))
    return "_".join(words).lower() if rnd.random() < .6 else "".join(word.capitalize() for word in words)


def _module(rnd: random.Random, names: list[str], functions: int) -> str:
    calls = [f"def {rnd.choice(names)}(a, b=None):\n    return {rnd.choice(names)}(a) + {rnd.choice(names)}(a)\n"
             for _ in range(functions)]
    return "\n".join([f"from pkg{rnd.randrange(20)}.mod{rnd.randrange(600)} import {rnd.choice(names)}", *calls])


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RepoCodeIndex]:
    """670 files with ten functions each."""
    root = tmp_path_factory.mktemp("project")
    rnd = random.Random(5)
    names = [_name(rnd) for _ in range(3000)]
    for at in range(670):
        path = root / f"pkg{at % 20}/mod{at}.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text(_module(rnd, names, 10), encoding="utf-8")
    index = RepoCodeIndex(root, db_path=root / ".index.sqlite")
    # The vectors belong to the semantic search.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RepoCodeIndex, "_build_chunk_rows", lambda *_args: [])
        index.refresh()
        yield index
    index.close()


def _symbols(index: RepoCodeIndex) -> int:
    return index._conn.execute("SELECT count(*) FROM symbols").fetchone()[0]


def _reading_all(index: RepoCodeIndex, monkeypatch: pytest.MonkeyPatch, query: str, **asked):
    with monkeypatch.context() as patch:
        patch.setattr(index, "_has_words", False)
        return index.hybrid_search(query, **asked)


def test_a_second_search_splits_only_its_query(project: RepoCodeIndex, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _symbols(project) == 6700
    project.hybrid_search("load user")
    split, original = [], code_index._tokenize_identifier
    monkeypatch.setattr(code_index, "_tokenize_identifier", lambda text: (split.append(text), original(text))[1])
    ranked = []
    monkeypatch.setattr(project, "_ranks_of", lambda *_args: ranked.append(1))
    assert project.hybrid_search("where is the session cache loaded", limit=4)
    assert split == ["where is the session cache loaded"]
    assert ranked == []


def test_a_second_search_of_6700_symbols_takes_20_ms(project: RepoCodeIndex) -> None:
    project.hybrid_search("load user")
    times = []
    for _ in range(7):
        began = time.process_time()
        project.hybrid_search("where is the session cache loaded", limit=4)
        times.append(time.process_time() - began)
    assert min(times) <= 0.020      # 370 ms when every symbol was read and split


def _small(tmp_path: Path, files: int = 6) -> RepoCodeIndex:
    rnd = random.Random(1)
    names = [_name(rnd) for _ in range(20)]
    for at in range(files):
        (tmp_path / f"mod{at}.py").write_text(_module(rnd, names, 3), encoding="utf-8")
    index = RepoCodeIndex(tmp_path, db_path=tmp_path / ".index.sqlite")
    index.refresh()
    return index


def test_100_searches_find_what_reading_every_symbol_finds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = _small(tmp_path, files=60)
    rnd = random.Random(9)
    for at in range(100):
        query = "" if at % 25 == 3 else rnd.choice([
            _name(rnd), f"{_name(rnd)} {_name(rnd)}", f"find {_name(rnd)}() in mod{at}.py", "ses", "sessi", "mod12",
            f"看一下 {_name(rnd)}", "用中文"])
        asked: dict = {"limit": rnd.choice([4, 20, 200])}
        if at % 4 == 1:
            asked["kind"] = "function"
        if at % 5 == 2:
            asked["focus_paths"] = ["mod1.py", "mod3.py"]
        assert index.hybrid_search(query, **asked) == _reading_all(index, monkeypatch, query, **asked), query


def test_an_edit_and_a_deletion_are_found_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index = _small(tmp_path)
    index.hybrid_search("load")
    (tmp_path / "mod1.py").write_text("def find_quokka(a):\n    return a\n", encoding="utf-8")
    (tmp_path / "mod2.py").unlink()
    index.refresh_files(["mod1.py", "mod2.py"])
    assert index.hybrid_search("quokka", limit=1)[0]["qualname"] == "find_quokka"
    for query in ("load user", "get", "cache", ""):
        assert index.hybrid_search(query) == _reading_all(index, monkeypatch, query)
    left = index._conn.execute("SELECT count(*) FROM symbol_words").fetchone()[0]
    assert left == _symbols(index)


def test_a_change_by_another_process_is_seen(tmp_path: Path) -> None:
    index = _small(tmp_path)
    index.hybrid_search("load")
    ranks = index._ranks
    other = RepoCodeIndex(tmp_path, db_path=tmp_path / ".index.sqlite")
    (tmp_path / "mod9.py").write_text("def find_quokka(a):\n    return a\n", encoding="utf-8")
    other.refresh()
    assert index.hybrid_search("quokka", limit=1)[0]["pagerank_score"] > 0
    assert index._ranks is not ranks


def test_an_index_of_an_earlier_version_gets_its_words(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index = _small(tmp_path)
    found = index.hybrid_search("load user")
    index.close()
    with sqlite3.connect(tmp_path / ".index.sqlite") as db:
        db.executescript("DROP TABLE symbol_word; DROP TABLE symbol_words; DROP INDEX idx_symbols_not_entered; ALTER TABLE symbols DROP COLUMN words")
    db.close()
    again = RepoCodeIndex(tmp_path, db_path=tmp_path / ".index.sqlite")
    monkeypatch.setattr(again, "_rank_every_symbol", None)
    assert again.hybrid_search("load user") == found


def test_a_refresh_with_a_lower_limit_keeps_the_other_files(tmp_path: Path) -> None:
    """The prompt's repository map looks at 500 files; it removed what a search had indexed beyond them."""
    index = _small(tmp_path, files=6)
    (tmp_path / "mod4.py").write_text("def find_quokka(a):\n    return a\n", encoding="utf-8")
    (tmp_path / "mod5.py").unlink()
    assert index.refresh(max_files=2) == {"reindexed": 1, "skipped": 4, "removed": 1}
    assert index.hybrid_search("quokka", limit=1)[0]["relpath"] == "mod4.py"
