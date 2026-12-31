"""Which tests a change reaches, and a test that fails now and then is set aside."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.programs.tools.code.repo_graph import _repo_code_graph_impl
from openprogram.runtime.verification.gates import select_impacted_tests, selective_pytest_verifier
from openprogram.state.code_index import RepoCodeIndex, close_pooled_repo_indices
from openprogram.state.test_quarantine import (
    get_flaky_test_quarantine_store,
    reset_flaky_test_quarantine_store,
)


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(home / ".openprogram"))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


@pytest.fixture(autouse=True)
def _clean_wave17b_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    close_pooled_repo_indices()
    reset_flaky_test_quarantine_store()
    yield
    close_pooled_repo_indices()
    reset_flaky_test_quarantine_store()


def test_wave17b_call_graph_impact_analysis_selective_pytest_and_flaky_quarantine(tmp_path: Path):
    repo = tmp_path / "mini_repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "core.py").write_text(
        "def compute_score(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "service.py").write_text(
        "from pkg.core import compute_score\n\ndef evaluate_user(v: int) -> int:\n    return compute_score(v) + 1\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "other.py").write_text(
        "def unrelated() -> int:\n    return 42\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_service.py").write_text(
        "from pkg.service import evaluate_user\n\ndef test_eval():\n    assert evaluate_user(3) == 7\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_other.py").write_text(
        "from pkg.other import unrelated\n\ndef test_other():\n    assert unrelated() == 42\n",
        encoding="utf-8",
    )

    idx = RepoCodeIndex(repo, db_path=tmp_path / "idx.sqlite")
    try:
        stats = idx.refresh()
        assert stats["reindexed"] == 6
        impact = idx.impact_analysis(["pkg/core.py"], depth=3)
        assert impact["impacted_test_files"] == ["tests/test_service.py"]
        assert "pkg/service.py" in impact["impacted_source_files"]
        assert "tests/test_other.py" not in impact["impacted_files"]
    finally:
        idx.close()

    tool_imp = _repo_code_graph_impl("impact_analysis", "pkg/core.py", root=str(repo), depth=3, allowed_root=repo)
    assert tool_imp["impacted_test_files"] == ["tests/test_service.py"]

    # Auto-quarantine on flip instability (pass -> fail -> pass -> fail)
    qstore = get_flaky_test_quarantine_store()
    qstore.record_outcome("tests/test_service.py", passed=True, workspace_id="ws-imp")
    qstore.record_outcome("tests/test_service.py", passed=False, workspace_id="ws-imp")
    rec = qstore.record_outcome("tests/test_service.py", passed=True, workspace_id="ws-imp")
    assert rec.flaky_flips == 2 and rec.quarantined is True and rec.quarantine_reason == "auto_flaky_flip_threshold"

    plan = select_impacted_tests(repo, ["pkg/core.py"], workspace_id="ws-imp", exclude_quarantined=True)
    assert plan["selected_tests"] == []
    assert plan["skipped_quarantined"] == ["tests/test_service.py"]

    # Unquarantine -> selective_pytest_verifier invokes mocked pytest runner on tests/test_service.py
    qstore.set_quarantine("tests/test_service.py", quarantined=False, workspace_id="ws-imp")
    seen_cmds: list[list[str]] = []

    def _mock_runner(cmd, **_kw):
        seen_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

    rep = selective_pytest_verifier(
        ["pkg/core.py"],
        repo_root=repo,
        workspace_id="ws-imp",
        runner=_mock_runner,
    )
    assert rep.passed is True and rep.checker == "selective_pytest"
    assert len(seen_cmds) == 1 and any(Path(arg).as_posix().endswith("tests/test_service.py") for arg in seen_cmds[0])
