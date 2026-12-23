"""Files of a conversation: kept once by content, named without their folder, deleted with the last node that names them."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openprogram.state.messages.attachment_markers import find_markers, format_marker
from openprogram.state.store.record import copy, removal
from openprogram.state.store.record.files import HOME
from openprogram.state.store.record.nodes import NewPart
from openprogram.state.store.record.record import record_at
from openprogram.state.store.record.schema import HELD
from openprogram.state.store.session.files import held, media
from openprogram.state.store.session.nodes import ROLE_CODE, Call
from openprogram.state.store.session.session_store import SessionStore

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 40


@pytest.fixture
def store(tmp_path):
    return SessionStore(tmp_path / "state" / "projects")


def _file_names(folder: Path) -> list[str]:
    files = folder / "files"
    return sorted(os.listdir(files)) if files.is_dir() else []


def _send(store: SessionStore, session: str, id: str, content: bytes, name: str = "a note.txt", **more) -> Path:
    path = held.hold(store._session_dir(session), content, name=name, attached=True)
    store.append_message(session, {"id": id, "role": "user", "content": "see\n" + format_marker(name, path, len(content)), **more})
    return path


def _stored_texts(folder: Path) -> str:
    """Every value of the record as SQLite holds it, unpacked."""
    from openprogram.state.store.record.packing import unpack

    record = record_at(folder)
    texts = []
    with sqlite3.connect(f"file:{folder / 'record.sqlite'}?mode=ro", uri=True) as db:
        for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            for row in db.execute(f"SELECT * FROM {table}"):
                for cell in row:
                    if isinstance(cell, bytes):
                        cell = unpack(cell)
                    texts.append(str(cell))
    for name in _file_names(folder):
        if name.endswith(".zst"):
            texts.append(unpack(record.files.read(name)))
    return "\n".join(texts)


def test_no_value_of_a_conversation_names_its_folder(store):
    store.create_session("s", "main")
    folder = store._session_dir("s")
    path = _send(store, "s", "u1", b"hello")
    picture = media.save(folder, base64.b64encode(PNG).decode(), "image/png")
    store.append_message("s", {"id": "u2", "role": "user", "predecessor": "u1", "content": "look", "media": [{**picture, "index": 1}]})
    node = Call(id="c1", role=ROLE_CODE, name="report", output="\n".join(f"line {n}" for n in range(9000)), metadata={})
    store.spill_large_node("s", node)
    from openprogram.state.store.session.session_node_writer import SessionNodeWriter
    SessionNodeWriter(store, "s").append(node)

    texts = _stored_texts(folder)
    assert str(folder) not in texts and os.path.realpath(folder) not in texts
    assert texts.count(HOME) == 3
    # Whoever reads has the whole path.
    fresh = SessionStore(store.root_path)
    messages = {message["id"]: message for message in fresh.get_messages("s")}
    assert find_markers(messages["u1"]["content"])[0][2] == str(path)
    assert messages["u2"]["media"][0]["path"] == picture["path"]
    assert len(_file_names(folder)) == 3


@pytest.mark.parametrize("folder", ["state", 'with "quotes" and \\ slashes', "名字"])
def test_a_text_comes_back_as_it_was_and_follows_the_folder(tmp_path, folder):
    if os.name == "nt" and '"' in folder:
        pytest.skip("not a name on Windows")
    store = SessionStore(tmp_path / folder / "projects")
    store.create_session("s", "main")
    here = store._session_dir("s")
    path = held.hold(here, b"hello", name="a.txt", attached=True)
    text = f"plain {path} real {os.path.realpath(path)} marker {format_marker('a.txt', path, 5)} and {here}-beside"
    store.append_message("s", {"id": "u1", "role": "user", "content": text, "media": [{"sha": path.stem, "path": str(path)}]})
    fresh = SessionStore(store.root_path)
    [message] = [m for m in fresh.get_messages("s") if m["id"] == "u1"]
    assert message["content"] == text and message["media"][0]["path"] == str(path)

    copy(record_at(here), tmp_path / "copy.sqlite")
    moved = tmp_path / "elsewhere" / "conversations" / "s"
    moved.mkdir(parents=True)
    shutil.copy(tmp_path / "copy.sqlite", moved / "record.sqlite")
    shutil.copytree(here / "files", moved / "files")
    there = SessionStore(tmp_path / "elsewhere" / "projects")
    [message] = [m for m in there.get_messages("s") if m["id"] == "u1"]
    named = Path(find_markers(message["content"])[0][2])
    assert named == moved / "files" / path.name and named.read_bytes() == b"hello"


def test_a_file_goes_with_the_last_message_that_names_it(store):
    store.create_session("s", "main")
    folder = store._session_dir("s")
    first = _send(store, "s", "u1", b"shared")
    assert _send(store, "s", "u2", b"shared", predecessor="u1") == first and len(_file_names(folder)) == 1
    record = record_at(folder)
    assert record.items(HELD) == {}
    removal.purge(record, ["u1"])
    assert first.read_bytes() == b"shared"
    removal.purge(record, ["u2"])
    assert _file_names(folder) == []


def test_a_purge_leaves_a_file_that_a_message_is_about_to_name(store):
    store.create_session("s", "main")
    folder = store._session_dir("s")
    path = _send(store, "s", "u1", b"shared")
    held.hold(folder, b"shared", name="again.txt", attached=True)       # an upload; its message comes later
    removal.purge(record_at(folder), ["u1"])
    assert path.is_file()
    store.append_message("s", {"id": "u2", "role": "user", "predecessor": "u1", "content": format_marker("again.txt", path, 6)})
    assert record_at(folder).items(HELD) == {} and path.is_file()
    removal.purge(record_at(folder), ["u2"])
    assert _file_names(folder) == []


def test_two_calls_that_hold_the_same_content_each_name_it(store):
    """The whole of a long result: the first node does not take the hold of the second."""
    from openprogram.state.store.session.session_node_writer import SessionNodeWriter
    store.create_session("s", "main")
    folder = store._session_dir("s")
    writer = SessionNodeWriter(store, "s")
    paths = [held.hold(folder, b"long output", name="result.txt") for _ in range(2)]
    assert paths[0] == paths[1]
    for id in ("c1", "c2"):
        writer.append(Call(id=id, role=ROLE_CODE, name="bash", output=f"Full text saved to {paths[0]} (3 lines)"))
    record = record_at(folder)
    assert record.items(HELD) == {}
    assert record.read(lambda db: db.execute("SELECT count(*) FROM file").fetchone()[0]) == 2
    # A path that only stands in what a command put out keeps nothing.
    writer.append(Call(id="c3", role=ROLE_CODE, name="bash", output=f"ls: {paths[0]}"))
    assert record.read(lambda db: db.execute("SELECT count(*) FROM file").fetchone()[0]) == 2


def test_what_nobody_named_goes_after_a_week(store, monkeypatch):
    store.create_session("s", "main")
    folder = store._session_dir("s")
    path = held.hold(folder, b"never sent", name="draft.txt", attached=True)
    old = time.time() - 2 * 24 * 3600
    os.utime(path, (old, old))
    assert removal.sweep_files(record_at(folder)) == 0 and path.is_file()
    later = time.time_ns() // 1_000_000 + 8 * 24 * 3600 * 1000
    monkeypatch.setattr(removal, "now", lambda: later)
    assert removal.sweep_files(record_at(folder)) == 1 and _file_names(folder) == []


_KILLED = """
import os, sys
from pathlib import Path
from openprogram.state.store.record.record import record_at
folder, moment = Path(sys.argv[1]), sys.argv[2]
record = record_at(folder)
kept = record.keep(b"half", name="half.txt")
if moment == "kept":
    os._exit(9)
