"""What a turn changed in a project on a WSL distribution or SSH host: its undo, its Review, its worktrees
and its pull requests. The files, Git and ``gh`` are the machine's (``machine_stand_in``)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import openprogram.state.store as state_store
from openprogram.host.machines import status
from openprogram.host.machines.remote import RemoteFS
from openprogram.programs.tools.files import _remote
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind, rewind_to
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot.checkpoint.helpers import capture_prompt_checkpoint
from openprogram.state.worktree import folder_git, pull_requests
from openprogram.state.worktree.context import reset_worktree, set_worktree
from tests.component.host.machine_stand_in import KINDS, set_up, shell_folder

pytestmark = pytest.mark.skipif(shell_folder() is None, reason="needs a POSIX shell")


@pytest.fixture(params=KINDS)
def box(request, tmp_path, monkeypatch):
    status.forget()
    value = set_up(request.param, tmp_path, monkeypatch)
    value.sessions = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.state.store.session.session_store.shared._default_store", value.sessions, raising=False)
    monkeypatch.setattr(folder_git, "_gh_on_machines", {})
    monkeypatch.setattr(pull_requests, "_repositories", {})
    value.fs = RemoteFS(value.machine())
    token = set_worktree(value.project.path)
    try:
        yield value
    finally:
        reset_worktree(token)
        value.sessions.close()
        status.forget()


def _message(store, msg_id, role, pred, **values):
    store.append_message("s", {"id": msg_id, "role": role, "content": msg_id, "predecessor": pred, **values},
                         advance_head=False)


def _turn(store, act):
    """One prompt whose reply ``r1`` runs ``act`` through the real tools."""
    store.create_session("s", "main", title="t")
    _message(store, "ROOT", "user", None, display="root")
    _message(store, "u1", "user", "ROOT", caller="ROOT")
    capture_prompt_checkpoint(store, "s", "u1", "r1")
    shim = state_store._store.set(SimpleNamespace(session_id="s", store=store))
    turn = state_store._current_turn_id.set("r1")
    try:
        act()
    finally:
        state_store._current_turn_id.reset(turn)
        state_store._store.reset(shim)
    _message(store, "r1", "assistant", "u1")
    store.set_head("s", "r1")


def _texts(folder: Path) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*")
            if path.is_file() and ".git" not in path.parts}


def _edit(box):
    fs, root = box.fs, box.project.path
    for name in ("a.py", "gone.sh"):
        _remote.read(fs, name, 1, 100)
    assert _remote.edit(fs, "a.py", "one", "two", False).startswith("Edited box:")
    assert _remote.write(fs, "new/b.txt", "new\n").startswith("Wrote")
    assert _remote.apply_patch(fs, [("delete", f"{root}/gone.sh", [])]).startswith("Deleted")


BEFORE = {"a.py": b"one\r\n", "gone.sh": b"#!/bin/sh\n"}


def _fill(box):
    for name, content in BEFORE.items():
        (box.folder / name).write_bytes(content)
    (box.folder / "gone.sh").chmod(0o755)


def test_a_rewind_puts_the_files_of_a_turn_back_on_the_machine(box):
    _fill(box)
    _turn(box.sessions, lambda: _edit(box))
    assert _texts(box.folder) == {"a.py": b"two\r\n", "new/b.txt": b"new\n"}
    plan = plan_rewind("s", "u1")
    assert plan["status"] == "ready", plan
    result = rewind_to("s", "u1", idempotency_key=plan["idempotency_key"], expected_plan_hash=plan["plan_hash"])
    assert result["status"] == "committed", result
    assert _texts(box.folder) == BEFORE
    assert box.fs.mode(f"{box.project.path}/gone.sh") == "755"


def test_undo_and_redo_leave_a_file_changed_since(box):
    from openprogram.state.store.snapshot.checkpoint import CheckpointStore
    _fill(box)
    _turn(box.sessions, lambda: _edit(box))
    journal = CheckpointStore(box.sessions._session_dir("s"))
    assert journal.plan_history_operation("r1", "revert")["status"] == "ready"
    (box.folder / "a.py").write_bytes(b"mine\n")
    plan = journal.plan_history_operation("r1", "revert")
    assert plan["status"] == "blocked" and plan["conflicts"] == [f"machine://box{box.project.path}/a.py"]
    box.state.up = box.method == "wsl"
    if not box.state.up:
        # A machine that does not answer proves nothing about its files.
        assert journal.plan_history_operation("r1", "revert")["status"] != "ready"


def test_a_file_keeps_its_mode_and_a_link_to_it(box):
    script = f"{box.project.path}/run.sh"
    box.fs.write_bytes(script, b"one\n", "755")
    box.fs.write_bytes(script, b"two\n")
    assert box.fs.read_bytes(script) == b"two\n"
    if os.name != "nt":  # Git Bash derives a file's mode from its content.
        assert box.fs.mode(script) == "755"
    code, _out, _err = box.fs.shell(f"cd '{box.project.path}' && ln -s run.sh link.sh && [ -L link.sh ]")
    if code == 0:
        box.fs.write_bytes(f"{box.project.path}/link.sh", b"three\n")
        assert box.fs.shell(f"[ -L '{box.project.path}/link.sh' ]")[0] == 0
        assert box.fs.read_bytes(script) == b"three\n"
    assert not [path for path in box.folder.iterdir() if "openprogram-tmp" in path.name]


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), "-c", "user.name=T", "-c", "user.email=t@example.com",
                           "-c", "core.autocrlf=false", *args], check=True, capture_output=True, text=True).stdout


def _repository(box):
    _git(box.folder, "init", "-q", "-b", "main")
    for name, value in (("core.autocrlf", "false"), ("user.name", "T"), ("user.email", "t@example.com")):
        _git(box.folder, "config", name, value)
    (box.folder / "pkg").mkdir()
    (box.folder / "pkg" / "a b.txt").write_bytes(b"one\ntwo\nthree\n")
    (box.folder / "gone.txt").write_bytes(b"x\n")
    _git(box.folder, "add", ".")
    _git(box.folder, "commit", "-q", "-m", "init")


class _Ws:
    def __init__(self):
        self.frames = []

    async def send_text(self, text):
        self.frames.append(json.loads(text))


def _ask(handler, **cmd) -> dict:
    ws = _Ws()
    asyncio.run(handler(ws, {"request_id": "r", **cmd}))
    return ws.frames[-1]["data"]


def test_review_lists_shows_reverts_and_stages_changes_there(box, monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions import turn_files as actions
    monkeypatch.setattr(server, "_is_run_active", lambda session_id: False)
    _repository(box)
    box.sessions.create_session("s", "main")
    (box.folder / "pkg" / "a b.txt").write_bytes("one\nzwei 二\nthree\n".encode())
    (box.folder / "gone.txt").unlink()
    (box.folder / "new 文.txt").write_bytes(b"1\n2\n")
    (box.folder / "big.bin").write_bytes(b"\0" * 10)

    asked = {"session_id": "s", "scope": "unstaged"}
    scope = _ask(actions.handle_review_scope, **asked)
    assert scope["status"] == "ready", scope
    rows = {row["rel"]: row for row in scope["files"]}
    assert {rel: (row["op"], row["added"], row["removed"]) for rel, row in rows.items() if rel != "big.bin"} == {
        "pkg/a b.txt": ("modify", 1, 1), "gone.txt": ("delete", 0, 1), "new 文.txt": ("add", 2, 0)}
    assert rows["big.bin"]["binary"] and scope["staging"] is True
    path = rows["pkg/a b.txt"]["path"]
    assert path == f"{box.project.path}/pkg/a b.txt"

    diff = _ask(actions.handle_review_file_diff, **asked, path=path, snapshot_id=scope["snapshot_id"])
    assert "-two\n+zwei 二\n" in diff["diff"]
    # The same place on this computer is not looked at.
    assert "-two" not in str(_ask(actions.handle_review_file_diff, **asked, path="/etc/passwd", snapshot_id=scope["snapshot_id"]))

    staged = _ask(actions.handle_review_stage, **asked, path=path, snapshot_id=scope["snapshot_id"], hunk={
        "old_start": 1, "new_start": 1, "lines": [" one", "-two", "+zwei 二", " three"]})
    assert staged["status"] == "ready", staged
    assert _git(box.folder, "diff", "--cached", "--name-only", "-z") == "pkg/a b.txt\0"
    index = _ask(actions.handle_review_scope, session_id="s", scope="staged")
    assert [row["rel"] for row in index["files"]] == ["pkg/a b.txt"]
    back = _ask(actions.handle_review_stage, session_id="s", scope="staged", path=path, snapshot_id=index["snapshot_id"])
    assert back["status"] == "ready" and not _git(box.folder, "diff", "--cached", "--name-only")

    scope = _ask(actions.handle_review_scope, **asked)
    done = _ask(actions.handle_review_revert_hunk, **asked, path=path, snapshot_id=scope["snapshot_id"], hunk={
        "old_lines": ["one", "two", "three"], "new_lines": ["one", "zwei 二", "three"], "new_start": 1})
    assert done["status"] == "ready", done
    assert (box.folder / "pkg" / "a b.txt").read_bytes() == b"one\ntwo\nthree\n"
    # The Undo of the notice: the scope has changed since, the file has not.
    undone = _ask(actions.handle_review_revert_hunk, **asked, path=path, snapshot_id=scope["snapshot_id"],
                  hunk=done["undo"], undo=True)
    assert undone["status"] == "ready", undone
    assert (box.folder / "pkg" / "a b.txt").read_text(encoding="utf-8") == "one\nzwei 二\nthree\n"
    again = _ask(actions.handle_review_revert_hunk, **asked, path=path, snapshot_id=scope["snapshot_id"],
                 hunk=done["undo"], undo=True)
    assert again["status"] == "conflict"


def test_review_of_a_turn_names_files_as_the_project_does(box):
    from openprogram.interfaces.server.websocket_actions import turn_files as actions
    _fill(box)
    _turn(box.sessions, lambda: _edit(box))
    scope = _ask(actions.handle_review_scope, session_id="s", scope="turn", assistant_msg_id="r1")
    assert {row["rel"]: row["op"] for row in scope["files"]} == {"a.py": "modify", "gone.sh": "delete", "new/b.txt": "add"}


def test_review_says_why_there_is_nothing_to_list(box):
    from openprogram.interfaces.server.websocket_actions.turn_files import _workspace_scope
    assert _workspace_scope("s")["reason"] == "no_repository"
    box.folder.rename(box.home / "moved")
    assert _workspace_scope("s")["reason"] == "no_folder"
    if box.method == "ssh":
        box.state.up = False
        scope = _workspace_scope("s")
        assert scope["reason"] == "unreachable" and "Connection refused" in scope["error"]


def test_a_worktree_is_made_beside_the_repository_there(box):
    from openprogram.interfaces.server.websocket_actions import folder_git as actions
    _repository(box)
    place = {"path": f"{box.project.path}/pkg", "machine_id": "box"}
    made = _ask(actions.handle_git_create_worktree, **place, branch="feature/x")
    assert made["ok"], made

    folder = f"{box.project.path}-worktrees/feature-x"
    assert made["worktree"]["path"] == f"{folder}/pkg" and made["worktree"]["is_worktree"]
    assert (box.home / "my app-worktrees" / "feature-x" / "pkg" / "a b.txt").exists()
    full = _ask(actions.handle_git_folder_status, **place, include_branches=True)["status"]
    assert [(row["branch"], row["folder"], row["is_current"]) for row in full["worktrees"]] == [
        ("main", f"{box.project.path}/pkg", True), ("feature/x", f"{folder}/pkg", False)]
    again = _ask(actions.handle_git_create_worktree, **place, branch="feature/x")
    assert not again["ok"] and "already checked out" in again["error"]


#: Answers the calls below as ``gh`` does and notes each: arguments and standard input.
GH = '''import json, sys
args, text = sys.argv[1:], "" if sys.stdin.isatty() else sys.stdin.read()
with open(__file__ + ".log", "a", encoding="utf-8") as log:
    log.write(json.dumps([args, text]) + "\\n")
if args[:2] == ["repo", "view"]:
    print(json.dumps({"url": "https://github.com/me/app"}))
elif args[:2] == ["pr", "view"]:
    sys.exit("no pull requests found for branch")
elif args[:2] == ["pr", "create"]:
    print("https://github.com/me/app/pull/7")
else:
    sys.exit(f"unexpected {args}")
'''


def test_a_pull_request_is_opened_by_the_gh_there(box, monkeypatch):
    from openprogram.interfaces.server.websocket_actions import folder_git as actions, pull_requests as pulls
    # This computer's own ``gh`` is not the machine's.
    monkeypatch.setenv("PATH", os.pathsep.join(
        folder for folder in os.environ["PATH"].split(os.pathsep)
        if not any(Path(folder, name).exists() for name in ("gh", "gh.exe"))))
    _repository(box)
    place = {"path": box.project.path, "machine_id": "box"}
    missing = _ask(actions.handle_git_folder_pull_request, **place, branch="main")
    if missing["problem"]["code"] != "gh_missing":
        pytest.skip("this computer's shell finds a gh of its own")

    origin = box.home / "origin.git"
    _git(box.home, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(box.folder, "remote", "add", "origin", "../origin.git")
    _git(box.folder, "push", "-q", "-u", "origin", "main")
    _git(box.folder, "switch", "-q", "-c", "feature")
    (box.folder / "gone.txt").write_bytes(b"y\n")
    _git(box.folder, "commit", "-q", "-am", "Change it")
    (box.folder / ".github").mkdir()
    (box.folder / ".github" / "pull_request_template.md").write_bytes("## 说明\n".encode())
    program = box.home / ".local" / "bin" / "gh"
    program.parent.mkdir(parents=True)
    script = box.home / "gh.py"
    script.write_text(GH, encoding="utf-8")
    program.write_bytes(f"#!/bin/sh\nexec '{Path(sys.executable).as_posix()}' '{script.as_posix()}' \"$@\"\n".encode())
    program.chmod(0o755)

    draft = _ask(pulls.handle_git_pull_request_prepare, action="git_pull_request_prepare", **place)["draft"]
    assert (draft["branch"], draft["base"], draft["title"], draft["body"], draft["commits"]) == (
        "feature", "main", "Change it", "## 说明", 1)
    body = "Line \"one\"\n$HOME 二\n"
    done = _ask(actions.handle_git_create_pr, action="git_create_pr", **place, title="It's changed", body=body, base="main")
    assert done["ok"] and done["url"] == "https://github.com/me/app/pull/7", done
    calls = [json.loads(line) for line in (box.home / "gh.py.log").read_text(encoding="utf-8").splitlines()]
    args, text = calls[-1]
    assert args[args.index("--title") + 1] == "It's changed" and text == body
    assert _git(origin, "rev-parse", "feature") == _git(box.folder, "rev-parse", "HEAD")
