"""Seed-adopted installations keep a connected history with the official release line."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from openprogram.host._platform.runtime_layout import Layout
from openprogram.operations.self_update.control import undo
from openprogram.operations.self_update.official import replay
from openprogram.operations.self_update.versions import pointer as pointers
from openprogram.operations.self_update.versions import store as versions


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )
    return done.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@openprogram.invalid")


def _commit(repo: Path, filename: str, content: str, message: str, *, orphan: bool = False) -> str:
    if orphan:
        tree = _git(repo, "hash-object", "-w", "--stdin") if False else None
        del tree
        (repo / filename).write_text(content, encoding="utf-8")
        _git(repo, "add", filename)
        tree_sha = _git(repo, "write-tree")
        return _git(repo, "commit-tree", tree_sha, "-m", message)
    (repo / filename).write_text(content, encoding="utf-8")
    _git(repo, "add", filename)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_own_commits_bridges_disconnected_dmg_seed_commit(tmp_path):
    layout = Layout(tmp_path / "runtime")
    _init_repo(layout.repo)
    # Initial release chain: R0 -> R1 -> R2.
    (layout.repo / "app.py").write_text("v0\n", encoding="utf-8")
    _git(layout.repo, "add", "app.py")
    _git(layout.repo, "commit", "-m", "R0")
    r0 = _git(layout.repo, "rev-parse", "HEAD")

    (layout.repo / "app.py").write_text("v1\n", encoding="utf-8")
    _git(layout.repo, "add", "app.py")
    _git(layout.repo, "commit", "-m", "R1")
    r1 = _git(layout.repo, "rev-parse", "HEAD")

    (layout.repo / "app.py").write_text("v2\n", encoding="utf-8")
    _git(layout.repo, "add", "app.py")
    _git(layout.repo, "commit", "-m", "R2")
    r2 = _git(layout.repo, "rev-parse", "HEAD")
    _git(layout.repo, "update-ref", "refs/heads/release", r2)

    # Disconnected grafted DMG seed commit whose tree matches R1, mapped under refs/openprogram/official/<S>.
    tree_r1 = _git(layout.repo, "rev-parse", f"{r1}^{{tree}}")
    seed_commit = _git(layout.repo, "commit-tree", tree_r1, "-m", "Release v1.8.0")
    _git(layout.repo, "update-ref", f"refs/openprogram/official/{seed_commit}", r1)
    _git(layout.repo, "update-ref", "refs/heads/local", seed_commit)

    # Zero owner commits: should bridge without raising "no history in common".
    assert replay.own_commits(layout, r2) == []
    assert not replay._is_up_to_date(layout, r2)
    assert replay._is_up_to_date(layout, r1)
    assert replay._is_up_to_date(layout, r0)

    # One owner commit on top of the disconnected seed commit: preserved for replay.
    owner_tree_file = layout.repo / "custom.txt"
    _git(layout.repo, "checkout", "-B", "local", seed_commit)
    owner_tree_file.write_text("mine\n", encoding="utf-8")
    _git(layout.repo, "add", "custom.txt")
    _git(layout.repo, "commit", "-m", "Owner tweak")
    commits = replay.own_commits(layout, r2)
    assert [c.subject for c in commits] == ["Owner tweak"]


def test_reconcile_manual_move_keeps_seed_on_official_line(tmp_path):
    layout = Layout(tmp_path / "runtime")
    _init_repo(layout.repo)
    (layout.repo / "app.py").write_text("v1\n", encoding="utf-8")
    _git(layout.repo, "add", "app.py")
    _git(layout.repo, "commit", "-m", "Official 1.8.0")
    official_commit = _git(layout.repo, "rev-parse", "HEAD")
    _git(layout.repo, "update-ref", "refs/heads/release", official_commit)

    # Disconnected DMG seed commit stored in version.json, mapped via refs/openprogram/official/<seed>.
    tree = _git(layout.repo, "rev-parse", f"{official_commit}^{{tree}}")
    seed_commit = _git(layout.repo, "commit-tree", tree, "-m", "Release v1.8.0")
    _git(layout.repo, "update-ref", f"refs/openprogram/official/{seed_commit}", official_commit)
    _git(layout.repo, "update-ref", "refs/heads/local", official_commit)

    version_id = "20261204T112518Z-b0fdcbf202f3"
    vdir = layout.version(version_id)
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "version.json").write_text(json.dumps({
        "schema": 1,
        "id": version_id,
        "base": "py3.12-test",
        "commit": seed_commit,
    }), encoding="utf-8")
    pointers.create(layout, pointers.Pointer(
        generation=1,
        version=version_id,
        base="py3.12-test",
        last_good=version_id,
        last_good_base="py3.12-test",
        writer="shell",
    ))

    reconciled = undo.reconcile_manual_move(layout, version_id)
    assert reconciled is not None
    assert _git(layout.repo, "rev-parse", "refs/heads/local") == official_commit
    assert _git(layout.repo, "rev-parse", f"refs/openprogram/version/{version_id}") == official_commit
