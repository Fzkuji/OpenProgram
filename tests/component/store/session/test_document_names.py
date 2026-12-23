"""A start asks every conversation for its Jobs, notices and inbox; most have none.

The names of the documents are kept beside the registry with the state of the
logs they were read from, so such a conversation's records are not read. A
log that changed in any way is read again.
"""
from __future__ import annotations

import json

import pytest

from openprogram.state.store.session.files import document_names, session_state_file
from openprogram.state.store.session.session_store.service import SessionStore


@pytest.fixture
def conversations(tmp_path, monkeypatch):
    """Twenty conversations, one with a document, and what a new process reads of them."""
    root = tmp_path / "sessions"
    store = SessionStore(root)
    for number in range(20):
        store.create_session(f"s{number}", "main", title=str(number))
    store.state_file("s3", "jobs.json").write_text("{}")
    folders = {f"s{number}": store._session_dir(f"s{number}") for number in range(20)}
    read = []
    first_read = session_state_file._start
    monkeypatch.setattr(session_state_file, "_start",
                        lambda directory, state: (read.append(directory.name), first_read(directory, state)))

    def another_process():
        document_names.forget(store.root_path)
        for folder in folders.values():
            session_state_file.forget_directory(folder)
        read.clear()

    def sweep(name="jobs.json"):
        found = [sid for sid, folder in folders.items() if store.state_file_at(folder, name).exists()]
        document_names.keep(store.root_path)
        return found

    another_process()
    assert sweep() == ["s3"]
    assert len(read) == 20
    another_process()
    yield store, sweep, read, another_process
    another_process()


def test_a_later_start_reads_only_the_conversations_with_the_document(conversations):
    store, sweep, read, _another = conversations
    assert sweep() == ["s3"]
    assert read == ["s3"]
    with pytest.raises(FileNotFoundError):
        store.state_file("s5", "notices.json").read_text()
    assert sweep("inbox.json") == []
    assert read == ["s3"], "the other documents are answered from the same names"


def test_a_document_written_since_is_seen(conversations):
    store, sweep, read, another = conversations
    store.state_file("s7", "jobs.json").write_text('{"a": 1}')
    assert sweep() == ["s3", "s7"]
    assert store.state_file("s7", "jobs.json").read_text() == '{"a": 1}'
    another()
    assert sweep() == ["s3", "s7"], "one changed conversation does not rewrite the file and is read again"
    assert sorted(read) == ["s3", "s7"]


def test_a_document_written_during_the_first_read_is_not_left_out(conversations, monkeypatch):
    """The state of the logs must not be newer than the names kept with it: the
    next start would not see the document until the log changed again."""
    store, sweep, _read, another = conversations
    (store.root_path / document_names.FILE_NAME).unlink()
    another()
    real = session_state_file.read_files

    def written_meanwhile(directory):
        documents = real(directory)
        if directory.name == "s7" and "jobs.json" not in documents:
            store.write_state_line(directory, "jobs.json", "{}")
            real(directory)
        return documents

    with monkeypatch.context() as patch:
        patch.setattr(session_state_file, "read_files", written_meanwhile)
        sweep()
    document_names.keep(store.root_path)
    another()
    assert sweep() == ["s3", "s7"]


def test_a_replaced_log_is_read_again(conversations):
    store, sweep, read, _another = conversations
    log = store._session_dir("s3") / "main.jsonl"
    without = b"".join(line for line in log.read_bytes().splitlines(keepends=True) if b"jobs.json" not in line)
    log.unlink()
    log.write_bytes(without)
    assert sweep() == []
    assert "s3" in read


def test_a_damaged_or_missing_file_changes_no_answer(conversations):
    store, sweep, read, another = conversations
    path = store.root_path / document_names.FILE_NAME
    folder = str(store._session_dir("s3"))
    for damage in ("{", "[]", json.dumps({"version": 0, "conversations": {folder: [[], []]}}),
                   json.dumps({"version": 1, "conversations": {folder: 1}}),
                   json.dumps({"version": 1, "conversations": {folder: {"names": []}}})):
        path.write_text(damage, encoding="utf-8")
        assert sweep() == ["s3"]
        another()
    path.unlink()
    assert sweep() == ["s3"]


def test_a_read_only_store_writes_nothing(conversations):
    store, _sweep, _read, another = conversations
    path = store.root_path / document_names.FILE_NAME
    path.unlink()
    another()
    reader = SessionStore(store.root_path, read_only=True)
    for number in range(20):
        reader.state_file(f"s{number}", "jobs.json").exists()
    document_names.keep(store.root_path)
    assert not path.exists()
