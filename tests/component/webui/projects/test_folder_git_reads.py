"""What a folder's Git status costs, and that it never answers with an older state."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

from openprogram.host._platform import process_launcher
from openprogram.interfaces.server.websocket_actions import folder_git as actions
from openprogram.interfaces.server.websocket_actions import git_reads
from openprogram.interfaces.server.websocket_actions import worktree as worktree_actions
from openprogram.state.worktree import folder_git


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "remote", "add", "origin", "https://example.test/o/r.git")
    (root / "a.txt").write_text("one\n")
    (root / "pkg" / "b.txt").write_text("one\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    _git(root, "branch", "other")
    return root


@pytest.fixture()
def commands(monkeypatch) -> list[list[str]]:
    """Every process the module starts: git's own arguments, or the program and its."""
    seen: list[list[str]] = []
    real = folder_git.run_with_deadline

    def run(argv, **kwargs):
        git = Path(argv[0]).name.startswith("git")
        seen.append([a for a in argv[argv.index("-C") + 2:] if not a.startswith("--literal")] if git else list(argv))
        return real(argv, **kwargs)

    monkeypatch.setattr(folder_git, "run_with_deadline", run)
    return seen


class _WS:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))


def _status_of(ws: _WS) -> dict:
    return ws.frames[-1]["data"]["status"]


# --- which commands run --------------------------------------------------------


def test_the_pill_s_status_runs_three_local_commands(repo: Path, commands) -> None:
    (repo / "a.txt").write_text("two\n")
    (repo / "new.txt").write_text("x\ny\n")
    ws = _WS()
    asyncio.run(actions.handle_git_folder_status(ws, {"path": str(repo)}))
    status = _status_of(ws)
    assert [c[0] for c in commands] == ["rev-parse", "status", "diff"]
    assert commands[-1][-1] == "a.txt", "only the file that changed is compared again"
    assert (status["branch"], status["repo_name"], status["is_worktree"]) == ("main", "proj", False)
    assert status["changes"] == {
        "files": 2, "untracked": 1, "conflicts": 0, "insertions": 3, "deletions": 1, "outside": 0,
    }
    # What only the menu shows is left out, so a page never takes it for "none".
    assert not {"worktrees", "default_branch", "has_remote", "gh_available", "branches", "pr"} & status.keys()


def test_a_clean_folder_needs_no_diff(repo: Path, commands) -> None:
    folder_git.folder_status(str(repo), summary=True)
    assert [c[0] for c in commands] == ["rev-parse", "status"]


def test_the_menu_s_status_does_not_ask_github(repo: Path, commands) -> None:
    ws = _WS()
    asyncio.run(actions.handle_git_folder_status(ws, {"path": str(repo), "include_branches": True}))
    status = _status_of(ws)
    assert sorted(status["branches"]) == ["main", "other"]
    assert (status["has_remote"], status["default_branch"]) == (True, "main")
    assert not [c for c in commands if "pr" in c]


def test_the_pull_request_is_a_request_of_its_own(repo: Path, monkeypatch) -> None:
    asked = []
    # The repair lookup parses the URL when another test has opened the forge store.
    url = "https://example.test/o/r/pull/7"
    monkeypatch.setattr(folder_git, "_open_pr", lambda root, branch: asked.append(branch) or {"number": 7, "url": url})
    ws = _WS()
    request = {"action": "git_folder_pull_request", "request_id": "r1", "path": str(repo), "asked": True}
    asyncio.run(actions.handle_git_folder_pull_request(ws, {**request, "branch": "other"}))
    assert ws.frames[-1] == {"type": "git_folder_pull_request", "data": {
        "request_id": "r1", "action": "git_folder_pull_request", "path": str(repo), "branch": "other",
        "pr": {"number": 7, "url": url},
    }}
    # gh would read these as an option, and as a pull request of another
    # repository the owner can see or another number of this one.
    for name in ("--web", "https://github.com/else/private/pull/3", "3", "#3"):
        asyncio.run(actions.handle_git_folder_pull_request(ws, {**request, "branch": name}))
        assert ws.frames[-1]["data"]["pr"] is None
    assert asked == ["other"]


