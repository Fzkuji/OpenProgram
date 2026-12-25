"""Files added to a project folder in a WSL distribution or on an SSH host, and saves there that compare and
write in one command. The machine's client is a stand-in over this computer's POSIX shell."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.host.machines import remote as machine_files, status
from openprogram.host.machines.remote import ABSENT, ChangedThere, RemoteFS
from openprogram.interfaces.server.routes.files import upload
from openprogram.interfaces.server.websocket_actions.files import remote
from tests.component.host.machine_stand_in import KINDS, set_up, shell_folder, use_tool

pytestmark = pytest.mark.skipif(shell_folder() is None, reason="needs a POSIX shell")


@pytest.fixture(params=KINDS)
def box(request, tmp_path, monkeypatch):
    status.forget()
    value = set_up(request.param, tmp_path, monkeypatch)
    app = FastAPI()
    upload.register(app)
    value.app, value.client, value.fs = app, TestClient(app), RemoteFS(value.machine())
    yield value
    status.forget()


def _send(box, path, content, **options):
    return box.client.post("/api/files/upload", params={"project_id": box.project.id, "path": path, **options},
                           content=content)


def _sum(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _left_over(box) -> list[str]:
    return [path.name for path in box.folder.rglob(".openprogram-upload-*")]


def _wait_until(condition) -> bool:
    for _ in range(100):
        if condition():
            return True
        time.sleep(0.1)
    return False


def test_a_file_arrives_whole_with_its_folders(box):
    content = bytes(range(256)) * 12_000 + b"\r\n"
    assert _send(box, "new 夹/it's/big.bin", content).status_code == 200
    assert (box.folder / "new 夹" / "it's" / "big.bin").read_bytes() == content
    assert _send(box, "empty.txt", b"").status_code == 200
    assert (box.folder / "empty.txt").read_bytes() == b""
    # A request without a length is taken in here first.
    assert _send(box, "pieces.txt", iter([b"one ", b"two"])).status_code == 200
    assert (box.folder / "pieces.txt").read_bytes() == b"one two"
    assert _left_over(box) == []


def test_a_name_that_is_taken_is_refused_or_put_in_the_trash(box):
    (box.folder / "a.txt").write_bytes(b"old")
    (box.folder / "sub").mkdir()
    answer = _send(box, "a.txt", b"new")
    assert (answer.status_code, answer.json()["code"]) == (409, "EXISTS")
    assert (box.folder / "a.txt").read_bytes() == b"old"
    for path in ("sub", "a.txt/b.txt"):
        assert _send(box, path, b"new", replace="1").json()["code"] == "EXISTS", path
    assert (box.folder / "sub").is_dir() and (box.folder / "a.txt").read_bytes() == b"old"

    assert _send(box, "a.txt", b"new", replace="1").status_code == 200
    assert (box.folder / "a.txt").read_bytes() == b"new"
    kept = [path for path in (box.home / ".openprogram" / "trash").glob("files/*/items/*")]
    assert [path.read_bytes() for path in kept] == [b"old"]
    assert _send(box, "fresh.txt", b"x", replace="1").status_code == 200
    assert _left_over(box) == []


def test_the_names_that_are_taken_are_known_before_anything_is_sent(box):
    (box.folder / "a b.txt").write_bytes(b"")
    (box.folder / "sub").mkdir()
    asked = ["a b.txt", "sub", "sub/none", "../my app/a b.txt", "no.txt"]
    answer = box.client.post("/api/files/upload/check", json={"project_id": box.project.id, "paths": asked})
    assert answer.json() == {"taken": ["a b.txt", "sub"]}
    assert box.client.post("/api/files/upload/check", json={"project_id": box.project.id, "paths": "x"}).status_code == 400


@pytest.mark.parametrize("path", ["../out.txt", "/etc/x", "sub/", "a\\b"])
def test_a_file_stays_in_the_project_folder(box, path):
    assert _send(box, path, b"x").status_code == 400
    assert not (box.home / "out.txt").exists()


def test_a_transfer_that_ends_early_leaves_nothing(box):
    transfer = remote.incoming(remote.target(box.project.id), "big.bin", 5_000_000)
    assert transfer.write(b"x" * 100_000)
    assert _wait_until(lambda: _left_over(box))
    transfer.cancel()
    assert _wait_until(lambda: not _left_over(box))
    assert not (box.folder / "big.bin").exists()

    # The machine's side ends by itself with too few bytes: the file is not taken for a whole one.
    transfer = remote.incoming(remote.target(box.project.id), "short.bin", 10)
    transfer.write(b"abc")
    with pytest.raises(ConnectionError, match="before the whole file"):
        transfer.finish()
    assert not (box.folder / "short.bin").exists() and not _left_over(box)


def test_a_save_cut_off_on_its_way_leaves_the_file_as_it_was(box, monkeypatch):
    """The connection ends in the middle: the machine sees the end of the input, as after the last byte."""
    (box.folder / "a.txt").write_bytes(b"old")
    run = box.fs.backend.run_bytes
    monkeypatch.setattr(box.fs.backend, "run_bytes", lambda command, *, data=None, timeout=60.0: run(
        command, data=data and data[:5], timeout=timeout))
    for name, options in (("a.txt", {}), ("a.txt", {"expected": _sum(b"old")}), ("b.txt", {"expected": ABSENT}),
                          ("b.txt", {"mode": "600"})):
        with pytest.raises(ConnectionError, match="before all of"):
            box.fs.write_bytes(f"{box.project.path}/{name}", b"new content", **options)
    assert [(path.name, path.read_bytes()) for path in box.folder.iterdir()] == [("a.txt", b"old")]


def test_a_browser_that_cancels_ends_the_transfer(box):
    """The request breaks off after its first piece."""
    sent: list[dict] = []

    async def run():
        messages = iter([{"type": "http.request", "body": b"x" * 1000, "more_body": True}, {"type": "http.disconnect"}])

        async def receive():
            return next(messages, {"type": "http.disconnect"})

        async def send(message):
            sent.append(message)

        await box.app({
            "type": "http", "method": "POST", "path": "/api/files/upload", "raw_path": b"/api/files/upload",
            "query_string": f"project_id={box.project.id}&path=cut.bin".encode(), "http_version": "1.1", "scheme": "http",
            "headers": [(b"content-length", b"4000")], "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80),
            "root_path": "",
        }, receive, send)

    asyncio.run(run())
    assert sent[0]["status"] == 499
    assert _wait_until(lambda: not _left_over(box)) and not (box.folder / "cut.bin").exists()


def test_a_machine_out_of_reach_is_named(box, monkeypatch):
    if box.method == "ssh":
        box.state.up = False
    else:
        from openprogram.host.backend import wsl
        monkeypatch.setattr(wsl, "distributions", lambda: [])
    answer = _send(box, "a.txt", b"x" * 300_000)
    assert (answer.status_code, answer.json()["code"]) == (502, "MACHINE_UNREACHABLE")
    assert box.client.post("/api/files/upload/check", json={"project_id": box.project.id, "paths": ["a"]}).status_code == 502


def test_a_file_is_replaced_only_while_it_has_the_expected_content(box):
    path, file = f"{box.project.path}/a.txt", box.folder / "a.txt"
    file.write_bytes(b"one\r\n")
    box.fs.write_bytes(path, b"two\n", expected=_sum(b"one\r\n"))
    assert file.read_bytes() == b"two\n"
    with pytest.raises(ChangedThere):
        box.fs.write_bytes(path, b"three", expected=_sum(b"one\r\n"))
    for name in ("a.txt", "none.txt"):
        with pytest.raises(ChangedThere):
            box.fs.write_bytes(f"{box.project.path}/{name}", b"three", expected="absent" if name == "a.txt" else _sum(b""))
    with pytest.raises(ChangedThere):
        box.fs.delete(path, expected=_sum(b"one"))
    assert file.read_bytes() == b"two\n"
    box.fs.write_bytes(f"{box.project.path}/new/b.txt", b"b", expected="absent")
    assert (box.folder / "new" / "b.txt").read_bytes() == b"b"
    box.fs.delete(path, expected=_sum(b"two\n"))
    assert sorted(entry.name for entry in box.folder.rglob("*")) == ["b.txt", "new"]


def test_a_machine_without_a_checksum_program_is_compared_here(box, monkeypatch):
    path, file = f"{box.project.path}/a.txt", box.folder / "a.txt"
    file.write_bytes(b"one")
    monkeypatch.setattr(machine_files, "_SUM", "op_sum() { :; }; ")
    with pytest.raises(ChangedThere):
        box.fs.write_bytes(path, b"two", expected=_sum(b"other"))
    box.fs.write_bytes(path, b"two", expected=_sum(b"one"))
    assert file.read_bytes() == b"two"
    with pytest.raises(ChangedThere):
        box.fs.delete(path, expected=_sum(b"one"))
    box.fs.delete(path, expected=_sum(b"two"))
    assert not file.exists()


def test_a_change_between_the_comparison_and_the_save_is_a_conflict(box, monkeypatch):
    """Somebody on the machine saves the file while the editor's save is on its way."""
    there, file = remote.target(box.project.id), box.folder / "a.txt"
    file.write_bytes(b"one\n")
    opened = remote.read_file(there, "a.txt")["revision"]
    write = there.fs.write_bytes

    def late(path, data, *args, **options):
        file.write_bytes(b"theirs\n")
        return write(path, data, *args, **options)

    monkeypatch.setattr(there.fs, "write_bytes", late)
    assert remote.replace(there, "a.txt", "mine\n", opened)["error_code"] == "CONFLICT"
    file.write_bytes(b"one\n")
    assert remote.replace(there, "a.txt", b"mine\n", opened)["status"] == "conflict"
    assert file.read_bytes() == b"theirs\n"
    # The same save sent again, whose first answer was lost, is no conflict.
    for content in (b"theirs\n", "theirs\n"):
        assert remote.replace(there, "a.txt", content, opened)["status"] == "committed"


