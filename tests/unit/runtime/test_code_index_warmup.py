"""Unit tests for RepoCodeIndex auto-warm eligibility, bounds, and zero import bloat."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

from openprogram.state import code_index_warmup as warmup


def test_eligibility_skips_home_temp_state_system_and_non_project_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("OPENPROGRAM_PROACTIVE_CODE_PREFETCH", "1")
    monkeypatch.setenv("OPENPROGRAM_AUTO_WARM_CODE_INDEX", "1")

    # Home directory and filesystem root are always rejected.
    assert not warmup.is_auto_warm_eligible(Path.home())
    assert not warmup.is_auto_warm_eligible(Path("/"))

    # A repo inside a real temp dir is rejected by default.
    temp_repo = tmp_path / "temp_repo"
    (temp_repo / ".git").mkdir(parents=True)
    assert not warmup.is_auto_warm_eligible(temp_repo)

    # Move temp root aside so tmp_path/workspace acts as a real non-temp workspace.
    fake_tmp = tmp_path / "sys_tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(warmup, "_temp_roots", lambda: (fake_tmp.resolve(),))

    # Bare directory without any VCS or project manifest is rejected.
    bare_dir = tmp_path / "workspace" / "notes"
    bare_dir.mkdir(parents=True)
    (bare_dir / "hello.py").write_text("def hi():\n    return 1\n", encoding="utf-8")
    assert not warmup.is_auto_warm_eligible(bare_dir)

    # OpenProgram's own state directory is rejected even if it contains a marker.
    state_repo = tmp_path / "state" / "nested_repo"
    (state_repo / ".git").mkdir(parents=True)
    assert not warmup.is_auto_warm_eligible(state_repo)

    # A real project directory with .git (or a manifest like pyproject.toml) is eligible.
    git_repo = tmp_path / "workspace" / "real_git_repo"
    (git_repo / ".git").mkdir(parents=True)
    assert warmup.is_auto_warm_eligible(git_repo)

    # Git worktree (.git is a file, not a directory) is also eligible.
    worktree_repo = tmp_path / "workspace" / "worktree_repo"
    worktree_repo.mkdir(parents=True)
    (worktree_repo / ".git").write_text("gitdir: ../real_git_repo/.git/worktrees/wt\n", encoding="utf-8")
    assert warmup.is_auto_warm_eligible(worktree_repo)

    # Manifest-only project (pyproject.toml / package.json) is eligible.
    manifest_repo = tmp_path / "workspace" / "py_project"
    manifest_repo.mkdir(parents=True)
    (manifest_repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    assert warmup.is_auto_warm_eligible(manifest_repo)


def test_eligibility_respects_opt_out_env_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tmp = tmp_path / "sys_tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(warmup, "_temp_roots", lambda: (fake_tmp.resolve(),))
    repo = tmp_path / "workspace" / "demo"
    (repo / ".git").mkdir(parents=True)

    monkeypatch.setenv("OPENPROGRAM_PROACTIVE_CODE_PREFETCH", "0")
    assert not warmup.is_auto_warm_eligible(repo)

    monkeypatch.setenv("OPENPROGRAM_PROACTIVE_CODE_PREFETCH", "1")
    monkeypatch.setenv("OPENPROGRAM_AUTO_WARM_CODE_INDEX", "0")
    assert not warmup.is_auto_warm_eligible(repo)

    monkeypatch.setenv("OPENPROGRAM_AUTO_WARM_CODE_INDEX", "1")
    assert warmup.is_auto_warm_eligible(repo)


def test_preflight_honors_gitignore_and_size_bounds(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".gitignore").write_text("generated/\nignored_file.py\n", encoding="utf-8")
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")

    # Ignored directory containing many files does not count toward the bound.
    gen = repo / "generated"
    gen.mkdir()
    for idx in range(25):
        (gen / f"gen_{idx}.py").write_text(f"VAL = {idx}\n", encoding="utf-8")
    (repo / "ignored_file.py").write_text("X = 1\n", encoding="utf-8")

    assert warmup._preflight_within_bounds(
        repo.resolve(),
        max_source_files=5,
        max_walk_entries=50,
        max_total_bytes=100_000,
        max_file_bytes=50_000,
    )

    # Exceeding max_source_files rejects auto-warm.
    for idx in range(6):
        (repo / f"src_{idx}.py").write_text(f"def fn_{idx}():\n    return {idx}\n", encoding="utf-8")
    assert not warmup._preflight_within_bounds(
        repo.resolve(),
        max_source_files=5,
        max_walk_entries=500,
        max_total_bytes=100_000,
        max_file_bytes=50_000,
    )

    # Empty / docs-only repo with zero supported source files is skipped.
    docs_repo = tmp_path / "docs_only"
    (docs_repo / ".git").mkdir(parents=True)
    (docs_repo / "README.md").write_text("# Docs only\n", encoding="utf-8")
    assert not warmup._preflight_within_bounds(
        docs_repo.resolve(),
        max_source_files=100,
        max_walk_entries=1000,
        max_total_bytes=100_000,
        max_file_bytes=50_000,
    )


def test_warmup_module_has_zero_non_stdlib_top_level_imports() -> None:
    """Importing ``code_index_warmup`` itself must not pull in ``state.code_index`` or ``programs``."""
    source = Path(warmup.__file__).read_text(encoding="utf-8")
    import ast

    tree = ast.parse(source)
    top_imports: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_imports.append(node.module)
    non_stdlib = [
        name for name in top_imports
        if name.split(".", 1)[0] not in sys.stdlib_module_names and name != "__future__"
    ]
    assert non_stdlib == [], f"unexpected top-level imports in code_index_warmup: {non_stdlib}"


def test_the_journal_does_not_stay_as_large_as_the_index(tmp_path, monkeypatch):
    from openprogram.state import code_index

    monkeypatch.setattr(code_index, "_JOURNAL_BYTES", 4096)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("\n".join(f"def function_{n}():\n    return {n}\n" for n in range(50)))
    index = code_index.RepoCodeIndex(repo, db_path=tmp_path / "index.sqlite")
    try:
        assert index.refresh()["reindexed"] == 1
        assert (tmp_path / "index.sqlite-wal").stat().st_size <= 4096
    finally:
        index.close()
