"""What the owner purges or deletes is in no file of the package: not in the record, the catalog or the index."""
from __future__ import annotations

import errno
import random
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from openprogram.state.store.catalog import Catalog, Search, clean, delete, follow, purge
from openprogram.state.store.catalog import derived as derived_module
from openprogram.state.store.record import Record, copy, open_record, put_in_place, remove
from openprogram.state.store.record.nodes import NewPart
from tests.support.conversation_catalog import conversation, everything, ids, index
from tests.support.conversation_record import build, call, reply, result, user


def _words(prefix: str, count: int = 40) -> list[str]:
    """Words nothing else has. The first letters of a word are stored once for its neighbours, so the ends are looked for."""
    chance = random.Random(prefix)
    return ["".join(chance.choice("bcdfghjklmnpqrstvwxz") for _ in range(12)) for _ in range(count)]


def _left(root: Path, words: list[str]) -> list[str]:
    found = everything(root)
    return [word for word in words if word[4:].encode() in found]


@pytest.fixture
def crowded(root: Path, catalog: Catalog, search: Search) -> Record:
    """A conversation among others, so that rows move between pages while it is indexed."""
    catalog.attach()
    for i in range(4):
        other = open_record(f"other{i}", create=True, root=root)
        build(other, .5, calls=60, seed=i)
        search.update(other)
        catalog.update(other)
    return conversation(root, "c", "ordinary words", title="ordinary title")


def _follow(record: Record, catalog: Catalog, search: Search) -> None:
    catalog.update(record)
    search.update(record)


def test_a_purge_leaves_no_word_that_only_the_removed_text_had(
        root: Path, catalog: Catalog, search: Search, crowded: Record) -> None:
    said, ran, more = _words("said"), _words("ran"), _words("more")
    title = _words("title", 6)
    user(crowded, "asked", " ".join(said) + " 秘密")
    node = reply(crowded, "a")
    for i in range(0, 40, 4):
        result(crowded, call(crowded, node, f"k{i}", {"command": " ".join(ran[i:i + 2])}), " ".join(ran[i + 2:i + 4]))
        _follow(crowded, catalog, search)
        with crowded.write() as w:
            w.part(node, "text", " ".join(more[i:i + 4]))
            w.put("field", "title", " ".join(title), node=w.find("asked"))
        build(open_record(f"later{i}", create=True, root=root), .05, calls=20, seed=i)
        _follow(open_record(f"later{i}", root=root), catalog, search)
    with crowded.write() as w:
        w.set(node, status="done")
    user(crowded, "kept", "quokkas stay")
    _follow(crowded, catalog, search)
    before = index(search)
    assert len(_left(root, said)) == 40 and len(_left(root, ran)) == 40 and _left(root, title)
    assert ids(search.find("秘密").hits) == ["asked"]

    assert purge(crowded, ["asked", "a"]) is True
    assert _left(root, [*said, *ran, *more, *title]) == []
    for word in (said[0], ran[0], more[0], ran[3][3:], "秘密"):
        assert search.find(word).hits == []
    assert ids(search.find("quokkas stay").hits) == ["kept"]
    assert catalog.conversation("c").title is None and catalog.conversation("c").preview == "quokkas stay"
    # Nothing else was lost.
    gone = {crowded.node(id).n for id in ("asked", "a", *(f"k{i}" for i in range(0, 40, 4)))}
    assert index(search)[0] == [place for place in before[0] if not (place[0] == "c" and place[1] in gone)]
    assert search.state("unclean") is None and catalog.state("unclean") is None


@pytest.mark.parametrize("removed_first", [False, True])
def test_a_deletion_leaves_nothing(
        root: Path, catalog: Catalog, search: Search, crowded: Record, removed_first: bool) -> None:
    said, title = _words("said"), _words("title", 6)
    user(crowded, "asked", " ".join(said))
    with crowded.write() as w:
        w.put("field", "title", " ".join(title))
        w.put("source", "codex:1", {})
    _follow(crowded, catalog, search)
    if removed_first:
        remove(crowded)
        _follow(crowded, catalog, search)
        assert catalog.conversation("c") is None
    assert delete(crowded) is True
    assert search.find(said[0]).hits == [] and catalog.conversation("c") is None     # at once
    assert search.state("unclean") is not None, "whoever deletes would wait for the whole index"
    assert clean(root) is True
    assert _left(root, [*said, *title]) == []
    assert catalog.source("codex:1").fate == "deleted" and "c" not in catalog.stamps()
    assert "c" not in {place[0] for place in index(search)[0]} and catalog.left_open() == []


