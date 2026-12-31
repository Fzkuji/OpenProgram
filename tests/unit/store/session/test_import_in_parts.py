"""A long conversation of another app is read, passed on and written a part at a time."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openprogram.state.store.session.external_import import bring, claude_code, live, writer
from openprogram.state.store.session.external_import.reading import decode, encode
from tests.unit.store.session.test_external_import_readings import (  # noqa: F401 - fixtures
    APPS, SECRET, _apart_from_this_computer, _Claude, _entries, _follower, _held, _name, _sync, _texts, make_store,
)


def _parts(item, entry_of, characters, **kw):
    return bring.read_parts(item, entry_of, characters=characters, **kw)


def _bring(source, store, characters):
    """How many readings each conversation came in."""
    counts = []
    for item in source.items():
        counts.append(0)
        for reading in _parts(item, lambda item=item: _entries(store).get(_name(item)) or {}, characters):
            text = json.dumps(encode(item, reading))
            assert SECRET not in text
            [row] = _sync([decode(json.loads(text))], store) or [{"status": "unchanged"}]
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
        _sync(source.items(), at_once)
        [count] = _bring(source, in_parts, 1)
        assert count >= 6
        assert _held(in_parts) == _held(at_once)
    assert _bring(source, in_parts, 1) == [1]  # it stands as it is


@pytest.mark.parametrize("app", ["claude-app", "codex"])
def test_a_conversation_here_in_part_is_not_taken_for_whole(app, tmp_path, make_store) -> None:  # noqa: F811
    source, store = APPS[app](tmp_path / "source"), make_store()
    source.write([0, 1, 2, 3])
    [item] = source.items()
    readings = _parts(item, lambda: _entries(store).get(_name(item)) or {}, 1)
    first = next(readings)
    _sync([decode(encode(item, first))], store)
    assert first.more and _entries(store)[_name(item)]["turns"] == 1
    # The process ended here: the next pass goes on from where the conversation says.
    [row] = _sync(source.items(), store)
    assert (row["status"], row["turns_added"]) == ("appended", 3)
    assert len(_texts(store, row["session_id"])) == 8


def test_nothing_more_is_read_when_a_part_was_not_written(tmp_path, make_store) -> None:  # noqa: F811
    source = _Claude(tmp_path / "source")
    source.write([0, 1, 2, 3])
    [item] = source.items()
    assert len(list(_parts(item, dict, 1))) == 1


def test_a_rewound_conversation_is_told_from_the_whole_of_it(tmp_path, make_store) -> None:  # noqa: F811
    source, store = _Claude(tmp_path / "source"), make_store()
    source.write([0, 1, 2, 3])
    _sync(source.items(), store)
    source.write([0, 1, 7, 8, 9, 10, 11])
    [item] = source.items()
    [reading] = _parts(item, lambda: _entries(store)[_name(item)], 1)
    assert not reading.more and len(reading.news.turns) == 7 and reading.news.whole


def test_the_parts_of_a_transcript_are_its_turns(tmp_path) -> None:
    source = _Claude(tmp_path)
    source.write(range(8))
    path = source.items()[0].transcript
    whole = claude_code.parse(path)
    parts = [(list(part.turns), part.more, (part.title, part.cwd, part.model)) for part in claude_code.parse_parts(path, 1)]
    assert [len(turns) for turns, _more, _facts in parts] == list(range(1, 9))
    assert [more for _turns, more, _facts in parts] == [True] * 7 + [False]
    assert parts[-1][0] == whole.turns
    assert {facts for _turns, _more, facts in parts} == {(whole.title, whole.cwd, whole.model)}


def test_the_follower_writes_a_long_conversation_in_parts(tmp_path, make_store, monkeypatch) -> None:  # noqa: F811
    source, store = _Claude(tmp_path / "source"), make_store()
    source.write(range(6))
    follower = _follower(tmp_path, store, claude_homes=[source.apps.claude_home])
    follower.claude_apps = [source.apps.claude_app]
    monkeypatch.setattr(live, "READ_CHARACTERS", 1)
    written, sync = [], bring.sync

    def counted(found, **kw):
        written.append(sum(bool(turn.blocks) for item in found for turn in item.reading.news.turns))
        return sync(found, **kw)

    monkeypatch.setattr(bring, "sync", counted)
    follower.wake(everything=True)
    [session_id] = follower.sessions_changed
    assert written == [1] * 6 and len(_texts(store, session_id)) == 12


def test_existing_multipart_conversation_without_digest_or_on_whole_retry_aligns_whole(tmp_path, make_store) -> None:  # noqa: F811
    """An existing session whose entry lacks ``digest`` (or retries with ``whole=True``) must
    never feed a partial ``more=True`` slice into ``_align`` and stall forever on part 0."""
    from openprogram.state.store.session.external_import.followed import SPACE

    source, store = _Claude(tmp_path / "source"), make_store()
    source.write([0, 1, 2, 3])
    [created] = _sync(source.items(), store)
    sid = created["session_id"]

    # Simulate a legacy entry with turns=4 but no digest, then append turns 4 and 5.
    key = _name(source.items()[0])
    pair = store._open(sid)
    assert pair is not None
    with store._head_file_lock(pair[0]), pair[0].writing() as w:
        entry = dict(w.get(SPACE, key) or {})
        entry.pop("digest", None)
        entry.pop("before", None)
        entry.pop("turn", None)
        entry.pop("blocks", None)
        w.put(SPACE, key, entry)

    source.write([0, 1, 2, 3, 4, 5])
    [item] = source.items()
    readings = list(_parts(item, lambda: _entries(store)[_name(item)], 1))
    assert len(readings) == 1
    assert not readings[0].more and readings[0].news.whole and len(readings[0].news.turns) == 6
    [row] = _sync([decode(json.loads(json.dumps(encode(item, readings[0]))))], store)
    assert (row["status"], row["turns_added"]) == ("appended", 2)
    assert len(_texts(store, sid)) == 12
    assert "digest" in _entries(store)[_name(item)]

    # Retrying with whole=True on an existing multi-part conversation also aligns whole.
    source.write([0, 1, 2, 3, 4, 5, 6])
    [item2] = source.items()
    whole_readings = list(_parts(item2, lambda: _entries(store)[_name(item2)], 1, whole=True))
    assert len(whole_readings) == 1
    assert not whole_readings[0].more and whole_readings[0].news.whole and len(whole_readings[0].news.turns) == 7
