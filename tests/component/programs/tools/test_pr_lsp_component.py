"""Component tests for deferred LSP refactoring tools (real JSON-RPC subprocess + Undo/Rewind)
and deferred PR/MR tools (real git repo + worktree context + GitLab mock server)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from openprogram.host._platform.process_ownership import ProcessTreeOwner
from openprogram.host.lsp.client import LanguageServer, ServerSpec
from openprogram.operations import git_hosting
from openprogram.programs.tools.code.lsp import shared as lsp_shared
from openprogram.programs.tools.code.lsp.lsp_code_actions import _code_actions_impl
from openprogram.programs.tools.code.lsp.lsp_implementation import _implementation_impl
from openprogram.programs.tools.code.lsp.lsp_rename import _rename_impl
from openprogram.programs.tools.code.pr import backend as pr_backend
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind, rewind_to
from openprogram.state.facts import host as host_facts
from openprogram.state.secrets.vault import reset_secret_vault
import openprogram.state.store as state_store
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot.checkpoint.helpers import capture_prompt_checkpoint
from openprogram.state.worktree import context as wt_context
from openprogram.state.worktree import git_hosts, gitlab_api, merge_requests

from tests.component.webui.projects.gitlab_answers import ADDRESS, Server as GitLabMockServer

FAKE_REFACTOR_LSP = textwrap.dedent('''
    import json, sys
    from pathlib import Path

    def send(payload):
        body = json.dumps(payload).encode("utf-8")
        sys.stdout.buffer.write(
            f"Content-Length: {len(body)}\\r\\n\\r\\n".encode("ascii") + body
        )
        sys.stdout.buffer.flush()

    def read():
        headers = {}
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                return None
            line = line.strip()
            if not line:
                break
            name, _, value = line.partition(b":")
            headers[name.strip().lower()] = value.strip()
        length = int(headers.get(b"content-length", 0))
        return json.loads(sys.stdin.buffer.read(length).decode("utf-8")) if length else None

    init_caps = {}
    ws_root = None

    while True:
        msg = read()
        if msg is None:
            break
        method = msg.get("method")
        if method == "initialize":
            params = msg.get("params") or {}
            init_caps = params.get("capabilities") or {}
            root_uri = params.get("rootUri") or ""
            ws_root = root_uri
            send({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {
                    "capabilities": {
                        "implementationProvider": True,
                        "codeActionProvider": {"resolveProvider": True},
                        "renameProvider": {"prepareProvider": True},
                    }
                },
            })
        elif method == "textDocument/implementation":
            uri = msg["params"]["textDocument"]["uri"]
            send({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": [{
                    "uri": uri,
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
                }],
            })
        elif method == "textDocument/codeAction":
            uri = msg["params"]["textDocument"]["uri"]
            send({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": [{
                    "title": "Add header comment",
                    "kind": "quickfix",
                    "isPreferred": True,
                    "data": {"uri": uri},
                }],
            })
        elif method == "codeAction/resolve":
            action = dict(msg["params"])
            uri = (action.get("data") or {}).get("uri", "")
            action["edit"] = {
                "changes": {
                    uri: [{
                        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
                        "newText": "# fixed\\n",
                    }]
                }
            }
            send({"jsonrpc": "2.0", "id": msg["id"], "result": action})
        elif method == "textDocument/prepareRename":
            pos = msg["params"]["position"]
            send({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {
                    "range": {"start": pos, "end": {"line": pos["line"], "character": pos["character"] + 5}},
                    "placeholder": "greet",
                },
            })
        elif method == "textDocument/rename":
            new_name = msg["params"]["newName"]
            uri = msg["params"]["textDocument"]["uri"]
            sibling_uri = uri.rsplit("/", 1)[0] + "/use_greet.py"
            send({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {
                    "documentChanges": [
                        {
                            "textDocument": {"uri": uri, "version": None},
                            "edits": [{
                                "range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 9}},
                                "newText": new_name,
                            }],
                        },
                        {
                            "textDocument": {"uri": sibling_uri, "version": None},
                            "edits": [
                                {
                                    "range": {"start": {"line": 0, "character": 17}, "end": {"line": 0, "character": 22}},
                                    "newText": new_name,
                                },
                                {
                                    "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 5}},
                                    "newText": new_name,
                                },
                            ],
                        },
                    ]
                },
            })
        elif method == "shutdown":
            send({"jsonrpc": "2.0", "id": msg["id"], "result": None})
        elif method == "exit":
            break
''')


def test_lsp_subprocess_roundtrip_rename_code_action_and_rewind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    mod = ws / "defs.py"
    caller = ws / "use_greet.py"
    mod.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    caller.write_text("from defs import greet\ngreet()\n", encoding="utf-8")

    script = tmp_path / "fake_refactor_lsp.py"
    script.write_text(FAKE_REFACTOR_LSP, encoding="utf-8")

    tree = ProcessTreeOwner()
    proc = tree.popen(
        [sys.executable, str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    spec = ServerSpec(language_id="python", binary="fake", arguments=(), install_hint="none", extensions=(".py",))
    server = LanguageServer(spec, str(ws), proc, tree)
    try:
        server.initialize()
        assert server.supports_prepare_rename() is True
        assert server.supports_code_action_resolve() is True
        monkeypatch.setattr(lsp_shared, "get_server", lambda _p: server)
        monkeypatch.setattr(
            "openprogram.programs.tools.files._post_edit_sync.sync_after_file_mutation",
            lambda *_a, **_kw: "",
        )

        # 1. lsp_implementation over real stdio JSON-RPC
        impl_out = _implementation_impl(str(mod), line=1, symbol="greet")
        assert "1 implementation" in impl_out and "defs.py:1:1" in impl_out

        # 2. lsp_rename inside a real checkpointed turn -> verifies Undo/Rewind restores BOTH files!
        sess_store = SessionStore(tmp_path / "sessions")
        monkeypatch.setattr(
            "openprogram.state.store.session.session_store.shared._default_store",
            sess_store,
            raising=False,
        )
        monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
        session_id = "lsp-rewind-session"
        sess_store.create_session(session_id, "main", title="LSP rename rewind")
        sess_store.append_message(
            session_id,
            {"id": "ROOT", "role": "user", "content": "ROOT", "predecessor": None, "display": "root"},
            advance_head=False,
        )
        sess_store.append_message(
            session_id,
            {"id": "u1", "role": "user", "content": "rename greet to welcome", "predecessor": "ROOT", "caller": "ROOT"},
            advance_head=False,
        )
        capture_prompt_checkpoint(sess_store, session_id, "u1", "r1")
        token_store = state_store._store.set(SimpleNamespace(session_id=session_id, store=sess_store))
        token_tid = state_store._current_turn_id.set("r1")
        try:
            rename_out = _rename_impl(str(mod), line=1, symbol="greet", new_name="welcome")
            assert "Applied 2 files (3 edits)" in rename_out
            assert mod.read_text(encoding="utf-8") == "def welcome():\n    return 'hi'\n"
            assert caller.read_text(encoding="utf-8") == "from defs import welcome\nwelcome()\n"
        finally:
            state_store._current_turn_id.reset(token_tid)
            state_store._store.reset(token_store)
        sess_store.append_message(
            session_id,
            {"id": "r1", "role": "assistant", "content": "Renamed.", "predecessor": "u1"},
            advance_head=False,
        )
        sess_store.set_head(session_id, "r1")

        # Rewind the turn via OpenProgram's real checkpoint/rewind transaction!
        plan = plan_rewind(session_id, "u1")
        assert plan["status"] == "ready", plan
        rewound = rewind_to(
            session_id,
            "u1",
            idempotency_key=plan["idempotency_key"],
            expected_plan_hash=plan["plan_hash"],
        )
        assert rewound["status"] == "committed", rewound
        assert mod.read_text(encoding="utf-8") == "def greet():\n    return 'hi'\n"
        assert caller.read_text(encoding="utf-8") == "from defs import greet\ngreet()\n"
        sess_store.close()

        # 3. lsp_code_actions over real stdio JSON-RPC (resolve + apply)
        ca_out = _code_actions_impl(str(mod), line=1, action_index=1, apply=True)
        assert "Applied code action 'Add header comment'" in ca_out
        assert mod.read_text(encoding="utf-8").startswith("# fixed\ndef greet():")
    finally:
        server.stop()


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(folder), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


def test_pr_tools_end_to_end_against_real_git_repo_and_gitlab_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state_dir)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: state_dir / "config.json")
    monkeypatch.setattr("openprogram.state.secrets.vault.get_state_dir", lambda: state_dir)
    reset_secret_vault()

    mock_server = GitLabMockServer()
    monkeypatch.setattr(host_facts, "git_host_request", mock_server)
    monkeypatch.setattr(gitlab_api, "which_glab", lambda: None)
    monkeypatch.setattr(git_hosts, "glab_config", dict)
    monkeypatch.setattr(merge_requests.time, "sleep", lambda _s: None)
    gitlab_api.forget_answers()

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "remote", "add", "origin", "git@git.example.com:group/sub/proj.git")
    _git(repo, "switch", "-c", "feature")

    git_hosts.add_server(ADDRESS)
    git_hosting.sign_in(ADDRESS, "glpat-good")
    thread_id = "d" * 40
    one = "projects/7/merge_requests/12"
    mock_server.routes[("POST", f"{one}/discussions/{thread_id}/notes")] = {"id": 901}
    mock_server.routes[("PUT", f"{one}/discussions/{thread_id}")] = {"id": thread_id}
    mock_server.routes[("POST", f"{one}/approve")] = {"approved": True}
    mock_server.asked.clear()

    tok = wt_context.set_worktree(str(repo))
    try:
        listed = pr_backend.pr_list_impl()
        assert "GitLab MRs in group/sub/proj" in listed
        assert "!12 [OPEN] [DRAFT] Add a thing" in listed

        read_out = pr_backend.pr_read_impl()
        assert "GitLab MR !12 [OPEN] [DRAFT]: Add a thing" in read_out
        assert f"thread_id={thread_id} | a.txt:2 [unresolved]" in read_out

        diff_out = pr_backend.pr_diff_impl()
        assert "GitLab MR !12 diff" in diff_out
        assert "a.txt" in diff_out

        checks_out = pr_backend.pr_checks_impl()
        assert "[FAILED] test (FAILURE)" in checks_out
        assert "[PASSED] build (SUCCESS)" in checks_out

        reply_out = pr_backend.pr_reply_thread_impl(number=12, thread_id=thread_id, body="Addressed!", resolve=True)
        assert f"Replied to thread {thread_id} on GitLab MR !12" in reply_out
        assert f"Thread {thread_id} resolved" in reply_out

        review_out = pr_backend.pr_review_impl(number=12, verdict="approve")
        assert "Submitted GitLab MR review on !12" in review_out
        assert "APPROVED" in review_out
    finally:
        wt_context.reset_worktree(tok)
        gitlab_api.forget_answers()
        reset_secret_vault()