def test_the_cleaning_stops_when_its_time_is_over_and_goes_on_there(
        root: Path, catalog: Catalog, search: Search, crowded: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    said = _words("said")
    user(crowded, "asked", " ".join(said))
    _follow(crowded, catalog, search)
    monkeypatch.setattr(derived_module, "_SCRUB", 1 << 14)
    delete(crowded)
    steps = 0
    while (done := clean(root, time.monotonic())) is None:
        steps += 1
        assert steps < 5000
    assert done is True and steps > 3 and _left(root, said) == []


def test_a_writer_gets_in_while_the_index_is_cleaned(
        root: Path, catalog: Catalog, search: Search, crowded: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cleaning took the lock again at once, and a writer that asks now and then never found it free."""
    user(crowded, "asked", " ".join(_words("said")))
    _follow(crowded, catalog, search)
    monkeypatch.setattr(derived_module, "_SCRUB", 1 << 15)
    delete(crowded)
    other = Search(root)        # a connection of its own, as another process has
    cleaning = threading.Thread(target=clean, args=(root,))
    cleaning.start()
    try:
        wrote = 0
        while cleaning.is_alive() and wrote < 3:
            other.note(lambda w: None)
            wrote += 1
        assert wrote == 3
    finally:
        cleaning.join(60)
        other.close()


def test_a_long_id_is_forgotten_too(root: Path, catalog: Catalog, search: Search) -> None:
    from openprogram.state.store.record import delete as delete_record
    id = "Long id " * 40
    for how in (delete, delete_record):
        record = conversation(root, id, "needle", title="t")
        _follow(record, catalog, search)
        assert ids(search.find("needle").hits) == ["u1"]
        how(record)
        _follow(record, catalog, search)
        assert catalog.conversation(id) is None and catalog.stamps() == {} and search.unindexed([id]) == [id]
        (root / ".deleted" / Path(record.folder).name).unlink()


def test_what_an_import_replaced_is_gone_after_the_next_clean(
        root: Path, catalog: Catalog, search: Search, crowded: Record) -> None:
    secret = _words("secret")
    with crowded.write() as w:
        node = w.node("i", "user", predecessor=w.head("main"), attrs={"source": "codex:1"})
        w.part(node, "text", " ".join(secret))
        w.advance("main", node)
    _follow(crowded, catalog, search)
    with crowded.write() as w:
        w.correct(node, parts={0: NewPart("text", "cleaned")})
    from openprogram.state.store.record import clean as clean_record
    assert clean_record(crowded) and follow(crowded)
    assert _left(root, secret) == [] and catalog.conversation("c").preview == "cleaned"


def test_a_reader_holds_the_end_of_a_purge_up(
        root: Path, catalog: Catalog, search: Search, crowded: Record) -> None:
    said = _words("said")
    user(crowded, "asked", " ".join(said))
    _follow(crowded, catalog, search)
    reader = sqlite3.connect(search.path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM piece").fetchone()
    assert purge(crowded, ["asked"]) is False
    assert search.state("unclean") is not None and search.find(said[0]).hits == []
    reader.close()
    assert clean(root) is True and _left(root, said) == []


def test_what_is_purged_from_a_record_that_went_back_is_gone_too(
        root: Path, catalog: Catalog, search: Search, crowded: Record, tmp_path: Path) -> None:
    """The rows of the state it had are taken out as a whole, and what they held counts as removed."""
    said = _words("said")
    user(crowded, "asked", " ".join(said))
    copy(crowded, tmp_path / "backup.sqlite")
    user(crowded, "later", "x")
    _follow(crowded, catalog, search)
    put_in_place(tmp_path / "backup.sqlite", crowded.path)
    assert purge(crowded, ["asked"]) is True
    assert _left(root, said) == []


def test_a_clean_that_was_stopped_goes_on(
        root: Path, catalog: Catalog, search: Search, crowded: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    """Killed at any step, or on a full disk: the mark stands until everything is gone."""
    said = _words("said")
    user(crowded, "asked", " ".join(said))
    _follow(crowded, catalog, search)
    monkeypatch.setattr(derived_module, "_SCRUB", 64 * search.PAGE)
    real = search._clean_piece
    steps: list[Any] = []

    def once() -> bool | None:
        if len(steps) % 2:
            steps.append("full")
            raise OSError(errno.ENOSPC, "full")
        steps.append(real())
        return steps[-1]
    monkeypatch.setattr(search, "_clean_piece", once)
    assert purge(crowded, ["asked"]) is False
    tries = 1
    while not search.clean():
        tries += 1
        assert tries < 200 and (search.state("unclean") is not None or _left(root, said) == [])
    assert tries > 3 and _left(root, said) == []


def test_a_purge_during_a_clean_is_cleaned_too(
        root: Path, catalog: Catalog, search: Search, crowded: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _words("first"), _words("second")
    user(crowded, "one", " ".join(first))
    user(crowded, "two", " ".join(second))
    _follow(crowded, catalog, search)
    monkeypatch.setattr(derived_module, "_SCRUB", 64 * search.PAGE)
    real = search._clean_piece
    pieces = []

    def between() -> bool | None:
        pieces.append(search.state("unclean"))
        if (pieces[-1] or 0) > 60 and "two" not in pieces:
            pieces.append("two")
            with crowded.write() as w:
                w.set(w.find("two"), status="purged")
            search.update(crowded)
        return real()
    monkeypatch.setattr(search, "_clean_piece", between)
    purge(crowded, ["one"])
    assert "two" in pieces and pieces[pieces.index("two") + 1:].count(0) >= 1
    search.rest()
    assert [word for word in [*first, *second] if word[4:].encode() in Path(search.path).read_bytes()] == []


def test_the_work_of_a_clean_is_done_in_short_holds(
        root: Path, catalog: Catalog, search: Search, crowded: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    """Writers get in between: no hold of the lock merges or overwrites more than its share."""
    import time
    user(crowded, "asked", "quartz")
    _follow(crowded, catalog, search)
    holds = []
    real = search._clean_piece

    def measured() -> bool | None:
        began = time.process_time()
        try:
            return real()
        finally:
            holds.append(time.process_time() - began)
    monkeypatch.setattr(search, "_clean_piece", measured)
    assert purge(crowded, ["asked"])
    assert len(holds) >= 4 and max(holds) < 0.5, holds
