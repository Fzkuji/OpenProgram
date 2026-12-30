"""Component tests for non-blocking RepoCodeIndex auto-warm and prefetch integration."""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from openprogram.host import sandbox
from openprogram.interfaces.server.routes import project_folder
from openprogram.programs.tools.code.semble import shared as semble_shared
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.context.prompt_assembly import turn_context
from openprogram.runtime.context.session_database import default_db
from openprogram.runtime.conversation.turn_runtime.preparation import prepare_turn
from openprogram.runtime.conversation.turn_runtime.turn_writer import TurnWriter
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.state import code_index as code_index_mod
from openprogram.state import code_index_warmup as warmup
from openprogram.state.store.session import session_store


@pytest.fixture(autouse=True)
def _clean_warmup():
    warmup.reset_repo_index_warmup_state()
    yield
    warmup.reset_repo_index_warmup_state()
    code_index_mod.close_pooled_repo_indices()


@contextmanager
def _real_project(tmp_path: Path, *, with_git: bool = True):
    """Create a project outside the mocked temp root so auto-warm treats it as a real repo."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
        patch.setenv("OPENPROGRAM_PROACTIVE_CODE_PREFETCH", "1")
        patch.setenv("OPENPROGRAM_AUTO_WARM_CODE_INDEX", "1")
        fake_tmp = tmp_path / "sys_tmp"
        fake_tmp.mkdir(parents=True, exist_ok=True)
        patch.setattr(warmup, "_temp_roots", lambda: (fake_tmp.resolve(),))

        root = tmp_path / "workspace" / "billing"
        root.mkdir(parents=True)
        if with_git:
            (root / ".git").mkdir()
        (root / "tax.py").write_text(
            "def calculate_tax(amount: float) -> float:\n    return amount * 0.2\n",
            encoding="utf-8",
        )
        patch.setattr(session_store.shared, "_default_store", None)
        with closing(session_store.default_store()) as db:
            assert default_db() is db
            db.create_session("auto-warm-session", "main", work_dir=str(root))
            yield root


def _run_turn(msg_id: str, text: str, *, owner: bool = True, **kwargs) -> str:
    db = default_db()
    req = TurnRequest(
        "auto-warm-session",
        text,
        "main",
        "web",
        **(local_owner_authority() if owner else {}),
        **kwargs,
    )
    prepare_turn(
        db=db,
        req=req,
        writer=TurnWriter(db, req),
        user_msg_id=msg_id,
        on_event=lambda _: None,
    )
    (node,) = db.get_messages_by_id(req.session_id, [msg_id])
    return turn_context.entry_text(turn_context.entries(node), "memory_prefetch")


def test_turn_1_triggers_non_blocking_auto_warm_and_turn_2_gets_code_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(warmup, "DEFAULT_DEBOUNCE_S", 0.05)
    with _real_project(tmp_path) as root:
        db_file = warmup.repo_index_db_path(root)
        assert not db_file.exists()

        # Turn 1 must return immediately without stalling even when index build is delayed.
        started = time.monotonic()
        first = _run_turn("q1", "Explain how calculate_tax() works in tax.py")
        elapsed = time.monotonic() - started

        assert "calculate_tax" not in first
        assert elapsed < 2.0
        assert warmup.is_repo_index_warming(root) or db_file.exists()

        assert warmup.wait_for_repo_index_warmup(root, timeout=10.0)
        assert db_file.is_file() and db_file.stat().st_size > 0

        # Subsequent turn receives instant real code-context hits.
        second = _run_turn("q2", "Fix calculate_tax() rounding in tax.py")
        assert "<proactive-code-context>" in second
        assert "calculate_tax (tax.py:1-2)" in second


def test_single_flight_deduplicates_concurrent_warm_triggers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    fake_tmp = tmp_path / "sys_tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(warmup, "_temp_roots", lambda: (fake_tmp.resolve(),))

    repo = tmp_path / "workspace" / "dedup_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "mod.py").write_text("def alpha():\n    return 42\n", encoding="utf-8")

    build_started = threading.Event()
    release_build = threading.Event()
    build_calls: list[Path] = []
    real_get_pooled = code_index_mod.get_pooled_repo_index

    def slow_get_pooled(root, **kwargs):
        build_calls.append(Path(root).resolve())
        build_started.set()
        release_build.wait(timeout=5.0)
        return real_get_pooled(root, **kwargs)

    monkeypatch.setattr(code_index_mod, "get_pooled_repo_index", slow_get_pooled)

    results: list[bool] = []
    barrier = threading.Barrier(8)

    def _trigger() -> None:
        barrier.wait(timeout=5.0)
        results.append(warmup.schedule_repo_index_warmup(repo, debounce_s=0.0))

    threads = [threading.Thread(target=_trigger) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    # Exactly one caller wins single-flight scheduling.
    assert results.count(True) == 1
    assert results.count(False) == 7
    assert build_started.wait(timeout=5.0)

    # Additional trigger while build is actively in-flight also deduplicates.
    assert warmup.schedule_repo_index_warmup(repo, debounce_s=0.0) is False

    release_build.set()
    assert warmup.wait_for_repo_index_warmup(repo, timeout=10.0)
    assert len(build_calls) == 1
    assert warmup.repo_index_db_path(repo).is_file()


def test_project_open_and_semble_helper_warm_index_for_first_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(warmup, "DEFAULT_DEBOUNCE_S", 0.0)
    with _real_project(tmp_path) as root:
        db_file = warmup.repo_index_db_path(root)
        assert not db_file.exists()

        # Opening the project folder warms RepoCodeIndex in the background.
        project_folder._warm_opened_project_folder(str(root))
        assert warmup.wait_for_repo_index_warmup(root, timeout=10.0)
        assert db_file.is_file()

        # Very first turn already receives real code-context hits.
        first = _run_turn("q1", "Where is calculate_tax defined?")
        assert "calculate_tax (tax.py:1-2)" in first

        # Calling semble shared helper after index is already present is a fast no-op.
        assert semble_shared.warm_repo_code_index(root, debounce_s=0.0) is False


def test_restricted_turn_and_non_project_dir_do_not_trigger_auto_warm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(warmup, "DEFAULT_DEBOUNCE_S", 0.0)

    # Restricted turn (read denied / non-owner) must not auto-warm even a real repo.
    with _real_project(tmp_path / "restricted") as root:
        db_file = warmup.repo_index_db_path(root)
        assert "calculate_tax" not in _run_turn("q_deny", "Fix calculate_tax()", permission_rules=PermissionRules(deny=["read"]))
        assert "calculate_tax" not in _run_turn("q_guest", "Fix calculate_tax()", owner=False)
        assert "calculate_tax" not in _run_turn("q_notools", "Fix calculate_tax()", profile_snapshot={"tools": {"mode": "none"}})
        assert warmup.wait_for_repo_index_warmup(root, timeout=2.0)
        assert not db_file.exists()

    # Non-project bare directory (no .git / no manifest) must not auto-warm.
    with _real_project(tmp_path / "bare", with_git=False) as bare_root:
        db_file = warmup.repo_index_db_path(bare_root)
        assert "calculate_tax" not in _run_turn("q_bare", "Fix calculate_tax()")
        assert warmup.wait_for_repo_index_warmup(bare_root, timeout=2.0)
        assert not db_file.exists()


def test_active_sandbox_read_denial_blocks_auto_warm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(warmup, "DEFAULT_DEBOUNCE_S", 0.0)
    with _real_project(tmp_path) as root:
        db_file = warmup.repo_index_db_path(root)
        policy = sandbox.SandboxPolicy(deny_read=(str(root.resolve()),))
        monkeypatch.setattr(sandbox, "resolve_policy", lambda **_: policy)
        assert "calculate_tax" not in _run_turn("q_denied", "Fix calculate_tax()")
        assert warmup.wait_for_repo_index_warmup(root, timeout=2.0)
        assert not db_file.exists()


def test_project_folder_warm_hook_does_not_import_runtime_conversation(tmp_path: Path) -> None:
    """Calling ``project_folder._warm_opened_project_folder`` must not eagerly pull in ``runtime.conversation``."""
    repo_root = Path(__file__).resolve().parents[3]
    tmp_git = tmp_path / "tmp_git_repo"
    (tmp_git / ".git").mkdir(parents=True)
    probe = (
        "import json, sys\n"
        "from openprogram.interfaces.server.routes import project_folder\n"
        f"project_folder._warm_opened_project_folder({str(tmp_git)!r})\n"
        "print(json.dumps({\n"
        "    'has_runtime_conversation': 'openprogram.runtime.conversation' in sys.modules,\n"
        "    'has_turn_runtime': 'openprogram.runtime.conversation.turn_runtime' in sys.modules,\n"
        "    'has_state_code_index': 'openprogram.state.code_index' in sys.modules,\n"
        "    'has_state_warmup': 'openprogram.state.code_index_warmup' in sys.modules,\n"
        "}))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root) + os.pathsep + env.get("PYTHONPATH", "")
    env["OPENPROGRAM_DATA_DIR"] = str(tmp_path / "state")
    out = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        env=env,
    )
    flags = json.loads(out.stdout.strip().splitlines()[-1])
    assert flags == {
        "has_runtime_conversation": False,
        "has_turn_runtime": False,
        "has_state_code_index": False,
        "has_state_warmup": True,
    }


def test_shutdown_cancels_debounced_warmup_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    fake_tmp = tmp_path / "sys_tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(warmup, "_temp_roots", lambda: (fake_tmp.resolve(),))

    repo = tmp_path / "workspace" / "cancel_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "app.py").write_text("def handler():\n    return 1\n", encoding="utf-8")

    # Schedule with a long debounce, then stop immediately.
    assert warmup.schedule_repo_index_warmup(repo, debounce_s=30.0) is True
    assert warmup.is_repo_index_warming(repo)

    started = time.monotonic()
    warmup.stop_repo_index_warmup(wait=True, timeout=2.0)
    assert time.monotonic() - started < 1.5
    assert not warmup.is_repo_index_warming(repo)
    assert not warmup.repo_index_db_path(repo).exists()
    # Further scheduling while stopped is refused.
    assert warmup.schedule_repo_index_warmup(repo, debounce_s=0.0, force=True) is False


def test_partial_db_does_not_block_full_warmup_and_large_git_repo_uses_prioritized_capping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("OPENPROGRAM_PROACTIVE_CODE_PREFETCH", "1")
    monkeypatch.setenv("OPENPROGRAM_AUTO_WARM_CODE_INDEX", "1")
    fake_tmp = tmp_path / "sys_tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(warmup, "_temp_roots", lambda: (fake_tmp.resolve(),))

    repo = tmp_path / "workspace" / "large_git_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "generated").mkdir(parents=True)
    (repo / "ignored_dir").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")

    for i in range(4):
        (repo / "src" / f"core_{i}.py").write_text(f"def core_fn_{i}():\n    return {i}\n", encoding="utf-8")
        (repo / "tests" / f"test_{i}.py").write_text(f"def test_fn_{i}():\n    return {i}\n", encoding="utf-8")
        (repo / "generated" / f"gen_{i}.py").write_text(f"def gen_fn_{i}():\n    return {i}\n", encoding="utf-8")
    (repo / "ignored_dir" / "secret.py").write_text("def ignored_fn():\n    return 0\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    # 1. A truncated partial refresh (simulating a small cap) must NOT mark warmup_complete='1'
    #    and must NOT block schedule_repo_index_warmup.
    partial = code_index_mod.get_pooled_repo_index(repo, refresh=True, max_files=2)
    assert partial.is_warmup_complete() is False
    assert warmup.is_repo_index_warm(repo) is False

    # 2. Warmup on a repo exceeding max_source_files (12 > 6) must NOT hard-abort;
    #    it uses git ls-files fast path + prioritized capping and marks warmup_complete='1'.
    assert warmup.schedule_repo_index_warmup(repo, debounce_s=0.0, max_source_files=6) is True
    assert warmup.wait_for_repo_index_warmup(repo, timeout=10.0)
    assert warmup.is_repo_index_warm(repo) is True

    idx = code_index_mod.get_pooled_repo_index(repo, refresh=False)
    assert idx.is_warmup_complete() is True
    assert idx.get_meta("warmup_truncated") == "1"
    for i in range(4):
        assert idx.search_symbols(f"core_fn_{i}"), f"missing prioritized primary file core_{i}.py"
    assert idx.search_symbols("ignored_fn") == []
    # Subsequent warmup attempt skips cleanly now that warmup_complete='1'.
    assert warmup.schedule_repo_index_warmup(repo, debounce_s=0.0, max_source_files=6) is False


def test_git_ls_source_relpaths_passes_devnull_fsmonitor_longpaths_and_no_optional_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.host._platform import process_ownership
    from openprogram.state.files import git_long_paths

    repo = tmp_path / "git_opts_repo"
    (repo / ".git").mkdir(parents=True)
    captured: list[tuple[list[str], dict]] = []

    def fake_run(args, **kwargs):
        captured.append((list(args), dict(kwargs)))
        return subprocess.CompletedProcess(args, 0, stdout=b"src/a.py\x00", stderr=b"")

    monkeypatch.setattr(process_ownership, "run_with_deadline", fake_run)
    monkeypatch.setattr(git_long_paths, "LONG_PATH_OPTIONS", ("-c", "core.longpaths=true"))

    rels = code_index_mod._git_ls_source_relpaths(repo)
    assert rels == ["src/a.py"]
    assert len(captured) == 1
    cmd, kwargs = captured[0]
    assert cmd[:6] == ["git", "-c", "core.longpaths=true", "-c", "core.fsmonitor=false", "ls-files"]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["env"]["GIT_OPTIONAL_LOCKS"] == "0"
