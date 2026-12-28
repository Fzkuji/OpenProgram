"""Regression tests for Batch 2 fixes: harnesses, remote backends, self-update, worker."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace


def test_codex_permission_settings_defaults_to_bypass(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.codex.engine import permission_settings
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    default = permission_settings(None)
    assert default["approvalPolicy"] == "never"
    assert default["sandbox"] == "danger-full-access"

    auto = permission_settings("auto")
    assert auto["approvalPolicy"] == "on-request"
    assert auto["sandbox"] == "workspace-write"
    assert auto["approvalsReviewer"] == "auto_review"

    unknown = permission_settings("not-a-real-mode")
    assert unknown["sandbox"] == "workspace-write"
    assert permission_settings("bypass")["sandbox"] == "danger-full-access"


def test_turn_engine_skips_harnesses_for_tools_override_or_no_head(monkeypatch):
    from openprogram.runtime import harnesses

    called = []
    monkeypatch.setattr(harnesses, "engine_for", lambda p: called.append(p) or object())
    monkeypatch.setattr(harnesses, "turn_provider", lambda _r: "codex-harness")

    assert harnesses.turn_engine(SimpleNamespace(tools_override=["read"], advance_head=True)) is None
    assert harnesses.turn_engine(SimpleNamespace(tools_override={"read"}, advance_head=True)) is None
    assert harnesses.turn_engine(SimpleNamespace(tools_override=None, advance_head=False)) is None
    assert harnesses.turn_engine(SimpleNamespace(tools_override={"inherit": True, "web_search": True}, advance_head=True)) is not None
    assert harnesses.turn_engine({"tools_override": None, "advance_head": True}) is not None
    assert called == ["codex-harness", "codex-harness"]


def test_turn_engine_runs_a_beside_helper_only_where_its_thread_is_kept_apart(monkeypatch):
    """A helper the ``agent`` tool started runs beside its caller's branch (``advance_head=False``).
    It reaches a harness only where the engine keeps the helper's thread under a key of its own,
    so it can neither resume nor overwrite the thread the conversation is on."""
    from openprogram.runtime import harnesses

    class _Apart:
        keeps_helper_threads_apart = True

    class _Shared:
        pass

    apart, shared = _Apart(), _Shared()
    monkeypatch.setattr(harnesses, "turn_provider", lambda r: r.model_override)
    monkeypatch.setattr(harnesses, "engine_for",
                        lambda p: apart if p == "antigravity-harness" else shared)

    def beside(provider, source="agent_spawn", tools_override=None):
        return SimpleNamespace(tools_override=tools_override, advance_head=False,
                               source=source, model_override=provider)

    assert harnesses.turn_engine(beside("antigravity-harness")) is apart
    assert harnesses.runs_in_harness(beside("antigravity-harness")) is True
    # An engine that keeps its thread per branch would have the helper take the live one.
    assert harnesses.turn_engine(beside("codex-harness")) is None
    assert harnesses.runs_in_harness(beside("codex-harness")) is False
    # An always-on check-in and a scheduled run stay native on every engine.
    for source in ("web", "scheduler"):
        assert harnesses.turn_engine(beside("antigravity-harness", source=source)) is None
    # So does a helper whose tools are restricted.
    assert harnesses.turn_engine(beside("antigravity-harness", tools_override=["read"])) is None


def test_antigravity_declares_that_a_helpers_thread_is_kept_apart():
    from openprogram.runtime.harnesses.antigravity.engine import AntigravityEngine

    assert AntigravityEngine.keeps_helper_threads_apart is True


def test_ssh_tilde_quoting_and_docker_windows_paths():
    from openprogram.host.backend.docker import _container_path
    from openprogram.host.backend.ssh import SshBackend

    backend = SshBackend(target="user@host")
    cmd = backend._remote_command("ls", cwd="~/my project")
    assert cmd.startswith("cd ~/'my project' && ")
    assert backend._remote_command("ls", cwd="~").startswith("cd ~ && ")

    assert _container_path(r"C:\Users\me\proj") == "/mnt/c/Users/me/proj"
    assert _container_path("/Users/me/proj") == "/Users/me/proj"


def test_remote_fs_write_bytes_relative_path_and_unique_temp():
    from openprogram.host.machines.remote import RemoteFS

    commands = []
    fs = RemoteFS.__new__(RemoteFS)
    fs.machine = SimpleNamespace(id="m1", name="m1")
    fs.backend = None
    fs._run = lambda command, data=b"", timeout=60.0: (commands.append(command), (0, b"", b""))[1]

    fs.write_bytes("foo.txt", b"hello")
    assert "mkdir -p" not in commands[0]
    assert ".openprogram-tmp-" in commands[0]
    assert "mv -f -- foo.txt.openprogram-tmp-" in commands[0]

    fs.write_bytes("sub/bar.txt", b"hello")
    assert "; mkdir -p -- sub && " in commands[1] and "cat > sub/bar.txt.openprogram-tmp-" in commands[1]


def test_peer_trust_env_for_tailnet_vs_local():
    from openprogram.host.machines.peer import _trust_env

    assert _trust_env("https://my-machine.tailnet.ts.net") is True
    assert _trust_env("http://127.0.0.1:18100") is False
    assert _trust_env("http://192.168.1.20:18100") is False
    assert _trust_env("http://10.0.0.5:18100") is False
    assert _trust_env("http://localhost:18100") is False


def test_github_release_accepts_four_part_versions(monkeypatch):
    from openprogram.operations.self_update.github_release import availability, github

    assert github._VERSION_TAG.fullmatch("v1.7.1.2")
    assert github._RELEASE_PAGE.search("https://github.com/Fzkuji/OpenProgram/releases/tag/v1.7.1.2")

    calls = []
    monkeypatch.setattr(github, "_curl_release_bytes", lambda url, **_kw: calls.append(url) or None)
    assert github.release_manifest("1.7.1.2") is None
    assert len(calls) == 1 and "v1.7.1.2/release-manifest.json" in calls[0]

    monkeypatch.setattr(
        availability,
        "_read",
        lambda: {"latest_version": "1.7.1.2", "checked_at": 123.0},
    )
    info = availability.view("1.7.1")
    assert info["latestVersion"] == "1.7.1.2"
    assert info["updateAvailable"] is True


def test_starting_worker_pid_uses_non_claiming_probe(monkeypatch):
    from openprogram.host.worker import lock as lock_mod
    from openprogram.operations.worker import lifecycle

    claims = []

    class _FakeLock:
        def try_acquire(self, *, claim: bool = True):
            claims.append(claim)
            return True

        def release(self):
            pass

    monkeypatch.setattr(lock_mod, "WorkerLock", _FakeLock)
    assert lifecycle._starting_worker_pid(timeout=0.05) is None
    assert claims == [False]
