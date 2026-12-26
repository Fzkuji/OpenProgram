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
from openprogram.host import file_changes
from openprogram.host._platform import changes
from openprogram.host.machines import status
from openprogram.host.machines.remote import RemoteFS
from openprogram.interfaces.server.websocket_actions.files import mutations, query, shared
from openprogram.programs.tools.files import _remote
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind, rewind_to
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot.checkpoint.helpers import capture_prompt_checkpoint
from openprogram.state.worktree import folder_git, pull_requests
from openprogram.state.worktree.context import reset_worktree, set_worktree
from tests.component.host.machine_stand_in import KINDS, set_up, shell_folder, use_tool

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
    assert use_tool(fs, "edit", file_path="a.py", old_string="one", new_string="two").startswith("Edited box:")
    assert use_tool(fs, "write", file_path="new/b.txt", content="new\n").startswith("Wrote")
    assert use_tool(fs, "apply_patch", f"*** Delete File: {root}/gone.sh").startswith("Deleted box:")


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


def test_a_program_edited_and_then_deleted_comes_back_as_a_program(box):
    _fill(box)

    def act():
        _remote.read(box.fs, "gone.sh", 1, 100)
        edited = use_tool(box.fs, "edit", file_path="gone.sh", old_string="sh", new_string="bash")
        assert edited.startswith("Edited box:")
        assert use_tool(box.fs, "apply_patch", f"*** Delete File: {box.project.path}/gone.sh").startswith("Deleted")

    _turn(box.sessions, act)
    plan = plan_rewind("s", "u1")
    rewind_to("s", "u1", idempotency_key=plan["idempotency_key"], expected_plan_hash=plan["plan_hash"])
    assert _texts(box.folder) == BEFORE
    assert box.fs.mode(f"{box.project.path}/gone.sh") == "755"


def test_a_patch_deletes_only_a_file_as_it_was_read(box):
    _fill(box)
    fs, delete = box.fs, f"*** Delete File: {box.project.path}/a.py"
    assert "before changing it" in use_tool(fs, "apply_patch", delete), "never read"
    _remote.read(fs, "a.py", 1, 100)
    (box.folder / "a.py").write_bytes(b"mine\n")
    assert "changed on its machine since it was last read" in use_tool(fs, "apply_patch", delete)
    assert (box.folder / "a.py").read_bytes() == b"mine\n"
    _remote.read(fs, "a.py", 1, 100)
    assert use_tool(fs, "apply_patch", delete).startswith("Deleted") and not (box.folder / "a.py").exists()


def _patch_of_four_files(box) -> str:
    for name in ("a.py", "gone.sh", "last.txt"):
        _remote.read(box.fs, name, 1, 100)
    return use_tool(box.fs, "apply_patch", "*** Delete File: gone.sh", "*** Add File: new.txt", "+new",
                    "*** Update File: a.py", "@@", "-one", "+two", "*** Update File: last.txt", "@@", "-x", "+y")


def test_a_patch_changes_all_of_its_files_there_or_none(box, monkeypatch):
    from openprogram.state.store.snapshot.checkpoint import CheckpointStore
    _fill(box)
    last = box.folder / "last.txt"
    last.write_bytes(b"x\n")
    write = box.fs.write_bytes

    def beside(path, data, **options):
        if path.endswith("a.py"):
            last.write_bytes(b"x\nby the user\n")
        return write(path, data, **options)

    monkeypatch.setattr(box.fs, "write_bytes", beside)
    answers = []
    _turn(box.sessions, lambda: answers.append(_patch_of_four_files(box)))
    assert answers[0].startswith("Error writing box:") and "could not be put back" not in answers[0], answers
    assert _texts(box.folder) == {**BEFORE, "last.txt": b"x\nby the user\n"}
    assert box.fs.mode(f"{box.project.path}/gone.sh") == "755"
    assert CheckpointStore(box.sessions._session_dir("s")).list_file_history("r1") == []


def test_what_a_lost_connection_leaves_changed_can_be_undone(box, monkeypatch):
    from openprogram.state.store.snapshot.checkpoint import CheckpointStore
    _fill(box)
    (box.folder / "last.txt").write_bytes(b"x\n")
    write, lost = box.fs.write_bytes, []

    def dropped(path, data, **options):
        if lost or path.endswith("last.txt"):
            lost.append(path)
            raise ConnectionError("lost")
        return write(path, data, **options)

    monkeypatch.setattr(box.fs, "write_bytes", dropped)
    answers = []
    _turn(box.sessions, lambda: answers.append(_patch_of_four_files(box)))
    assert answers[0].count("could not be put back") == 2, answers
    # What needs no bytes was put back: the new file is gone.
    assert _texts(box.folder) == {"a.py": b"two\r\n", "last.txt": b"x\n"}
    journal = CheckpointStore(box.sessions._session_dir("s"))
    assert journal.apply_history_operation("r1", "revert", idempotency_key="undo")["status"] == "committed"
    assert _texts(box.folder) == {**BEFORE, "last.txt": b"x\n"}
    assert box.fs.mode(f"{box.project.path}/gone.sh") == "755"


def test_the_undo_says_that_code_ran_on_the_machine(box):
    from openprogram.host import machines
    from openprogram.programs.tools.code.execute_code import execute
    from openprogram.state.store.snapshot.checkpoint.prompt_checkpoints import PromptCheckpoints

    def run() -> None:
        environment = machines.bind_turn_environment(box.machine())
        try:
            result = execute("open('made.txt', 'w').close()", cwd=box.project.path, python=Path(sys.executable).as_posix())
        finally:
            machines.reset_turn_environment(environment)
        assert "exit=0" in str(result) and (box.folder / "made.txt").exists(), result

    _turn(box.sessions, run)
    assert PromptCheckpoints(box.sessions._session_dir("s")).shell_gaps(["u1"]) == (["other_machine"], [])