with record.write() as w:
    w.database.files.publish(kept)
    os._exit(9)
"""


@pytest.mark.parametrize("moment", ["kept", "named"])
def test_a_kill_between_the_file_and_its_row_leaves_nothing_after_the_sweep(store, moment):
    store.create_session("s", "main")
    folder = store._session_dir("s")
    whole = _send(store, "s", "u1", b"whole")
    ended = subprocess.run([sys.executable, "-c", _KILLED, str(folder), moment], timeout=60, check=False)
    assert ended.returncode == 9 and len(_file_names(folder)) == 2
    record = record_at(folder)
    assert removal.sweep_files(record) == 0     # a write may be about to name it
    for name in _file_names(folder):
        old = time.time() - 2 * 24 * 3600
        os.utime(folder / "files" / name, (old, old))
    assert removal.sweep_files(record) == 1 and _file_names(folder) == [whole.name]


def test_a_message_sent_on_to_another_conversation_has_its_files_there(store):
    store.create_session("one", "main")
    store.create_session("two", "main")
    path = _send(store, "one", "u1", b"hello")
    store.append_message("two", {"id": "u1", "role": "user", "content": format_marker("a note.txt", path, 5)})
    [message] = [m for m in store.get_messages("two") if m["id"] == "u1"]
    copy = Path(find_markers(message["content"])[0][2])
    assert copy == store._session_dir("two") / "files" / path.name
    store.delete_session("one")
    assert copy.read_bytes() == b"hello"


def test_a_copied_conversation_names_its_own_files(store):
    from openprogram.runtime.context.session_dag.branch_session import branch_session
    from openprogram.state.store.session.session_node_writer import SessionNodeWriter
    store.create_session("one", "main")
    folder = store._session_dir("one")
    attached = _send(store, "one", "u1", b"hello")
    result = held.hold(folder, b"the whole", name="result.txt")
    SessionNodeWriter(store, "one", advance_head=False).append(
        Call(id="c1", role=ROLE_CODE, name="bash", output=f"Full text saved to {result} (3 lines)", caller="a1"))
    store.append_message("one", {"id": "a1", "role": "assistant", "content": "done", "predecessor": "u1"})
    new = branch_session("one", "a1", store=store)
    there = store._session_dir(new)
    assert str(folder) not in json.dumps([[n.output, n.metadata] for n in store.get_nodes(new)], default=str)
    assert _file_names(there) == sorted([attached.name, result.name])
    assert record_at(there).items(HELD) == {}


def test_an_upload_is_hashed_and_written_once(store, monkeypatch):
    """Looking at a message again writes nothing; the same content is one file."""
    store.create_session("s", "main")
    folder = store._session_dir("s")
    first = held.hold(folder, b"x" * 1000, name="a.txt", attached=True)
    stamp = record_at(folder).read(lambda db: db.execute("SELECT max(changed) FROM item").fetchone()[0])
    assert held.hold(folder, b"x" * 1000, name="a.txt", attached=True) == first
    assert record_at(folder).read(lambda db: db.execute("SELECT max(changed) FROM item").fetchone()[0]) == stamp
    assert first.stem == hashlib.sha256(b"x" * 1000).hexdigest()


def test_a_file_goes_when_its_message_names_it_no_longer(store):
    """Another agent took the picture out of its turn: it is in no file of the conversation afterwards."""
    store.create_session("s", "main")
    folder, record = store._session_dir("s"), store._open("s")[0].record
    picture = media.save(folder, base64.b64encode(PNG).decode(), "image/png")
    note = _send(store, "s", "u1", b"hello", source="import", media=[{**picture, "index": 1}])
    assert _file_names(folder) == sorted([note.name, Path(picture["path"]).name])

    with record.write() as w:
        w.set(w.find("u1"), attrs={"media": None})
    removal.clean(record)
    assert _file_names(folder) == [note.name]

    with record.write() as w:       # what is still named stays
        w.correct(w.find("u1"), parts={0: NewPart("text", "see it again\n" + format_marker("n.txt", note, 5))}, revised=True)
    removal.clean(record)
    assert _file_names(folder) == [note.name]
    with record.write() as w:
        w.correct(w.find("u1"), parts={0: NewPart("text", "see nothing")}, revised=True)
    removal.clean(record)
    assert _file_names(folder) == [] and record.read(lambda db: db.execute("SELECT count(*) FROM file").fetchone()) == (0,)


def test_a_picture_looked_at_again_inside_a_write_is_not_held(store):
    """An import compares a turn with the one that is here: a hold nobody takes over would keep a picture for a week."""
    store.create_session("s", "main")
    folder, conversation = store._session_dir("s"), store._open("s")[0]
    data = base64.b64encode(PNG).decode()
    picture = media.save(folder, data, "image/png")
    store.append_message("s", {"id": "u1", "role": "user", "content": "look", "media": [{**picture, "index": 1}]})
    with conversation.writing() as w:
        assert media.save(folder, data, "image/png") == picture
        w.set(w.find("u1"), attrs={"media": None})
    removal.clean(conversation.record)
    assert conversation.record.items(HELD) == {} and _file_names(folder) == []


def test_the_record_is_read_in_a_folder_json_spells_differently(tmp_path):
    """A conversation backed up on macOS is restored on Windows, whose paths have backslashes."""
    if os.name == "nt":
        pytest.skip("its folders are always spelled differently")
    store = SessionStore(tmp_path / "state" / "projects")
    store.create_session("s", "main")
    here = store._session_dir("s")
    path = _send(store, "s", "u1", b"hello", media=[{"sha": "0", "path": str(here / "files" / "x.png")}])
    moved = tmp_path / 'C:\\Users "me"' / "conversations" / "s"
    moved.mkdir(parents=True)
    copy(record_at(here), moved / "record.sqlite", files=True)
    [message] = [m for m in SessionStore(moved.parents[1] / "projects").get_messages("s") if m["id"] == "u1"]
    assert message["media"][0]["path"] == str(moved / "files" / "x.png")
    assert (moved / "files" / path.name).read_bytes() == b"hello"
