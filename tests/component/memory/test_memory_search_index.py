"""The index of the memory search: it says what the files say, and a search reads only what it needs."""
from __future__ import annotations

import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from openprogram.state.memory.markdown.parser import read_topic_tree
from openprogram.state.memory.retrieval import bm25, index as index_module, inspect, words
from openprogram.state.memory.retrieval.bm25 import MemoryBM25Index
from openprogram.state.memory.retrieval.events import unit_events
from openprogram.state.memory.retrieval.index import TopicIndex
from openprogram.state.store.record import close_all
from tests.support import memory_recall_set

NAMES = ["atlas", "kite", "harbour", "备份", "数据库", "部署", "invoice", "retry", "缓存", "Postgres", "lease", "端口"]
QUERIES = ["atlas retry", "数据库怎么备份", "用Postgres缓存", "lease 2026-03-04", "harbour invoice 端口"]


@pytest.fixture(autouse=True)
def _closed() -> Iterator[None]:
    inspect._clear_search_index_cache_for_tests()
    yield
    inspect._clear_search_index_cache_for_tests()
    close_all()


def _paragraph(rnd: random.Random, number: int) -> str:
    text = " ".join(rnd.choices(NAMES, k=12))
    day = f" on 2026-{rnd.randint(1, 12):02d}-{rnd.randint(1, 28):02d}" if rnd.random() < .4 else ""
    return f"{text}{day}." + (f" ^b{number:06d}" if rnd.random() < .8 else "")