def test_names_with_pathspec_characters_and_very_many_names_are_counted(repo: Path, monkeypatch, commands) -> None:
    pattern = "[a-c].txt" if os.name == "nt" else "*"  # Windows allows no asterisk in a name.
    for name in (pattern, "b[1].txt"):
        (repo / "pkg" / name).write_text("one\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "names")
    for name in (pattern, "b[1].txt", "b.txt"):
        (repo / "pkg" / name).write_text("one\ntwo\n")
    (repo / "a.txt").write_text("one\ntwo\n")

    def changes(folder: Path) -> tuple[int, int]:
        found = folder_git.folder_status(str(folder), summary=True)["changes"]
        return found["insertions"], found["outside"]

    assert changes(repo / "pkg") == (3, 1)
    monkeypatch.setattr(folder_git, "_MAX_DIFF_NAMES", 1)
    assert changes(repo / "pkg") == (3, 1)
    assert commands[-1][-1] == "pkg/"
    assert changes(repo) == (4, 0)


@pytest.mark.skipif(sys.platform != "darwin", reason="Python forks only on macOS here")
def test_a_status_does_not_fork_the_worker(repo: Path, monkeypatch) -> None:
    def fork(*_args):
        raise AssertionError("the Worker was forked to start git")

    monkeypatch.setattr(process_launcher, "_fork_exec", fork)
    assert folder_git.folder_status(str(repo), include_branches=True)["branches"]


@pytest.mark.parametrize("command", ["rev-parse", "status", "diff"])
def test_a_read_git_did_not_finish_says_nothing_about_the_folder(repo: Path, monkeypatch, command: str) -> None:
    (repo / "a.txt").write_text("two\n")
    real = folder_git.run_with_deadline

    def run(argv, **kwargs):
        if command in argv:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return real(argv, **kwargs)

    monkeypatch.setattr(folder_git, "run_with_deadline", run)
    status = folder_git.folder_status(str(repo), summary=True)
    assert status == {"path": str(repo), "is_repo": True, "error": "git did not answer in time"}
    if command == "rev-parse":
        assert folder_git.checkout_root(str(repo)) is None
        with pytest.raises(folder_git.FolderGitError, match="did not answer"):
            folder_git.create_worktree(str(repo), "feature")


# --- who shares a read ---------------------------------------------------------


def _blocked_status(monkeypatch):
    """``folder_status`` that reads, then holds its answer until told."""
    real, reads = folder_git.folder_status, []
    looked, answer = threading.Event(), threading.Event()

    def status(*args, **kwargs):
        reads.append(kwargs)
        found = real(*args, **kwargs)
        if len(reads) == 1:
            looked.set()
            assert answer.wait(20)
        return found

    monkeypatch.setattr(folder_git, "folder_status", status)
    return reads, looked, answer


async def _until(event: threading.Event) -> None:
    for _ in range(2000):
        if event.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


def test_requests_that_arrive_together_share_one_read(repo: Path, monkeypatch) -> None:
    reads, _looked, answer = _blocked_status(monkeypatch)
    answer.set()

    async def exercise():
        sockets = [_WS() for _ in range(6)]
        await asyncio.gather(*(actions.handle_git_folder_status(ws, {"path": str(repo)}) for ws in sockets))
        return [_status_of(ws)["branch"] for ws in sockets]

    assert asyncio.run(exercise()) == ["main"] * 6
    assert len(reads) == 1


def test_a_request_after_a_switch_does_not_get_the_read_that_ran_before_it(repo: Path, monkeypatch) -> None:
    reads, looked, answer = _blocked_status(monkeypatch)
    command = {"path": str(repo)}

    async def exercise():
        before, after = _WS(), [_WS() for _ in range(3)]
        first = asyncio.create_task(actions.handle_git_folder_status(before, command))
        await _until(looked)
        # The first read has seen "main" and still runs while the owner acts.
        _git(repo, "switch", "-q", "other")
        (repo / "a.txt").write_text("changed\n")
        later = [asyncio.create_task(actions.handle_git_folder_status(ws, command)) for ws in after]
        await asyncio.sleep(0.05)
        answer.set()
        await asyncio.gather(first, *later)
        return [(_status_of(ws)["branch"], _status_of(ws)["changes"]["files"]) for ws in (before, *after)]

    assert asyncio.run(exercise()) == [("main", 0), *[("other", 1)] * 3]
    assert len(reads) == 2, "all who asked during the first read share the next one"


def test_a_lost_connection_leaves_the_others_their_answer(repo: Path, monkeypatch) -> None:
    _reads, looked, answer = _blocked_status(monkeypatch)

    async def exercise():
        gone, stays = _WS(), _WS()
        tasks = [asyncio.create_task(actions.handle_git_folder_status(ws, {"path": str(repo)})) for ws in (gone, stays)]
        await _until(looked)
        tasks[0].cancel()
        answer.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        return gone.frames, _status_of(stays)["branch"]

    assert asyncio.run(exercise()) == ([], "main")
    assert not git_reads._gathering and not git_reads._newest


def test_one_connection_s_requests_share_reads_too(repo: Path, monkeypatch) -> None:
    from starlette.websockets import WebSocketDisconnect

    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.server_runtime import websocket_dispatch
    from openprogram.runtime.permissions.authority import owner_authority

    monkeypatch.setattr(server, "_ws_connections", [])
    monkeypatch.setattr(server, "_discover_functions", lambda: [])
    monkeypatch.setattr(server, "_get_provider_info", lambda: {})
    reads, looked, answer = _blocked_status(monkeypatch)
    ids = [str(uuid.uuid4()) for _ in range(5)]

    class Socket(_WS):
        scope = {"state": {"authority": owner_authority("owner/install/0123456789abcdef")}}
        waiting = [json.dumps({"action": "git_folder_status", "request_id": i, "path": str(repo)}) for i in ids]

        async def accept(self):
            pass

        def replies(self) -> list[str]:
            return [f["data"]["request_id"] for f in self.frames if f["type"] == "git_folder_status"]

        async def receive_text(self):
            if len(self.waiting) == 4:
                await _until(looked)
            if self.waiting:
                return self.waiting.pop(0)
            await asyncio.sleep(0.1)  # the four are authorized and wait for the next read
            answer.set()
            for _ in range(1000):
                if len(self.replies()) == 5:
                    break
                await asyncio.sleep(0.01)
            raise WebSocketDisconnect(1000)

    async def exercise():
        ws = Socket()
        await asyncio.wait_for(websocket_dispatch._websocket_handler(ws), 30)
        return ws.replies()

    assert sorted(asyncio.run(exercise())) == sorted(ids)
    assert len(reads) == 2, "one that ran, and one for the four behind it"


# --- whose threads wait --------------------------------------------------------


@pytest.mark.parametrize("handler, module, name, command", [
    (actions.handle_git_folder_status, folder_git, "folder_status", {"path": "/p"}),
    (actions.handle_git_folder_pull_request, folder_git, "open_pull_request",
     {"path": "/p", "branch": "b", "asked": True}),
    (actions.handle_git_create_pr, folder_git, "create_pull_request", {"path": "/p"}),
    (worktree_actions.handle_session_worktrees, worktree_actions, "session_worktrees_payload", {"session_id": "s"}),
])
def test_waiting_for_git_takes_no_thread_of_the_default_pool(monkeypatch, handler, module, name, command) -> None:
    from concurrent.futures import ThreadPoolExecutor

    release, started = threading.Event(), threading.Event()

    def slow(*_args, **_kwargs):
        started.set()
        assert release.wait(20)
        return {}

    monkeypatch.setattr(module, name, slow)

    async def exercise():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        ws = _WS()
        waiting = asyncio.create_task(handler(ws, command))
        await _until(started)
        try:
            # What every other request needs: the authorization of its frame.
            return await asyncio.wait_for(asyncio.to_thread(lambda: "other request"), 5)
        finally:
            release.set()
            await waiting

    assert asyncio.run(exercise()) == "other request"


def test_a_switch_does_not_wait_for_the_folder_s_reads(repo: Path, monkeypatch) -> None:
    release = threading.Event()
    running = [threading.Event(), threading.Event()]
    real = folder_git.folder_status

    def status(path, **kwargs):
        if kwargs.get("summary") is not None:  # a request's own read, not the switch's reply
            running[bool(kwargs["include_branches"])].set()
            assert release.wait(20)
        return real(path, **kwargs)

    monkeypatch.setattr(folder_git, "folder_status", status)

    async def exercise():
        path = {"path": str(repo)}
        reads = [asyncio.create_task(actions.handle_git_folder_status(_WS(), {**path, "include_branches": full}))
                 for full in (False, True)]
        for event in running:
            await _until(event)
        ws = _WS()
        try:
            await asyncio.wait_for(actions.handle_git_switch_branch(ws, {**path, "branch": "other"}), 15)
        finally:
            release.set()
            await asyncio.gather(*reads)
        return _status_of(ws)["branch"]

    assert asyncio.run(exercise()) == "other"


# --- a conversation's worktrees ------------------------------------------------


def test_a_worktree_s_summary_reads_in_one_command_until_it_has_a_commit(repo: Path, monkeypatch) -> None:
    from openprogram.state.worktree import manager
    from openprogram.state.worktree.types import Worktree, WorktreeStatus

    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "a.txt").write_text("two\n")
    (repo / "pkg" / "b.txt").rename(repo / "pkg" / "moved.txt")
    _git(repo, "add", "-A")
    (repo / "new file é.txt").write_text("x\n")
    seen = []
    real = manager._run_git
    monkeypatch.setattr(manager, "_run_git", lambda *args, cwd: seen.append(args) or real(*args, cwd=cwd))
    row = Worktree(id="w", source_repo=str(repo), worktree_path=str(repo), branch_name="main",
                   base_ref="main", base_sha=base, status=WorktreeStatus.ACTIVE)
    summary = manager.WorktreeManager().summarize(row)
    assert summary["dirty"] is True and summary["commits"] == 0 and summary["exists"] is True
    assert summary["files"] == ["a.txt", "new file é.txt", "pkg/moved.txt"]
    assert len(seen) == 1
    _git(repo, "commit", "-qm", "work")
    summary = manager.WorktreeManager().summarize(row)
    assert summary["commits"] == 1 and summary["files"] == ["a.txt", "new file é.txt", "pkg/moved.txt"]
    assert len(seen) == 4
    assert all("--no-optional-locks" in args for args in seen if "rev-list" not in args)