def test_the_edit_of_the_agent_is_held_to_what_it_read(box, monkeypatch):
    from openprogram.programs.tools.files import _remote
    from openprogram.state.worktree.context import reset_worktree, set_worktree

    file = box.folder / "a.txt"
    file.write_bytes(b"one\n")
    write = box.fs.write_bytes

    def late(path, data, *args, **options):
        file.write_bytes(b"theirs\n")
        return write(path, data, *args, **options)

    token = set_worktree(box.project.path)
    try:
        _remote.read(box.fs, "a.txt", 1, 10)
        monkeypatch.setattr(box.fs, "write_bytes", late)
        assert "changed on its machine" in use_tool(box.fs, "edit", file_path="a.txt", old_string="one", new_string="two")
    finally:
        reset_worktree(token)
    assert file.read_bytes() == b"theirs\n"


def test_several_files_arrive_at_the_same_time(box):
    answers = {}

    def one(name):
        answers[name] = _send(box, f"many/{name}", name.encode() * 50_000).status_code

    threads = [threading.Thread(target=one, args=(f"{number}.txt",)) for number in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(answers.values()) == {200}, json.dumps(answers)
    assert all((box.folder / "many" / name).read_bytes() == name.encode() * 50_000 for name in answers)


def test_a_repository_there_that_git_refuses_is_named_with_the_command(box, monkeypatch):
    import subprocess

    from openprogram.host.machines.git_folders import where_folder_is
    from openprogram.interfaces.server.websocket_actions.turn_files.machine_folder import MachineFolder
    from openprogram.state.worktree import folder_git

    subprocess.run(["git", "-C", str(box.folder), "init", "-q", "-b", "main"], check=True)
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    with where_folder_is("box"):
        status = folder_git.folder_status(box.project.path)
    assert (status["is_repo"], status["code"]) == (True, "dubious_ownership")
    assert status["command"].startswith("git config --global --add safe.directory ")
    reason, said = MachineFolder.on(box.fs, box.project.path).problem()
    assert reason == "git_refused" and "dubious ownership" in said


def test_what_was_attached_by_its_place_here_is_read_here(box, tmp_path, monkeypatch):
    """A folder of this computer, and a file too large to be copied, in a conversation that works on the machine."""
    from openprogram.host import machines
    from openprogram.interfaces.server.websocket_actions.chat import attachments as chat
    from openprogram.programs.tools.files import _remote, glob, grep, list as listing, read, write
    from openprogram.runtime.conversation.session_settings import workdir
    from openprogram.state.messages.attachment_markers import format_marker
    from openprogram.state.store.session.session_store import SessionStore

    if box.method == "wsl":
        pytest.skip("a distribution reaches this computer's drives itself")
    store = SessionStore(tmp_path / "state" / "projects")
    monkeypatch.setattr("openprogram.state.store.session.session_store.shared._default_store", store, raising=False)
    store.create_session("s", "main", title="t")
    monkeypatch.setattr(machines, "resolve_for_session", lambda _session: box.machine())
    monkeypatch.setattr(workdir, "remote_project_folder", lambda _session: box.project.path)
    monkeypatch.setattr("openprogram.runtime.execution.run_control.get_current_session_id", lambda: "s")
    monkeypatch.setattr(_remote, "remote_target", lambda: box.fs)
    monkeypatch.setattr(chat, "MAX_ATTACH_BYTES", 100)
    folder, large, beside = tmp_path / "my notes", tmp_path / "large.txt", tmp_path / "private.txt"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "a.txt").write_text("needle here\n", encoding="utf-8")
    large.write_text("needle\n" * 50, encoding="utf-8")
    beside.write_text("needle\n", encoding="utf-8")

    def tool(which, **arguments) -> str:
        return "".join(part.text for part in asyncio.run(which.execute("c", arguments, None, None)).content)

    try:
        # Elsewhere the stand-in for the machine has this computer's files under the same names.
        apart = os.name == "nt"
        if apart:
            assert "needle" not in read.execute(str(large)), "nothing is read here that was not attached"
        text = " ".join(format_marker(path.name, path, 1) for path in (folder, large))
        assert chat.files_of_this_computer("s", text) == text
        assert "sub/" in tool(listing.list_dir, path=str(folder))
        assert "a.txt" in tool(glob.glob_tool, pattern="**/*.txt", path=str(folder))
        assert "needle here" in tool(grep.grep, pattern="needle", path=str(folder), output_mode="content")
        assert "needle here" in read.execute(str(folder / "sub" / "a.txt"))
        assert "needle" in read.execute(str(large))
        if apart:
            assert "needle" not in read.execute(str(beside))
            assert "needle" not in read.execute(str(folder / ".." / "private.txt"))
        assert write.execute(f"{box.project.path}/copied.txt", source_path=str(folder / "sub" / "a.txt")).startswith("Wrote")
        assert (box.folder / "copied.txt").read_text(encoding="utf-8") == "needle here\n"
    finally:
        store.close()