def _file(path: Path, paragraphs: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {path.stem}\n\n" + "\n\n".join(paragraphs) + "\n", encoding="utf-8")


def _memory(root: Path, files: int, each: int = 5) -> random.Random:
    rnd = random.Random(7)
    for at in range(files):
        _file(root / f"topics/area{at % 12}/note{at:04d}.md",
              [_paragraph(rnd, at * each + place) for place in range(each)])
    return rnd


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """The files that are parsed and the texts that are split into words."""
    seen: dict[str, list[str]] = {"files": [], "texts": []}
    read, split = index_module.read_topic_file, index_module.tokenize

    def reading(path: Path, *args, **kwargs):
        seen["files"].append(Path(path).name)
        return read(path, *args, **kwargs)

    def splitting(text: str) -> list[str]:
        seen["texts"].append(text)
        return split(text)
    monkeypatch.setattr(index_module, "read_topic_file", reading)
    monkeypatch.setattr(index_module, "tokenize", splitting)
    return seen


def _cpu(work: Callable[[], object], times: int = 5) -> float:
    took = []
    for _ in range(times):
        begun = time.process_time()
        work()
        took.append(time.process_time() - begun)
    return min(took)


def test_a_search_splits_no_paragraph_and_a_change_reads_one_file(tmp_path: Path, counted) -> None:
    _memory(tmp_path, 280)
    inspect.search(tmp_path, "atlas")
    assert len(counted["files"]) == 280
    counted["files"].clear(), counted["texts"].clear()

    for query in QUERIES:
        assert inspect.search(tmp_path, query)["results"]
    assert counted == {"files": [], "texts": []}

    _file(tmp_path / "topics/area3/note0003.md", ["The quokka is new here. ^new00001"])
    assert inspect.search(tmp_path, "quokka")["results"][0]["event_id"] == "new00001"
    assert counted["files"] == ["note0003.md"]
    assert len(counted["texts"]) == 3       # its one paragraph: the text, where it stands, its dates


def test_an_unchanged_search_costs_little(tmp_path: Path) -> None:
    """About 5 ms for 280 files, most of it for listing them; it was 45 ms before the index."""
    _memory(tmp_path, 280)
    inspect.search(tmp_path, "atlas")
    assert _cpu(lambda: inspect.search(tmp_path, "atlas retry 数据库怎么备份")) <= (
        0.05 if os.name == "nt" else 0.03)    # Windows counts CPU time in steps of 16 ms.


def test_a_long_message_reads_a_limited_number_of_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _memory(tmp_path, 40)
    asked: list[str] = []
    original = bm25._ranked

    def ranked(db, terms, *args):
        asked.extend(terms)
        return original(db, terms, *args)
    monkeypatch.setattr(bm25, "_ranked", ranked)
    inspect.search(tmp_path, "first " + " ".join(f"word{at}" for at in range(5000)) + " last")
    assert len(asked) == bm25.MOST_TERMS
    assert asked[0] == "first" and asked[-1] == "last"


def test_a_word_beyond_the_limit_still_counts_for_the_coverage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _file(tmp_path / "topics/a.md", [f"The harbour has quay {at}. ^h{at:05d}" for at in range(20)]
          + ["The harbour has a crane. ^crane001"])
    whole = inspect.search(tmp_path, "harbour crane")["results"][0]
    monkeypatch.setattr(bm25, "MOST_ENTRIES", 5)
    cut = inspect.search(tmp_path, "harbour crane")["results"][0]
    assert cut["event_id"] == whole["event_id"] == "crane001"
    assert cut["coverage"] == whole["coverage"] == 1.0


def _expected(root: Path) -> list[tuple]:
    return sorted(_plain(event) for event in unit_events(read_topic_tree(root / "topics").units))


def _plain(event) -> tuple:
    return (event.path, event.line, event.event_id, event.content, tuple(event.headings), event.date,
            tuple(event.dates), tuple(event.refs))


def _edit(root: Path, rnd: random.Random, number: int) -> None:
    files = sorted((root / "topics").rglob("*.md"))
    path = rnd.choice(files)
    paragraphs = path.read_text(encoding="utf-8").split("\n\n")[1:]
    kind = rnd.choice(["add", "change", "remove", "new", "delete", "move", "copy", "touch"])
    if kind == "add":
        _file(path, [*paragraphs, _paragraph(rnd, number)])
    elif kind == "change":
        _file(path, [_paragraph(rnd, number), *paragraphs[1:]])
    elif kind == "remove":
        _file(path, paragraphs[1:])
    elif kind == "new":
        _file(root / f"topics/new/note{number}.md", [_paragraph(rnd, number)])
    elif kind == "delete" and len(files) > 10:
        path.unlink()
    elif kind == "move":
        path.rename(path.with_name(f"moved{number}.md"))
    elif kind == "copy":        # two files that hold the same block IDs
        shutil.copy(path, path.with_name(f"{rnd.choice('az')}{number}.md"))
    elif kind == "touch":
        os.utime(path)


def test_300_edits_give_what_a_new_index_gives(tmp_path: Path) -> None:
    root, other = tmp_path / "memory", tmp_path / "other"
    rnd = _memory(root, 40)
    kept = MemoryBM25Index(root)
    for number in range(300):
        _edit(root, rnd, 100_000 + number)
        kept.refresh()
        if number % 20 and number != 299:
            continue
        assert sorted(map(_plain, kept.events)) == _expected(root)
        shutil.rmtree(other, ignore_errors=True)
        shutil.copytree(root / "topics", other / "topics")
        new = MemoryBM25Index(other)
        for query in QUERIES:
            assert kept.search(query, top_k=20) == new.search(query, top_k=20)
            assert kept.search(query, top_k=20, date_from="2026-03", path_prefix="area1/") == new.search(
                query, top_k=20, date_from="2026-03", path_prefix="area1/")


def test_scores_are_those_of_the_formula(tmp_path: Path) -> None:
    _memory(tmp_path, 30)
    found = MemoryBM25Index(tmp_path)
    corpus = [words.tokenize(found._search_text(event)) for event in found.events]
    for query in QUERIES:
        scores = bm25.bm25plus_scores(corpus, words.search_terms(query))
        by_id = {event.event_id: score for event, score in zip(found.events, scores)}
        for hit in found.search(query, top_k=50):
            assert hit["bm25_score"] == pytest.approx(by_id[hit["event_id"]], abs=1e-5)


def test_an_install_that_moves_the_tree_reads_no_text_again(tmp_path: Path, counted) -> None:
    """A write replaces the whole ``topics`` folder: every file is another one with the same content."""
    _memory(tmp_path, 20)
    inspect.search(tmp_path, "atlas")
    counted["files"].clear()
    shutil.copytree(tmp_path / "topics", tmp_path / "stage")
    shutil.rmtree(tmp_path / "topics")
    (tmp_path / "stage").rename(tmp_path / "topics")
    assert inspect.search(tmp_path, "atlas")["results"]
    assert counted["files"] == []


def test_another_process_finds_the_index_ready(tmp_path: Path, counted) -> None:
    _memory(tmp_path, 20)
    first = inspect.search(tmp_path, "atlas retry")
    inspect._clear_search_index_cache_for_tests()
    close_all()
    counted["files"].clear()
    assert inspect.search(tmp_path, "atlas retry") == first
    assert counted["files"] == []


@pytest.mark.parametrize("damage", ["deleted", "overwritten"])
def test_a_lost_or_damaged_index_is_made_again(tmp_path: Path, damage: str) -> None:
    _memory(tmp_path, 20)
    first = inspect.search(tmp_path, "atlas retry")
    close_all()
    place = TopicIndex.place(tmp_path)
    if damage == "deleted":
        place.unlink()
    else:
        place.write_bytes(b"no database " * 1000)
    assert inspect.search(tmp_path, "atlas retry") == first


def test_a_damaged_index_that_another_process_has_open_is_made_again(tmp_path: Path) -> None:
    """Windows deletes no file that is open. The other process goes on with the new index too."""
    _memory(tmp_path, 20)
    first = inspect.search(tmp_path, "atlas retry")
    close_all()
    place = TopicIndex.place(tmp_path)
    with subprocess.Popen([sys.executable, "-c", _OTHER, str(tmp_path), str(place)], text=True, encoding="utf-8",
                          env={**os.environ, "PYTHONUTF8": "1"},
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as other:
        assert json.loads(other.stdout.readline()) == first
        place.write_bytes(b"no database " * 1000)
        assert inspect.search(tmp_path, "atlas retry") == first
        # Both write to it and see what the other wrote.
        _file(tmp_path / "topics/new/one.md", ["unheardofword here."])
        added = inspect.search(tmp_path, "unheardofword")
        assert len(added["results"]) == 1
        for query, expected in (("unheardofword", added), ("atlas retry", inspect.search(tmp_path, "atlas retry"))):
            other.stdin.write(query + "\n")
            other.stdin.flush()
            assert json.loads(other.stdout.readline()) == expected
        (tmp_path / "topics/new/one.md").unlink()
        other.stdin.write("unheardofword\n")
        other.stdin.flush()
        assert json.loads(other.stdout.readline())["results"] == []
        assert inspect.search(tmp_path, "atlas retry") == first
        with sqlite3.connect(place) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        db.close()
        other.stdin.close()
        assert other.wait(30) == 0


#: Searches, keeps a read of the index open, and searches again for each line it gets.
_OTHER = """
import json, sqlite3, sys
from openprogram.state.memory.retrieval import inspect
root, place = sys.argv[1:]
found = json.dumps(inspect.search(root, "atlas retry"))
held = sqlite3.connect(place, isolation_level=None)
held.execute("BEGIN")
held.execute("SELECT count(*) FROM event").fetchone()
print(found, flush=True)
for query in sys.stdin:
    if held.in_transaction:
        held.rollback()
    print(json.dumps(inspect.search(root, query.strip())), flush=True)
"""


def test_another_rule_for_words_makes_the_index_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted) -> None:
    _memory(tmp_path, 5)
    inspect.search(tmp_path, "atlas")
    counted["files"].clear()
    monkeypatch.setattr(index_module, "RULE", "another")
    assert inspect.search(tmp_path, "atlas")["results"]
    assert len(counted["files"]) == 5


def test_an_empty_memory_gets_no_index(tmp_path: Path) -> None:
    assert inspect.search(tmp_path, "anything")["results"] == []
    assert list(tmp_path.iterdir()) == []


def test_a_removed_workspace_is_not_brought_back_by_a_search(tmp_path: Path) -> None:
    root = tmp_path / "memory"
    _memory(root, 2)
    assert inspect.search(root, "atlas")["results"]
    if os.name == "nt":     # Windows removes no folder whose index a process has open.
        close_all()
    shutil.rmtree(root)
    assert inspect.search(root, "atlas")["results"] == []
    assert not root.exists()
    _file(root / "topics/a.md", ["The quokka is here."])
    assert inspect.search(root, "quokka")["results"]


def test_the_index_of_earlier_versions_is_removed(tmp_path: Path) -> None:
    _memory(tmp_path, 1)
    stale = tmp_path / ".scriptorium-bm25.json"
    stale.write_text("{}", encoding="utf-8")
    inspect.search(tmp_path, "atlas")
    assert not stale.exists()


def test_a_turn_does_not_wait_for_a_large_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What was read by then answers, and a thread reads the rest."""
    _memory(tmp_path, 250)
    go_on = threading.Event()
    read = index_module.read_topic_file

    def slowly(path: Path, *args, **kwargs):
        if threading.current_thread().name == "memory-index":
            assert go_on.wait(20)
        return read(path, *args, **kwargs)
    monkeypatch.setattr(index_module, "read_topic_file", slowly)
    found = MemoryBM25Index(tmp_path)
    assert found.refresh(0.0) is False
    # A search in between waits no longer than it may, and is no error.
    found.search("atlas", wait=0.0)
    go_on.set()
    background = found.index._in_background
    assert background is not None
    background.join(20)
    assert found.refresh(0.0) is True
    assert sorted(map(_plain, found.events)) == _expected(tmp_path)


def test_recall_finds_more_than_before_and_shows_less_beside_it(tmp_path: Path) -> None:
    """The figures of the search before the index, on the same messages, are in the comments."""
    memory_recall_set.write(tmp_path)
    judged = memory_recall_set.judge(tmp_path)
    assert judged["first"] >= 0.95          # 0.833; of the Chinese messages 0.774
    assert judged["five"] == 1.0            # 0.883; of the Chinese messages 0.774
    assert judged["recalled"] >= 0.95       # 0.867
    assert judged["extra"] <= 0.07          # 0.100
    assert judged["silent"] >= 0.75         # 0.667


def test_a_write_brings_the_index_up_to_its_files(tmp_path: Path, counted) -> None:
    """The next turn finds what was just written without reading a file."""
    from openprogram.state.memory.management.transaction import staged_edit

    _memory(tmp_path, 20)
    inspect.search(tmp_path, "atlas")

    def write(stage: Path) -> None:
        _file(stage / "topics/tea.md", ["The owner prefers oolong."])
    ok, message = staged_edit(tmp_path, write, record_history=False)
    assert ok, message
    counted["files"].clear()
    assert inspect.search(tmp_path, "oolong")["results"][0]["path"] == "topics/tea.md"
    assert counted["files"] == []


def test_a_failing_index_does_not_fail_a_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.state.memory.management.transaction import staged_edit

    def fail(*_args) -> None:
        raise OSError("disk full")
    monkeypatch.setattr(inspect, "follow_files", fail)
    ok, message = staged_edit(
        tmp_path, lambda stage: _file(stage / "topics/tea.md", ["The owner prefers oolong."]), record_history=False)
    assert ok, message
    assert (tmp_path / "topics/tea.md").is_file()


def test_the_origin_follows_the_record_of_installed_files(tmp_path: Path) -> None:
    """A file another tool wrote is ``outside``, and no longer once a person has saved it here."""
    from openprogram.state.memory.management.transaction import staged_edit

    def origin() -> str:
        return inspect.search(tmp_path, "quokka")["results"][0]["origin"]
    ok, message = staged_edit(
        tmp_path, lambda stage: _file(stage / "topics/tea.md", ["The owner prefers oolong."]), record_history=False)
    assert ok, message
    _file(tmp_path / "topics/quokka.md", ["The quokka was seen in March."])
    assert origin() == "outside"
    ok, message = staged_edit(
        tmp_path, lambda stage: _file(stage / "topics/quokka.md", ["The quokka was seen in April."]),
        record_history=False)
    assert ok, message
    assert origin() == "person"


def test_a_recall_that_fails_is_told_once_and_stops_no_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from openprogram.state.memory import local_backend, project_layer

    def fail(_session_id: str):
        raise OSError("disk full")
    monkeypatch.setattr(project_layer, "read_layers", fail)
    monkeypatch.setattr(local_backend, "_failed_recalls", set())
    backend = local_backend.LocalMemoryBackend()
    assert backend.search("where is the harbour") == backend.search("where is the harbour") == ""
    assert [record.levelname for record in caplog.records if "disk full" in record.message] == ["WARNING"]


def test_a_backup_leaves_the_index_out(tmp_path: Path) -> None:
    from openprogram.operations import backup

    assert backup._excluded(TopicIndex.place(tmp_path))


def test_a_file_that_cannot_be_read_for_a_moment_keeps_its_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Too many open files, say. Its time and size stay the same, so nothing else would have it read again."""
    _file(tmp_path / "topics/tea.md", ["The owner prefers oolong."])
    _file(tmp_path / "topics/new.md", ["The quokka is here."])
    refused = {"new.md"}
    read = Path.read_bytes

    def reading(path: Path) -> bytes:
        if path.name in refused:
            raise OSError(24, "Too many open files")
        return read(path)
    monkeypatch.setattr(Path, "read_bytes", reading)
    assert inspect.search(tmp_path, "oolong")["results"] and not inspect.search(tmp_path, "quokka")["results"]
    index = TopicIndex.at(tmp_path)
    written = index.state("changed")
    monkeypatch.setattr(TopicIndex, "note", lambda *_args: pytest.fail("a search that read nothing wrote"))
    inspect.search(tmp_path, "oolong")
    monkeypatch.undo()
    assert index.state("changed") == written
    assert inspect.search(tmp_path, "quokka")["results"]

    monkeypatch.setattr(Path, "read_bytes", reading)
    refused.add("tea.md")
    os.utime(tmp_path / "topics/tea.md")
    assert inspect.search(tmp_path, "oolong")["results"]


def test_a_folder_that_cannot_be_listed_for_a_moment_empties_no_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counted,
) -> None:
    _memory(tmp_path, 20)
    first = inspect.search(tmp_path, "atlas retry")
    counted["files"].clear()

    def refuse(_folder):
        raise OSError(24, "Too many open files")
    with monkeypatch.context() as patch:
        patch.setattr(index_module.os, "scandir", refuse)
        assert inspect.search(tmp_path, "atlas retry") == first
    assert inspect.search(tmp_path, "atlas retry") == first
    assert counted["files"] == []