def test_a_worktree_whose_status_timed_out_is_not_taken_for_an_unchanged_one(repo: Path, monkeypatch) -> None:
    from openprogram.state.worktree import manager
    from openprogram.state.worktree.types import Worktree, WorktreeStatus

    (repo / "new.txt").write_text("x\n")
    real = manager.run_with_deadline

    def run(argv, **kwargs):
        if "status" in argv:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return real(argv, **kwargs)

    monkeypatch.setattr(manager, "run_with_deadline", run)
    row = Worktree(id="w", source_repo=str(repo), worktree_path=str(repo), branch_name="main", base_ref="main",
                   base_sha=_git(repo, "rev-parse", "HEAD").strip(), status=WorktreeStatus.ACTIVE, ephemeral=True)
    monkeypatch.setattr(manager, "load_worktree", lambda _id: row)
    discarded = []
    monkeypatch.setattr(manager.WorktreeManager, "discard_worktree", lambda *a, **k: discarded.append(a))
    assert manager.WorktreeManager().discard_if_unchanged("w") is None
    assert not discarded


# --- gh and macOS' keychain ----------------------------------------------------


@pytest.mark.parametrize("hosts, env, asks", [
    (None, {}, True),
    ("github.com:\n    users:\n        me:\n    user: me\n", {}, True),
    ("github.com:\n    users:\n        me:\n            oauth_token: x\n    oauth_token: x\n    user: me\n", {}, False),
    ("github.com:\n    oauth_token: x\nghe.test:\n    user: me\n", {}, True),
    ("github.com:\n    user: me\n", {"GH_TOKEN": "x"}, False),
    (": not: yaml [", {}, True),
])
def test_an_opened_menu_starts_no_gh_that_would_read_the_keychain(tmp_path, monkeypatch, hosts, env, asks) -> None:
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if hosts is not None:
        (tmp_path / "hosts.yml").write_text(hosts)
    monkeypatch.setattr(folder_git, "sys", type("Mac", (), {"platform": "darwin"}))
    looked_up: list[str] = []
    monkeypatch.setattr(folder_git, "open_pull_request", lambda _path, branch: looked_up.append(branch))

    def ask(**more) -> dict:
        ws = _WS()
        asyncio.run(actions.handle_git_folder_pull_request(ws, {"path": "/p", "branch": "b", **more}))
        return ws.frames[-1]["data"]

    assert bool(ask().get("asks_keychain")) is asks
    assert looked_up == ([] if asks else ["b"])
    looked_up.clear()
    assert "asks_keychain" not in ask(asked=True)
    assert looked_up == ["b"]


def test_elsewhere_gh_is_asked_as_before(monkeypatch) -> None:
    monkeypatch.setattr(folder_git, "sys", type("Linux", (), {"platform": "linux"}))
    assert folder_git.gh_asks_keychain() is False
