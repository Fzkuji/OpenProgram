"""The groups in a saved authority, and one result for each test file that a change reaches."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.runtime.verification.gates import selective_pytest_verifier
from openprogram.state.authority import sanitize_authority_snapshot
from openprogram.state.code_index import close_pooled_repo_indices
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
def _clean_wave17c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    close_pooled_repo_indices()
    reset_flaky_test_quarantine_store()
    yield
    close_pooled_repo_indices()
    reset_flaky_test_quarantine_store()


def test_a_saved_authority_without_groups_says_so():
    snap = sanitize_authority_snapshot({"speaker_kind": "oauth_client", "principal_id": "u1", "workspace_id": "ws-grp"})
    assert snap is not None and snap["groups"] == []


def test_wave17c_selective_pytest_per_file_isolation_quarantine_nan(tmp_path: Path):
    # P1-6: non-Python tests excluded from pytest & failing test A does NOT fail passing test B
    repo = tmp_path / "repo_sel"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "pkg" / "core.py").write_text("def f(): return 1\n", encoding="utf-8")
    (repo / "tests" / "test_fail.py").write_text("from pkg.core import f\ndef test_f(): assert f() == 1\n", encoding="utf-8")
    (repo / "tests" / "test_pass.py").write_text("from pkg.core import f\ndef test_p(): assert f() == 1\n", encoding="utf-8")
    (repo / "tests" / "test_web.test.ts").write_text("import { f } from '../pkg/core';\n", encoding="utf-8")

    seen_files: list[str] = []

    def _per_file_runner(cmd, **_kw):
        tpath = [a for a in cmd if str(a).endswith(".py")][-1]
        seen_files.append(Path(tpath).name)
        rc = 1 if Path(tpath).name == "test_fail.py" else 0
        return SimpleNamespace(returncode=rc, stdout="run", stderr="")

    rep = selective_pytest_verifier(["pkg/core.py"], repo_root=repo, workspace_id="ws-sel", runner=_per_file_runner)
    assert rep.passed is False
    assert sorted(seen_files) == ["test_fail.py", "test_pass.py"]
    qstore = get_flaky_test_quarantine_store()
    recs = {r["test_id"]: r for r in qstore.list_tests(workspace_id="ws-sel")}
    assert recs["tests/test_fail.py"]["fail_count"] == 1
    assert recs["tests/test_pass.py"]["pass_count"] == 1 and recs["tests/test_pass.py"]["fail_count"] == 0

    # P1-7: non-finite duration_ms rejected
    with pytest.raises(ValueError, match="duration_ms"):
        qstore.record_outcome("tests/test_pass.py", passed=True, workspace_id="ws-sel", duration_ms=float("nan"))