def test_the_wait_is_for_all_layers_and_both_methods_together(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.state.memory.retrieval.layers import Layer, LayeredMemory

    waits = []

    class Searches:
        def search(self, *_args, wait, **_kwargs):
            waits.append(wait)
            time.sleep(0.03)
            return []
    monkeypatch.setattr(inspect, "_bm25_index", lambda _root: Searches())
    monkeypatch.setattr(inspect, "_embedding_index", lambda _root: Searches())
    LayeredMemory([Layer("project", tmp_path / "a"), Layer("personal", tmp_path / "b")]).search(
        "atlas", method="hybrid", hybrid_weighting="balanced", file_boost=False, wait=0.05)
    assert len(waits) == 4
    assert waits == sorted(waits, reverse=True) and waits[0] <= 0.0501 and waits[1] <= 0.0201 and waits[2:] == [0.0, 0.0]


def test_a_search_does_not_wait_for_the_thread_that_encodes_the_rest(tmp_path: Path) -> None:
    np = pytest.importorskip("numpy")
    from openprogram.state.memory.retrieval.embedding import MemoryEmbeddingIndex

    class Encoder:
        def encode(self, texts):
            if len(texts) > 1:
                searched.wait(0.05)
            return np.ones((len(texts), 2), dtype="<f4")
    searched = threading.Event()
    _memory(tmp_path, 400, each=10)     # 63 batches, 3 s until the search has its answer
    inspect.search(tmp_path, "atlas")
    vectors = MemoryEmbeddingIndex(tmp_path, encoder=Encoder(), enable_disk_cache=False)
    assert vectors.search("atlas", wait=0.0)
    background = vectors._in_background
    assert background is not None and background.is_alive()
    time.sleep(0.1)
    began = time.monotonic()
    assert vectors.search("atlas", wait=0.0)
    waited = time.monotonic() - began
    assert background.is_alive(), "all was encoded before the search came"
    assert waited < 1.5
    searched.set()
    background.join(60)
    assert len(vectors._numbers) == len(set(vectors._numbers)) == 4000 and len(vectors._vectors) == 4000
