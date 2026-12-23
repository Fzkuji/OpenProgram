"""A long conversation of another app is read, passed on and written a part at a time."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openprogram.state.store.session.external_import import app_sync, claude_code, codex_sync, codex_threads, live, writer
from openprogram.state.store.session.external_import.reading import decode, encode
from tests.unit.store.session.test_external_import_readings import (  # noqa: F401 - fixtures
    APPS, SECRET, _apart_from_this_computer, _Claude, _entries, _follower, _held, _name, _sync, _texts, make_store,
)


def _parts(item, entry_of, characters, **kw):
    read = codex_sync.read_parts if isinstance(item, codex_threads.Thread) else app_sync.read_parts
    return read(item, entry_of, characters=characters, **kw)


def _bring(source, store, root, characters):
    """How many readings each conversation came in."""
    counts = []
    for item in source.items():
        counts.append(0)
        for reading in _parts(item, lambda item=item: _entries(root).get(_name(item)) or {}, characters):
            text = json.dumps(encode(item, reading))
            assert SECRET not in text
            [row] = _sync([decode(json.loads(text))], store, root) or [{"status": "unchanged"}]
            assert row["status"] in ("created", "appended", "unchanged")
            counts[-1] += 1
    return counts


@pytest.mark.parametrize("app", APPS)
def test_a_conversation_in_parts_ends_as_one_read_at_once(app, tmp_path, make_store, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(writer, "time", SimpleNamespace(time=lambda: 1_797_000_000.0))
    source = APPS[app](tmp_path / "source")
    at_once, in_parts = make_store("at-once"), make_store("in-parts")
    for turns in (range(6), range(15)):
        source.write(list(turns))
        _sync(source.items(), at_once, tmp_path / "one")
        [count] = _bring(source, in_parts, tmp_path / "two", 1)
        assert count >= 6
        assert _held(in_parts, tmp_path / "two") == _held(at_once, tmp_path / "one")
    assert _bring(source, in_parts, tmp_path / "two", 1) == [1]  # it stands as it is


@pytest.mark.parametrize("app", ["claude-app", "codex"])
def test_a_conversation_here_in_part_is_not_taken_for_whole(app, tmp_path, make_store) -> None:  # noqa: F811
    source, store, root = APPS[app](tmp_path / "source"), make_store(), tmp_path / "ledger"
    source.write([0, 1, 2, 3])
    [item] = source.items()
    readings = _parts(item, lambda: _entries(root).get(_name(item)) or {}, 1)
    first = next(readings)
    _sync([decode(encode(item, first))], store, root)
    assert first.more and _entries(root)[_name(item)]["turns"] == 1
    # The process ended here: the next pass goes on from the ledger.
    [row] = _sync(source.items(), store, root)
    assert (row["status"], row["turns_added"]) == ("appended", 3)
    assert len(_texts(store, row["session_id"])) == 8


def test_nothing_more_is_read_when_a_part_was_not_written(tmp_path, make_store) -> None:  # noqa: F811
    source = _Claude(tmp_path / "source")
    source.write([0, 1, 2, 3])
    [item] = source.items()
    assert len(list(_parts(item, dict, 1))) == 1


def test_a_rewound_conversation_is_told_from_the_whole_of_it(tmp_path, make_store) -> None:  # noqa: F811
    source, store, root = _Claude(tmp_path / "source"), make_store(), tmp_path / "ledger"
    source.write([0, 1, 2, 3])
    _sync(source.items(), store, root)
    source.write([0, 1, 7, 8, 9, 10, 11])
    [item] = source.items()
    [reading] = _parts(item, lambda: _entries(root)[_name(item)], 1)
    assert not reading.more and len(reading.text["turns"]) == 7


def test_the_parts_of_a_transcript_are_its_turns(tmp_path) -> None:
    source = _Claude(tmp_path)
    source.write(range(8))
    path = source.items()[0].transcript
    whole = claude_code.parse(path)
    parts = list(claude_code.parse_parts(path, 1))
    assert [len(part.turns) for part in parts] == list(range(1, 9))
    assert [part.more for part in parts] == [True] * 7 + [False]
    assert parts[-1].turns == whole.turns
    assert {(part.title, part.cwd, part.model) for part in parts} == {(whole.title, whole.cwd, whole.model)}


def test_the_follower_writes_a_long_conversation_in_parts(tmp_path, make_store, monkeypatch) -> None:  # noqa: F811
    source, store = _Claude(tmp_path / "source"), make_store()
    source.write(range(6))
    follower = _follower(tmp_path, store, claude_homes=[source.apps.claude_home])
    follower.claude_apps = [source.apps.claude_app]
    monkeypatch.setattr(live, "READ_CHARACTERS", 1)
    written, sync = [], app_sync.sync

    def counted(**kw):
        written.append(sum(not turn.get("stub") for item in kw["found"] for turn in item.reading.text["turns"]))
        return sync(**kw)

    monkeypatch.setattr(app_sync, "sync", counted)
    follower.wake(everything=True)
    [session_id] = follower.sessions_changed
    assert written == [1] * 6 and len(_texts(store, session_id)) == 12
