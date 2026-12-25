"""Unit tests for Wave 8C: Docker resource quotas, container reaping, worktree GC, and IdleResourceReaper."""
from __future__ import annotations

import time
from types import SimpleNamespace

from openprogram.host.backend.docker import (
    DockerBackend,
    _last_used,
    _ready,
    _ready_lock,
    reap_idle_containers,
)
from openprogram.operations.worker.idle_reaper import (
    IdleResourceReaper,
    start_idle_reaper,
    stop_idle_reaper,
)
from openprogram.state.worktree import store as wt_store
from openprogram.state.worktree.manager import WorktreeManager
from openprogram.state.worktree.types import Worktree, WorktreeStatus


def test_docker_backend_resource_quotas_and_reap_idle_containers():
    backend = DockerBackend(
        "ubuntu:24.04",
        memory_mb=2048,
        cpus=1.5,
        read_only=True,
        tmpfs_mb=256,
        network=False,
        hardened=True,
    )
    argv = backend._argv("echo ok")
    assert "--memory" in argv and "2048m" in argv
    assert "--cpus" in argv and "1.5" in argv
    assert "--read-only" in argv
    assert "--tmpfs" in argv and "/tmp:rw,noexec,nosuid,size=256m" in argv
    assert "--network" in argv and "none" in argv

    # Also test conversation container creation passes resource flags & reap_idle_containers cleans old ones.
    calls: list[list[str]] = []

    def _fake_runner(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "ps"]:
            stdout = "cid-old\top-sess-old\t2024-01-01T00:00:00Z\ncid-fresh\top-sess-fresh\t2099-01-01T00:00:00Z\n"
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with _ready_lock:
        _ready["op-sess-old"] = "k"
        _last_used["op-sess-old"] = 100.0
        _last_used["op-sess-fresh"] = 995.0

    try:
        reaped = reap_idle_containers(idle_seconds=60.0, now=1000.0, runner=_fake_runner)
        assert reaped == ["op-sess-old"]
        assert calls[1] == ["docker", "rm", "-f", "cid-old"]
        assert "op-sess-old" not in _ready
    finally:
        with _ready_lock:
            _ready.clear()
            _last_used.clear()


def test_gc_abandoned_worktrees_and_idle_resource_reaper(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    repo_dir = tmp_path / "repo"
    wt_dir = tmp_path / "wt_old"
    repo_dir.mkdir()
    wt_dir.mkdir()

    now = time.time()
    old_wt = Worktree(
        id="wt-stale-1",
        source_repo=str(repo_dir),
        worktree_path=str(wt_dir),
        branch_name="wt/stale",
        base_ref="HEAD",
        status=WorktreeStatus.ACTIVE,
        created_at=now - 10_000.0,
    )
    fresh_wt = Worktree(
        id="wt-fresh-2",
        source_repo=str(repo_dir),
        worktree_path=str(tmp_path / "wt_fresh"),
        branch_name="wt/fresh",
        base_ref="HEAD",
        status=WorktreeStatus.ACTIVE,
        created_at=now,
    )
    wt_store.save_worktree(old_wt)
    wt_store.save_worktree(fresh_wt)
    # Force older mtime on wt_dir so directory mtime doesn't mask created_at.
    import os
    os.utime(wt_dir, (now - 10_000.0, now - 10_000.0))

    mgr = WorktreeManager()
    monkeypatch.setattr("openprogram.state.worktree.manager._run_git", lambda *_a, **_k: (0, "", ""))

    async def _fake_mcp(_idle):
        return ["mcp-a"]

    reaper = IdleResourceReaper(
        interval_s=10.0,
        lsp_idle_seconds=60.0,
        mcp_idle_seconds=60.0,
        docker_idle_seconds=60.0,
        worktree_max_age_seconds=3600.0,
        lsp_reaper=lambda _idle: [("py", "/repo"), ("ts", "/repo")],
        mcp_reaper=_fake_mcp,
        docker_reaper=lambda *, idle_seconds: ["c-stale"],
        worktree_reaper=lambda *, max_age_seconds: mgr.gc_abandoned_worktrees(max_age_seconds=max_age_seconds, now=now),
    )
    report = reaper.run_once()
    assert report.errors == ()
    assert report.lsp_closed == 2
    assert report.mcp_disconnected == 1
    assert report.containers_reaped == 1
    assert report.worktrees_reclaimed == 1
    assert wt_store.load_worktree("wt-stale-1").status == WorktreeStatus.DISCARDED
    assert wt_store.load_worktree("wt-fresh-2").status == WorktreeStatus.ACTIVE

    # Lifecycle start/stop cleanly starts & joins background thread.
    r = start_idle_reaper(interval_s=3600.0)
    assert r._thread is not None and r._thread.is_alive()
    stop_idle_reaper(timeout_s=1.0)


def test_idle_mcp_servers_are_stopped_after_half_an_hour_unless_turned_off():
    """Their tools stay listed and the next request starts them again."""
    asked = []
    others = dict(
        lsp_reaper=lambda _idle: [], mcp_reaper=lambda idle: asked.append(idle) or ["jobs"],
        docker_reaper=lambda *, idle_seconds: [], worktree_reaper=lambda *, max_age_seconds: [],
        retention_reaper=lambda: None, approval_escalator=lambda: None,
        mcp_token_refresher=lambda: None, sandbox_reaper=lambda: None,
    )
    assert IdleResourceReaper(**others).run_once().mcp_disconnected == 1
    assert IdleResourceReaper(mcp_idle_seconds=None, **others).run_once().mcp_disconnected == 0
    assert asked == [1800.0]
