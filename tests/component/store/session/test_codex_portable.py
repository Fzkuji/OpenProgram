"""Codex rollouts written so a thread goes on with OpenAI itself, and threads
moved between providers in their files and rows, as magpie does
(``internal/sessions/codex_portable.go``, ``codex_provider.go``)."""
from __future__ import annotations

import json
import os
import sqlite3

import pytest
import zstandard

from openprogram.host._platform import locking
from openprogram.state.store.session.external_import import codex_portable, codex_threads

THREAD = "0193a4b2-1111-7222-8333-944455566677"
NAME = f"rollout-2026-10-02T09-00-00-{THREAD}.jsonl"


def _line(record) -> bytes:
    return json.dumps(record, separators=(",", ":")).encode() + b"\n"


def _meta(provider="openprogram", mode=None):
    payload = {"id": THREAD, "cwd": "/work", "model_provider": provider}
    if mode:
        payload["history_mode"] = mode
    return {"type": "session_meta", "timestamp": "t", "payload": payload}


OURS = {"type": "response_item", "timestamp": "t", "payload": {
    "type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "plan"}],
    "encrypted_content": "opgw1." + "x" * 80}}
OPENAI = {"type": "response_item", "timestamp": "t", "payload": {
    "type": "reasoning", "id": "rs_2", "summary": [], "encrypted_content": "gAAAAopenai"}}
COMPACTED = {"type": "compacted", "timestamp": "t", "payload": {"message": "", "replacement_history": [
    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    OURS["payload"], OPENAI["payload"]]}}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(codex_portable, "_state_path", lambda: tmp_path / "state" / "codex-portable.json")
    home = tmp_path / "codex"
    (home / "sessions").mkdir(parents=True)
    (home / "thread-writer-locks").mkdir()
    return home


def _write(home, lines, *, name=NAME, packed=False, old=True):
    data = b"".join(_line(r) for r in lines)
    path = home / "sessions" / (name + (".zst" if packed else ""))
    path.write_bytes(zstandard.ZstdCompressor().compress(data) if packed else data)
    if old:
        os.utime(path, (1_000_000, 1_000_000))
    return path


def _records(path):
    return [json.loads(line) for line in codex_portable.read_lines(path)]


def test_unsealed_reasoning_is_retired_and_openais_kept(home) -> None:
    path = _write(home, [_meta(), OURS, OPENAI, COMPACTED])
    before = [len(line) for line in codex_portable.read_lines(path)]
    rewritten, held = codex_portable.port_rollouts(home)
    assert rewritten == [path] and held == []
    meta, ours, openai, compacted = _records(path)
    assert ours["payload"] == {"type": codex_portable.RETIRED, "summary": [{"type": "summary_text", "text": "plan"}]}
    assert openai == OPENAI
    assert [i["type"] for i in compacted["payload"]["replacement_history"]] == ["message", "reasoning"]
    # every line keeps its length and the file its time
    assert [len(line) for line in codex_portable.read_lines(path)] == before
    assert path.stat().st_mtime == 1_000_000
    # a second pass finds nothing new
    assert codex_portable.port_rollouts(home) == ([], [])


def test_another_providers_thread_and_a_held_thread_are_left(home) -> None:
    theirs = _write(home, [_meta("azure"), OURS])
    assert codex_portable.port_rollouts(home) == ([], [])
    assert _records(theirs)[1] == OURS

    theirs.unlink()
    path = _write(home, [_meta(), OURS], packed=True, old=False)
    lock = open(home / "thread-writer-locks" / f"{THREAD}.lock", "w")
    locking.whole_file_flock(lock.fileno(), locking.LOCK_EX)
    try:
        assert codex_portable.port_rollouts(home) == ([], [path])
    finally:
        lock.close()
    # left for the next pass, which writes it once the Codex lets it go
    assert codex_portable.port_rollouts(home) == ([path], [])
    assert _records(path)[1]["payload"]["type"] == codex_portable.RETIRED


