"""Unit tests for ``openprogram.state.worktree.include_sync.sync_include_files``.

Covers the ``.worktreeinclude`` contract: gitignore-style pattern
matching (glob / dir / comments / blanks) via ``git ls-files
--exclude-from``, untracked-only, no-clobber, per-file failure
isolation, and the zero-manifest no-op.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.state.worktree.include_sync import sync_include_files


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
    (path / "tracked.txt").write_text("hello\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)


@pytest.fixture
def repo(tmp_path):
    src = tmp_path / "src"
    _init_repo(src)
    return src


@pytest.fixture
def dst(tmp_path):
    d = tmp_path / "wt"
    d.mkdir()
    return d


def test_no_manifest_is_noop(repo, dst):
    result = sync_include_files(str(repo), str(dst))
    assert not result.attempted
    assert result.copied == []
    assert result.failed == []


def test_basic_copy(repo, dst):
    (repo / ".worktreeinclude").write_text(".env\n")
    (repo / ".env").write_text("SECRET=1\n")

    result = sync_include_files(str(repo), str(dst))

    assert result.copied == [".env"]
    assert (dst / ".env").read_text() == "SECRET=1\n"


def test_glob_pattern(repo, dst):
    (repo / ".worktreeinclude").write_text("*.local.json\n")
    (repo / "a.local.json").write_text("{}")
    (repo / "b.local.json").write_text("{}")
    (repo / "c.json").write_text("{}")  # should not match

    result = sync_include_files(str(repo), str(dst))

    assert sorted(result.copied) == ["a.local.json", "b.local.json"]
    assert not (dst / "c.json").exists()


def test_directory_pattern(repo, dst):
    (repo / ".worktreeinclude").write_text("certs/\n")
    certs = repo / "certs"
    certs.mkdir()
    (certs / "a.pem").write_text("A")
    (certs / "b.pem").write_text("B")

    result = sync_include_files(str(repo), str(dst))

    assert sorted(result.copied) == ["certs/a.pem", "certs/b.pem"]
    assert (dst / "certs" / "a.pem").read_text() == "A"


def test_comments_and_blank_lines_ignored(repo, dst):
    (repo / ".worktreeinclude").write_text(
        "# local secrets\n\n.env\n\n# trailing comment\n"
    )
    (repo / ".env").write_text("X")

    result = sync_include_files(str(repo), str(dst))

    assert result.copied == [".env"]


def test_does_not_overwrite_existing_destination(repo, dst):
    (repo / ".worktreeinclude").write_text(".env\n")
    (repo / ".env").write_text("SOURCE")
    (dst / ".env").write_text("ALREADY-THERE")

    result = sync_include_files(str(repo), str(dst))

    assert result.copied == []
    assert result.skipped_existing == [".env"]
    assert (dst / ".env").read_text() == "ALREADY-THERE"


def test_tracked_files_are_never_copied(repo, dst):
    # tracked.txt is committed in the fixture; even if a pattern would
    # match it, it must never come back from `git ls-files --others`.
    (repo / ".worktreeinclude").write_text("*.txt\n")

    result = sync_include_files(str(repo), str(dst))

    assert result.copied == []
    assert not (dst / "tracked.txt").exists()


def test_source_repo_not_a_git_repo_reports_failure_without_raising(tmp_path, dst):
    # A directory that has a .worktreeinclude but isn't a git repo at
    # all (e.g. corrupted / mid-teardown) — `git ls-files` fails;
    # that's recorded as a failure rather than raising.
    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()
    (not_a_repo / ".worktreeinclude").write_text(".env\n")
    (not_a_repo / ".env").write_text("X")

    result = sync_include_files(str(not_a_repo), str(dst))

    assert result.copied == []
    assert result.failed
    assert result.failed[0][0] == ".worktreeinclude"


def test_single_file_failure_does_not_abort_the_rest(repo, dst, monkeypatch):
    (repo / ".worktreeinclude").write_text("*.env\n")
    (repo / "a.env").write_text("A")
    (repo / "b.env").write_text("B")

    # Make the destination directory for "a.env" unwritable-by-mkdir:
    # simplest deterministic failure is to pre-create a *file* where a
    # subdirectory would need to go, forcing the second copy's parent
    # mkdir to fail while the sibling copy still succeeds.
    blocker_repo = repo / "blocked"
    blocker_repo.mkdir()
    (blocker_repo / "a.env").write_text("A")
    (repo / ".worktreeinclude").write_text("*.env\nblocked/*.env\n")
    # Put a plain file at dst/blocked so dst/blocked/a.env's parent
    # mkdir raises NotADirectoryError.
    (dst / "blocked").write_text("i am a file, not a dir")

    result = sync_include_files(str(repo), str(dst))

    assert "a.env" in result.copied
    assert "b.env" in result.copied
    assert any(p == "blocked/a.env" for p, _reason in result.failed)


def test_symlinks_are_copied_as_links(repo, dst):
    (repo / ".worktreeinclude").write_text("link.env\n")
    (repo / "link.env").symlink_to("tracked.txt")

    result = sync_include_files(str(repo), str(dst))

    assert result.copied == ["link.env"]
    copied = dst / "link.env"
    assert copied.is_symlink()
    assert os.readlink(copied) == "tracked.txt"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows filesystems do not expose POSIX executable mode bits",
)
def test_permissions_preserved(repo, dst):
    (repo / ".worktreeinclude").write_text("script.sh\n")
    script = repo / "script.sh"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o755)

    result = sync_include_files(str(repo), str(dst))

    assert result.copied == ["script.sh"]
    assert (dst / "script.sh").stat().st_mode & 0o777 == 0o755


def test_a_directory_link_is_made_as_a_directory_link(repo, dst, monkeypatch):
    # Windows creates a file link unless told otherwise, and a file link that
    # points at a directory cannot be opened.
    from openprogram.state.worktree import include_sync
    (repo / "shared").mkdir()
    (repo / "shared" / "cert.pem").write_text("x", encoding="utf-8")
    (repo / "certs.local").symlink_to("shared", target_is_directory=True)
    (repo / "one.local").symlink_to("tracked.txt")
    (repo / ".worktreeinclude").write_text("certs.local\none.local\n", encoding="utf-8")
    made: dict[str, bool] = {}
    real_symlink = include_sync.os.symlink

    def symlink(target, link, target_is_directory=False, **kwargs):
        made[Path(link).name] = target_is_directory
        return real_symlink(target, link, target_is_directory=target_is_directory, **kwargs)

    monkeypatch.setattr(include_sync.os, "symlink", symlink)
    result = include_sync.sync_include_files(str(repo), str(dst))
    assert not result.failed
    assert made == {"certs.local": True, "one.local": False}


def test_prunes_node_modules_venv_and_target_by_default(repo, dst, monkeypatch):
    from openprogram.state.worktree import include_sync

    (repo / ".worktreeinclude").write_text(".env\n**/*.local.json\n", encoding="utf-8")
    (repo / ".env").write_text("ROOT=1\n", encoding="utf-8")
    (repo / "packages" / "web").mkdir(parents=True)
    (repo / "packages" / "web" / ".env").write_text("WEB=1\n", encoding="utf-8")
    (repo / "packages" / "web" / "dev.local.json").write_text("{}", encoding="utf-8")

    # Heavy artifact directories must be pruned rather than walked.
    for heavy in ("node_modules/pkg", ".venv/lib", "target/debug", "dist/assets"):
        p = repo / heavy
        p.mkdir(parents=True)
        (p / ".env").write_text("NOPE=1\n", encoding="utf-8")
        (p / "ignored.local.json").write_text("{}", encoding="utf-8")

    visited_dirs: list[str] = []
    real_walk = include_sync.os.walk

    def spy_walk(top, *args, **kwargs):
        for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
            visited_dirs.append(os.path.relpath(dirpath, top).replace(os.sep, "/"))
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(include_sync.os, "walk", spy_walk)
    result = include_sync.sync_include_files(str(repo), str(dst))

    assert not result.failed
    assert sorted(result.copied) == [".env", "packages/web/.env", "packages/web/dev.local.json"]
    for heavy in ("node_modules", ".venv", "target", "dist"):
        assert not any(v == heavy or v.startswith(f"{heavy}/") for v in visited_dirs), visited_dirs
        assert not (dst / heavy).exists()


def test_explicitly_named_heavy_dir_is_included_while_git_stays_pruned(repo, dst):
    (repo / ".worktreeinclude").write_text(
        "node_modules/.cache/\ndist/manifest.json\n.git/config\n",
        encoding="utf-8",
    )
    (repo / "node_modules" / ".cache").mkdir(parents=True)
    (repo / "node_modules" / ".cache" / "state.bin").write_text("cached", encoding="utf-8")
    (repo / "node_modules" / "lodash").mkdir(parents=True)
    (repo / "node_modules" / "lodash" / "index.js").write_text("nope", encoding="utf-8")
    (repo / "dist").mkdir()
    (repo / "dist" / "manifest.json").write_text('{"ok":true}', encoding="utf-8")
    (repo / "dist" / "other.js").write_text("nope", encoding="utf-8")

    result = sync_include_files(str(repo), str(dst))

    assert not result.failed
    assert sorted(result.copied) == ["dist/manifest.json", "node_modules/.cache/state.bin"]
    assert not (dst / "node_modules" / "lodash").exists()
    assert not (dst / ".git").exists()


def test_double_star_glob_patterns(repo, dst):
    (repo / ".worktreeinclude").write_text(
        "**/*.env\nconfig/**/*.local.json\nsecrets/**\n**/certs/\n",
        encoding="utf-8",
    )
    # **/*.env matches root (0 dirs) and nested dirs
    (repo / "root.env").write_text("R", encoding="utf-8")
    (repo / "a" / "b").mkdir(parents=True)
    (repo / "a" / "b" / "nested.env").write_text("N", encoding="utf-8")
    # config/**/*.local.json matches 0 and multiple intermediate dirs, skips outside config/
    (repo / "config" / "deep" / "sub").mkdir(parents=True)
    (repo / "config" / "top.local.json").write_text("1", encoding="utf-8")
    (repo / "config" / "deep" / "sub" / "bot.local.json").write_text("2", encoding="utf-8")
    (repo / "other").mkdir()
    (repo / "other" / "skip.local.json").write_text("3", encoding="utf-8")
    # secrets/** matches nested files
    (repo / "secrets" / "keys").mkdir(parents=True)
    (repo / "secrets" / "keys" / "api.key").write_text("K", encoding="utf-8")
    # **/certs/ matches directory at any depth
    (repo / "svc" / "certs").mkdir(parents=True)
    (repo / "svc" / "certs" / "tls.pem").write_text("P", encoding="utf-8")

    result = sync_include_files(str(repo), str(dst))

    assert not result.failed
    assert sorted(result.copied) == [
        "a/b/nested.env",
        "config/deep/sub/bot.local.json",
        "config/top.local.json",
        "root.env",
        "secrets/keys/api.key",
        "svc/certs/tls.pem",
    ]
    assert not (dst / "other" / "skip.local.json").exists()


def test_directory_junction_is_not_traversed_and_ls_files_batches_by_chars_with_safe_opts(
    repo, dst, monkeypatch,
):
    from openprogram.state.files import git_long_paths
    from openprogram.state.worktree import include_sync

    # 1. Windows NTFS junctions (is_directory_link=True while os.path.islink=False)
    #    must not be descended into.
    (repo / "junction_dir").mkdir()
    (repo / "junction_dir" / ".env").write_text("SECRET=inside\n", encoding="utf-8")
    (repo / ".env").write_text("ROOT=1\n", encoding="utf-8")
    (repo / ".worktreeinclude").write_text(".env\n", encoding="utf-8")

    real_is_dir_link = include_sync.is_directory_link
    monkeypatch.setattr(
        include_sync,
        "is_directory_link",
        lambda p: Path(p).name == "junction_dir" or real_is_dir_link(p),
    )

    # 2. _batch_paths enforces max_chars (Windows 32k CreateProcess cap).
    long_paths = [f"dir/{'x' * 120}_{i}.env" for i in range(250)]
    batches = include_sync._batch_paths(long_paths, max_items=500, max_chars=20_000)
    assert len(batches) >= 2
    assert all(sum(len(p) + 1 for p in batch) <= 20_000 for batch in batches)
    assert [p for batch in batches for p in batch] == long_paths

    # 3. _filter_out_tracked passes LONG_PATH_OPTIONS, stdin=DEVNULL, GIT_OPTIONAL_LOCKS=0.
    captured: list[tuple[list[str], dict]] = []
    real_run = include_sync.run_with_deadline

    def spy_run(args, **kwargs):
        captured.append((list(args), dict(kwargs)))
        # Strip synthetic core.longpaths option only if running on POSIX with fake LONG_PATH_OPTIONS.
        return real_run(args, **kwargs)

    monkeypatch.setattr(include_sync, "run_with_deadline", spy_run)
    monkeypatch.setattr(git_long_paths, "LONG_PATH_OPTIONS", ("-c", "core.longpaths=true"))

    result = include_sync.sync_include_files(str(repo), str(dst))
    assert not result.failed
    assert result.copied == [".env"]
    assert not (dst / "junction_dir").exists()
    assert len(captured) == 1
    cmd, kwargs = captured[0]
    assert cmd[:5] == ["git", "-c", "core.longpaths=true", "--literal-pathspecs", "ls-files"]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["env"]["GIT_OPTIONAL_LOCKS"] == "0"
