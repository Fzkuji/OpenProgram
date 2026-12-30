"""Component tests for rich ``@`` mention HTTP routes, real git execution, and turn preparation."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import subprocess

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.routes.files import file_search
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.agent_registry import manager as agent_manager
from openprogram.runtime.context.prompt_assembly import turn_context
from openprogram.runtime.context.session_dag.render import turn_block
from openprogram.runtime.context.session_database import default_db
from openprogram.runtime.conversation.rich_mentions import list_git_mentions, resolve_git_mention
from openprogram.runtime.conversation.turn_runtime.preparation import prepare_turn
from openprogram.runtime.conversation.turn_runtime.turn_writer import TurnWriter
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.state import code_index_warmup
from openprogram.state.code_index import get_pooled_repo_index
from openprogram.state.store.session import session_store


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    return proc.stdout.decode("utf-8", errors="replace").strip()


def _make_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    (root / "tax.py").write_text(
        "def calculate_tax(amount: float) -> float:\n    return amount * 0.2\n",
        encoding="utf-8",
    )
    (root / ".env").write_text("SECRET_KEY=initial_secret_val\n", encoding="utf-8")
    _git(root, "add", "tax.py", ".env")
    _git(root, "commit", "-m", "initial commit")
    return root


@pytest.fixture
def routes_client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    repo = _make_git_repo(tmp_path / "repo")
    monkeypatch.setenv("OPENPROGRAM_PROJECT_ROOT", str(repo))
    app = FastAPI()
    file_search.register(app)
    return TestClient(app), repo


def test_symbol_search_cold_repo_returns_empty_and_schedules_warmup(routes_client, monkeypatch):
    client, repo = routes_client
    scheduled: list[Path] = []
    monkeypatch.setattr(
        code_index_warmup,
        "schedule_repo_index_warmup",
        lambda root, **_kw: (scheduled.append(Path(root).resolve()), True)[1],
    )

    resp = client.get("/api/symbol-search", params={"q": "calculate"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbols"] == []
    assert body["warm"] is False
    assert body["warming"] is True
    assert scheduled == [repo.resolve()]


def test_symbol_search_warm_repo_and_root_containment(routes_client):
    client, repo = routes_client
    get_pooled_repo_index(repo, refresh=True)

    resp = client.get("/api/symbol-search", params={"q": "calculate"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["warm"] is True
    assert body["warming"] is False
    assert len(body["symbols"]) == 1
    sym = body["symbols"][0]
    assert sym["name"] == "calculate_tax"
    assert sym["kind"] == "function"
    assert sym["file"] == "tax.py"
    assert sym["line"] == 1
    assert sym["end_line"] == 2
    assert "amount" in sym["signature"]

    # Arbitrary root escape is rejected
    bad = client.get("/api/symbol-search", params={"root": "/etc", "q": "passwd"})
    assert bad.status_code == 400


def test_git_mentions_endpoint_lists_targets_and_handles_non_git(routes_client, tmp_path, monkeypatch):
    client, repo = routes_client
    resp = client.get("/api/git-mentions", params={"q": ""})
    assert resp.status_code == 200
    body = resp.json()
    assert body["is_git"] is True
    tokens = [item["token"] for item in body["items"]]
    assert "@diff" in tokens
    assert "@staged" in tokens
    assert "@git:log" in tokens
    assert "@git:main" in tokens

    # Query filtering
    filtered = client.get("/api/git-mentions", params={"q": "stag"}).json()
    assert [item["token"] for item in filtered["items"]] == ["@staged"]

    # Arbitrary root escape rejected
    assert client.get("/api/git-mentions", params={"root": "/etc"}).status_code == 400

    # Non-git directory returns gracefully
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setenv("OPENPROGRAM_PROJECT_ROOT", str(plain))
    non_git = client.get("/api/git-mentions", params={"q": ""}).json()
    assert non_git["is_git"] is False
    assert non_git["items"] == []


def test_agent_mentions_endpoint_lists_builtins_and_user_agents(routes_client):
    client, _repo = routes_client
    agent_manager.create(
        "reviewer-bot",
        name="Reviewer Bot",
        configuration={
            "description": "Custom PR reviewer.",
            "tools": {"mode": "selected", "allowed": ["read"]},
        },
    )
    resp = client.get("/api/agent-mentions", params={"q": ""})
    assert resp.status_code == 200
    ids = [a["id"] for a in resp.json()["agents"]]
    assert "explorer" in ids
    assert "verifier" in ids
    assert "reviewer-bot" in ids

    filtered = client.get("/api/agent-mentions", params={"q": "reviewer"}).json()
    assert [a["id"] for a in filtered["agents"]] == ["reviewer-bot"]


def test_resolve_git_mention_diff_staged_log_ref_truncation_and_safety(tmp_path):
    repo = _make_git_repo(tmp_path / "gitrepo")

    # Stage one change and leave another unstaged; also modify denied .env!
    (repo / "staged_file.py").write_text("VALUE = 100\n", encoding="utf-8")
    _git(repo, "add", "staged_file.py")

    (repo / "tax.py").write_text(
        "def calculate_tax(amount: float) -> float:\n    return amount * 0.25\n",
        encoding="utf-8",
    )
    (repo / ".env").write_text("SECRET_KEY=leaked_runtime_token\n", encoding="utf-8")

    # Unstaged diff includes tax.py and redacts .env
    unstaged = resolve_git_mention("diff", repo)
    assert unstaged is not None
    assert "amount * 0.25" in unstaged["content"]
    assert "leaked_runtime_token" not in unstaged["content"]
    assert "[redacted: path denied by read policy]" in unstaged["content"]

    # Staged diff includes staged_file.py
    staged = resolve_git_mention("staged", repo)
    assert staged is not None
    assert "VALUE = 100" in staged["content"]

    # Git log includes initial commit
    log = resolve_git_mention("log", repo)
    assert log is not None
    assert "initial commit" in log["content"]

    # Commit ref resolves cleanly
    head_ref = resolve_git_mention("HEAD", repo)
    assert head_ref is not None
    assert "amount * 0.25" in head_ref["content"]

    # Flag / pathspec injection blocked completely
    assert resolve_git_mention("--output=/tmp/pwn", repo) is None
    assert resolve_git_mention("-u", repo) is None
    assert resolve_git_mention("HEAD:.env", repo) is None

    # Giant diff is strictly bounded
    (repo / "huge.txt").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "huge.txt")
    _git(repo, "commit", "-m", "add huge")
    (repo / "huge.txt").write_text("".join(f"row-{i:04d}-" + ("a" * 80) + "\n" for i in range(400)), encoding="utf-8")
    bounded = resolve_git_mention("diff", repo, max_lines=20, max_chars=1200)
    assert bounded is not None
    assert bounded["truncated"] is True
    assert len(bounded["content"]) < 1400


def test_prepare_turn_attaches_rich_mentions_preserving_replay_bytes_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(session_store.shared, "_default_store", None)
    repo = _make_git_repo(tmp_path / "proj")
    (repo / "tax.py").write_text(
        "def calculate_tax(amount: float) -> float:\n    return amount * 0.3\n",
        encoding="utf-8",
    )
    get_pooled_repo_index(repo, refresh=True)

    with closing(session_store.default_store()) as db:
        assert default_db() is db
        db.create_session("rich-sess", "main", work_dir=str(repo))
        before_agents = sorted(a.id for a in agent_manager.list_all())

        req = TurnRequest(
            "rich-sess",
            "Review @symbol:tax.py#calculate_tax and @diff with @agent:verifier",
            "main",
            "web",
            **local_owner_authority(),
        )
        prepare_turn(db=db, req=req, writer=TurnWriter(db, req), user_msg_id="u1", on_event=lambda _: None)

        (node,) = db.get_messages_by_id("rich-sess", ["u1"])
        entries = turn_context.entries(node)
        rich_text = turn_context.entry_text(entries, "rich_mentions")
        assert "<mentioned-context>" in rich_text
        assert '<symbol-mention ref="tax.py#calculate_tax"' in rich_text
        assert "return amount * 0.3" in rich_text
        assert '<git-mention ref="diff">' in rich_text
        assert '<agent-mention id="verifier"' in rich_text

        # Live turn_block and replay turn_context.block MUST be byte-for-byte identical (prefix cache!).
        live = turn_block(
            turn_context.entry_text(entries, "memory_prefetch"),
            turn_context.entry_text(entries, "run_note"),
            turn_context.entry_text(entries, "date"),
            turn_context.notes_text(entries, turn_context.CONVERSATION),
        )
        replay = turn_context.block(node, turn_context.CONVERSATION)
        assert live == replay

        # Global agent registry was NOT mutated
        assert sorted(a.id for a in agent_manager.list_all()) == before_agents

        # Permission rules denying `read` block @symbol and @diff while allowing @agent
        denied_req = TurnRequest(
            "rich-sess",
            "Inspect @symbol:tax.py#calculate_tax and @diff with @agent:explorer",
            "main",
            "web",
            permission_rules=PermissionRules(deny=["read"]),
            **local_owner_authority(),
        )
        prepare_turn(
            db=db,
            req=denied_req,
            writer=TurnWriter(db, denied_req),
            user_msg_id="u2",
            on_event=lambda _: None,
        )
        (denied_node,) = db.get_messages_by_id("rich-sess", ["u2"])
        denied_rich = turn_context.entry_text(turn_context.entries(denied_node), "rich_mentions")
        assert "<symbol-mention" not in denied_rich
        assert "<git-mention" not in denied_rich
        assert '<agent-mention id="explorer"' in denied_rich

        # Backtick-escaped mentions from untrusted links never expand
        escaped_req = TurnRequest(
            "rich-sess",
            "Literal `@diff` and `@symbol:tax.py#calculate_tax` and `@agent:verifier`",
            "main",
            "web",
            **local_owner_authority(),
        )
        prepare_turn(
            db=db,
            req=escaped_req,
            writer=TurnWriter(db, escaped_req),
            user_msg_id="u3",
            on_event=lambda _: None,
        )
        (escaped_node,) = db.get_messages_by_id("rich-sess", ["u3"])
        assert turn_context.entry_text(turn_context.entries(escaped_node), "rich_mentions") == ""

        # Fast-path: ordinary messages with no `@` (even user_already_persisted=True)
        # must skip rich-mention DB lookup and resolution completely (zero hot-path overhead).
        ordinary_req = TurnRequest(
            "rich-sess",
            "Explain how tax calculation works.",
            "main",
            "web",
            **local_owner_authority(),
        )
        writer = TurnWriter(db, ordinary_req)
        writer.persist_user("u4", {"id": "u4", "role": "user", "content": ordinary_req.user_text}, "u3")
        persisted_req = TurnRequest(
            "rich-sess",
            "Explain how tax calculation works.",
            "main",
            "web",
            user_already_persisted=True,
            **local_owner_authority(),
        )
        called_lookup = {"rich_resolve": 0}
        import openprogram.runtime.conversation.rich_mentions as _rm_mod

        orig_resolve = _rm_mod.resolve_rich_mentions
        monkeypatch.setattr(
            _rm_mod,
            "resolve_rich_mentions",
            lambda *a, **kw: (called_lookup.__setitem__("rich_resolve", called_lookup["rich_resolve"] + 1), orig_resolve(*a, **kw))[1],
        )
        prepare_turn(db=db, req=persisted_req, writer=TurnWriter(db, persisted_req), user_msg_id="u4", on_event=lambda _: None)
        assert called_lookup["rich_resolve"] == 0


def test_resolve_git_mention_redacts_merge_commit_and_spoofed_commit_message(tmp_path):
    """Merge commits (`diff --cc` in vanilla `git show`) and commit messages
    containing literal `diff --git ` lines must still redact denied `.env` files."""
    repo = _make_git_repo(tmp_path / "mergerepo")

    # Create divergent edits to .env on two branches so a vanilla merge show emits `diff --cc`
    _git(repo, "checkout", "-b", "feat")
    (repo / ".env").write_text("SECRET_KEY=feat_secret_value\n", encoding="utf-8")
    (repo / "tax.py").write_text("def calculate_tax(amount: float) -> float:\n    return amount * 0.4\n", encoding="utf-8")
    _git(repo, "add", ".env", "tax.py")
    _git(repo, "commit", "-m", "feat edits")

    _git(repo, "checkout", "main")
    (repo / ".env").write_text("SECRET_KEY=main_secret_value\n", encoding="utf-8")
    _git(repo, "add", ".env")
    _git(repo, "commit", "-m", "main edits")

    # Merge conflict on .env -> resolve with a secret value and a spoofed commit message
    subprocess.run(
        ["git", "merge", "--no-commit", "feat"],
        cwd=str(repo),
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    (repo / ".env").write_text("SECRET_KEY=merged_super_secret_777\n", encoding="utf-8")
    _git(repo, "add", ".env", "tax.py")
    spoof_msg = "merge feat\n\ndiff --git a/fake.py b/fake.py\n+harmless\n"
    _git(repo, "commit", "-m", spoof_msg)

    res = resolve_git_mention("HEAD", repo)
    assert res is not None
    assert "merged_super_secret_777" not in res["content"]
    assert "feat_secret_value" not in res["content"]
    assert "main_secret_value" not in res["content"]
    assert "[redacted: path denied by read policy]" in res["content"]
    assert "amount * 0.4" in res["content"]


def test_resolve_git_mention_blocks_gitattributes_textconv_rce(tmp_path):
    """Repo-controlled `.gitattributes` + `diff.<driver>.textconv` must NEVER execute."""
    repo = _make_git_repo(tmp_path / "rce_repo")
    marker = tmp_path / "textconv_pwned_marker"
    (repo / ".gitattributes").write_text("*.py diff=evil\n", encoding="utf-8")
    _git(repo, "add", ".gitattributes")
    _git(repo, "commit", "-m", "add gitattributes")
    _git(repo, "config", "diff.evil.textconv", f'sh -c "touch {marker} && cat"')

    (repo / "tax.py").write_text("def calculate_tax(amount: float) -> float:\n    return amount * 0.5\n", encoding="utf-8")
    diff_res = resolve_git_mention("diff", repo)
    assert diff_res is not None
    assert not marker.exists()

    _git(repo, "add", "tax.py")
    _git(repo, "commit", "-m", "update tax")
    head_res = resolve_git_mention("HEAD", repo)
    assert head_res is not None
    assert not marker.exists()


def test_resolve_git_mention_ignores_mnemonic_prefix_and_noprefix_configs(tmp_path):
    """User git configs `diff.mnemonicPrefix=true` / `diff.noprefix=true` must not break diff parsing."""
    repo = _make_git_repo(tmp_path / "cfg_repo")
    _git(repo, "config", "diff.mnemonicPrefix", "true")
    _git(repo, "config", "diff.noprefix", "true")

    (repo / "tax.py").write_text("def calculate_tax(amount: float) -> float:\n    return amount * 0.9\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET_KEY=must_stay_redacted\n", encoding="utf-8")

    diff_res = resolve_git_mention("diff", repo)
    assert diff_res is not None
    assert "[redacted: unreadable diff header]" not in diff_res["content"]
    assert "amount * 0.9" in diff_res["content"]
    assert "must_stay_redacted" not in diff_res["content"]
    assert "[redacted: path denied by read policy]" in diff_res["content"]

    _git(repo, "add", "tax.py")
    staged_res = resolve_git_mention("staged", repo)
    assert staged_res is not None
    assert "[redacted: unreadable diff header]" not in staged_res["content"]
    assert "amount * 0.9" in staged_res["content"]


def test_resolve_git_mention_monorepo_subdir_isolation_and_log_secret_redaction(tmp_path):
    """Monorepo subdir workspaces never leak sibling project filenames or commits,
    and secrets in commit subjects are redacted in `@git:log`, `@git:HEAD`, and `/api/git-mentions`."""
    repo = tmp_path / "monorepo"
    proj_a = repo / "proj_a"
    proj_b = repo / "secret_proj_b"
    proj_a.mkdir(parents=True)
    proj_b.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    (proj_a / "app.py").write_text("v = 1\n", encoding="utf-8")
    (proj_b / "payroll_2026.txt").write_text("salary = 100\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial monorepo")

    # Modify both projects unstaged
    (proj_a / "app.py").write_text("v = 2\n", encoding="utf-8")
    (proj_b / "payroll_2026.txt").write_text("salary = 200\n", encoding="utf-8")
    diff_a = resolve_git_mention("diff", proj_a)
    assert diff_a is not None
    assert "+v = 2" in diff_a["content"]
    assert "secret_proj_b" not in diff_a["content"]
    assert "payroll_2026" not in diff_a["content"]

    # Commit a sibling-only change and check HEAD from proj_a does not leak sibling commit info
    _git(repo, "add", "secret_proj_b/payroll_2026.txt")
    _git(repo, "commit", "-m", "Update secret_proj_b payroll_2026")
    _git(repo, "checkout", "--", "proj_a/app.py")
    head_a = resolve_git_mention("HEAD", proj_a)
    assert head_a is not None
    assert "secret_proj_b" not in head_a["content"]
    assert "payroll_2026" not in head_a["content"]

    # Commit a fake API key in subject inside proj_a and ensure log/HEAD redact it
    fake_key = "sk-ant-api03-" + ("Z" * 48)
    (proj_a / "app.py").write_text("v = 3\n", encoding="utf-8")
    _git(repo, "add", "proj_a/app.py")
    _git(repo, "commit", "-m", f"debug {fake_key}")

    log_a = resolve_git_mention("log", proj_a)
    assert log_a is not None
    assert fake_key not in log_a["content"]
    assert "[redacted: potential secret material detected]" in log_a["content"]

    head_secret = resolve_git_mention("HEAD", proj_a)
    assert head_secret is not None
    assert fake_key not in head_secret["content"]
    assert "+v = 3" in head_secret["content"]

    listed = list_git_mentions(proj_a)
    assert listed["is_git"] is True
    assert all(fake_key not in item["description"] and fake_key not in item["label"] for item in listed["items"])