def test_a_paginated_rollouts_line_never_grows() -> None:
    line = b'{"a":1}\n'
    assert codex_portable.fit_line(line, b'{"a":12}', True) == (line, False)
    assert codex_portable.fit_line(line, b'{"a":12}', False) == (b'{"a":12}\n', True)
    assert codex_portable.fit_line(b'{"a":123}\n', b'{"a":1}', True) == (b'{"a":1}  \n', True)


def _db(home, provider="openprogram"):
    for n in (4, 5):
        with sqlite3.connect(home / f"state_{n}.sqlite") as connection:
            connection.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT, source TEXT)")
            connection.execute("INSERT INTO threads VALUES (?,?,?)", (THREAD, provider, "vscode"))


def _providers(home):
    out = []
    for n in (4, 5):
        with sqlite3.connect(home / f"state_{n}.sqlite") as connection:
            out.append(connection.execute("SELECT model_provider FROM threads").fetchone()[0])
    return out


def test_a_moved_thread_moves_in_its_files_and_every_state_database(home) -> None:
    _db(home)
    plain = _write(home, [_meta(), OURS])
    packed = _write(home, [_meta(mode="paginated"), OURS], name=NAME.replace(".jsonl", f"_{THREAD}.jsonl"), packed=True)
    assert codex_threads.move_provider(home, "openai", from_provider="openprogram") == 1
    assert _providers(home) == ["openai", "openai"]
    assert _records(plain)[0]["payload"]["model_provider"] == "openai"
    # a paginated rollout keeps its line's length; the row carries the move
    meta_line = codex_portable.read_lines(packed)[0]
    assert json.loads(meta_line)["payload"]["model_provider"] == "openai"
    assert len(meta_line) == len(_line(_meta(mode="paginated")))
    assert not (home / "thread-writer-locks" / f"{THREAD}.lock").exists()


def test_a_thread_just_written_or_open_in_a_codex_is_left(home) -> None:
    _db(home)
    path = _write(home, [_meta(), OURS])
    os.utime(path, None)
    assert codex_threads.move_provider(home, "openai", from_provider="openprogram") == 0
    assert _providers(home) == ["openprogram", "openprogram"]

    os.utime(path, (1_000_000, 1_000_000))
    lock = open(home / "thread-writer-locks" / f"{THREAD}.lock", "w")
    locking.whole_file_flock(lock.fileno(), locking.LOCK_EX)
    try:
        assert codex_threads.move_provider(home, "openai", from_provider="openprogram") == 0
        # a thread named (the engine's next turn is on it) moves by its rows
        assert codex_threads.move_provider(home, "openai", thread_ids=[THREAD]) == 1
    finally:
        lock.close()
    assert _providers(home) == ["openai", "openai"]
    assert _records(path)[0]["payload"]["model_provider"] == "openprogram"


def test_a_lock_on_part_of_a_file_is_seen_and_let_go(tmp_path) -> None:
    """agy and Codex choose the bytes they lock; a lock on any of them counts."""
    from openprogram.models.usage.harnesses.manage import _held_lock
    path = tmp_path / "conversation.lock"
    assert _held_lock(path) is False
    with open(path, "wb") as theirs:
        assert _held_lock(path) is False
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(theirs.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            locking.flock(theirs.fileno(), locking.LOCK_EX)
        assert _held_lock(path) is True
    assert _held_lock(path) is False


def test_no_codex_takes_a_thread_while_it_is_held_here(home) -> None:
    lock = home / "thread-writer-locks" / f"{THREAD}.lock"
    with codex_portable.take_thread(home, THREAD, create=True):
        with open(lock, "r+b") as codex, pytest.raises(OSError):
            locking.whole_file_flock(codex.fileno(), locking.LOCK_EX | locking.LOCK_NB)
    assert not lock.exists()


def test_iter_lines_streams_packed_rollout(home) -> None:
    rows = [_meta(), OURS, OPENAI, COMPACTED]
    expected = [_line(r) for r in rows]
    path = _write(home, rows, packed=True)
    streamed = list(codex_portable.iter_lines(path))
    assert streamed == expected
    assert codex_portable.read_lines(path) == expected