def test_every_machine_that_keeps_its_files_is_named_by_the_undo():
    from openprogram.host.backend import SHELLS, keeps_own_files

    assert {name for name in SHELLS if keeps_own_files(SimpleNamespace(backend_id=name))} == {"ssh", "wsl", "remote_sandbox", "mesh"}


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


def test_a_file_its_owner_may_not_write_is_written_and_stays_so(box):
    path = f"{box.project.path}/vendored.txt"
    box.fs.write_bytes(path, b"one\n", "444")  # an undone deletion
    assert box.fs.read_bytes(path) == b"one\n" and box.fs.shell(f"[ -w '{path}' ]")[0] == 1
    box.fs.write_bytes(path, b"two\n")
    assert box.fs.read_bytes(path) == b"two\n" and box.fs.mode(path) == "444"
    assert not [entry for entry in box.folder.iterdir() if "openprogram-tmp" in entry.name]


def test_what_is_written_on_the_machine_is_told_by_the_keys_its_listings_name(box):
    """Nothing on this computer watches the machine's files."""
    fs, root, project = box.fs, box.project.path, box.project.id

    def shown(path: str) -> str:
        return f"{file_changes.TOPIC}:{query._tree_query(project, path, None, None, None, None)['watch']}"

    top = shown("")
    with changes.listen(file_changes.TOPIC) as listener:
        fs.write_bytes(f"{root}/made/a.txt", b"a")
        made = shown("made")
        assert {top, made} <= listener.wait(0), "the folder made for the file is a new entry"
        file = f"{file_changes.TOPIC}:{mutations._read_file(project, 'made/a.txt')['watch']}"
        fs.write_bytes(f"{root}/made/a.txt", b"b")
        assert listener.wait(0) == {made, file}
        renamed = shared._durable_file_action(
            project, "project_file_rename", None, {"path": "made/a.txt", "new_path": "b.txt"},
            lambda: mutations._rename_entry(project, "made/a.txt", "b.txt"))
        assert renamed["ok"] and {top, made, file} <= listener.wait(0)
        fs.delete(f"{root}/b.txt")
        assert top in listener.wait(0)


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


def test_a_diff_takes_one_connection_and_a_listing_five(box, monkeypatch):
    """On Windows every command to an SSH host sets up a connection of its own."""
    from openprogram.interfaces.server.websocket_actions import turn_files as actions
    _repository(box)
    box.sessions.create_session("s", "main")
    listed = box.folder / "pkg" / "a b.txt"
    listed.write_bytes(b"one\nzwei\nthree\n")
    (box.folder / "new.txt").write_bytes(b"1\n")
    _git(box.folder, "add", "new.txt")
    commands = []
    run = RemoteFS.run
    monkeypatch.setattr(RemoteFS, "run", lambda fs, command, data, timeout: commands.append(command) or run(fs, command, data, timeout))

    def count(handler, **cmd):
        commands.clear()
        return _ask(handler, session_id="s", **cmd), len(commands)

    def diff(scope, listing, row=0):
        return count(actions.handle_review_file_diff, scope=scope, path=listing["files"][row]["path"],
                     snapshot_id=listing["snapshot_id"])

    unstaged, asked = count(actions.handle_review_scope, scope="unstaged")
    assert unstaged["status"] == "ready" and [row["rel"] for row in unstaged["files"]] == ["pkg/a b.txt"]
    assert asked <= 5, commands
    staged, asked = count(actions.handle_review_scope, scope="staged")
    assert [row["rel"] for row in staged["files"]] == ["new.txt"] and asked <= 5
    shown, asked = diff("unstaged", unstaged)
    assert "-two\n+zwei\n" in shown["diff"] and asked == 1
    shown, asked = diff("staged", staged)
    assert "+1\n" in shown["diff"] and asked == 1
    # A change to another file leaves this diff as it is; one to this file asks for a new listing.
    (box.folder / "gone.txt").write_bytes(b"y\n")
    assert "+zwei" in diff("unstaged", unstaged)[0]["diff"]
    listed.write_bytes(b"one\ndrei\nthree\n")
    assert diff("unstaged", unstaged)[0]["error_code"] == "STALE_SNAPSHOT"
    # The staged side is the index against the commit.
    assert "+1\n" in diff("staged", staged)[0]["diff"]
    (box.folder / "new.txt").write_bytes(b"2\n")
    _git(box.folder, "add", "new.txt")
    assert diff("staged", staged)[0]["error_code"] == "STALE_SNAPSHOT"
    staged = _ask(actions.handle_review_scope, session_id="s", scope="staged")
    _git(box.folder, "commit", "-q", "-m", "more")
    assert diff("staged", staged)[0]["error_code"] == "STALE_SNAPSHOT"
    # A listing of this conversation is no other one's.
    fresh = _ask(actions.handle_review_scope, session_id="s", scope="unstaged")
    other = _ask(actions.handle_review_file_diff, session_id="t", scope="unstaged", path=fresh["files"][0]["path"],
                 snapshot_id=fresh["snapshot_id"])
    assert other["error_code"] == "STALE_SNAPSHOT" and not other["diff"]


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
