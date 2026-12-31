"""Offline unit tests for live_harness staging and live_tests runner invariants."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.testing import live_tests
from tests.support import live_harness


def _write_profile(root: Path, name: str, *, secret: str = "sk-test-123") -> Path:
    profile_dir = root / name
    (profile_dir / "auth").mkdir(parents=True, exist_ok=True)
    (profile_dir / "agents").mkdir(parents=True, exist_ok=True)
    (profile_dir / "sessions" / "sess-1").mkdir(parents=True, exist_ok=True)
    (profile_dir / "auth" / "accounts.json").write_text(
        json.dumps({"deepseek": [{"token": secret, "data": {"refresh_token": "rt-1"}}]}),
        encoding="utf-8",
    )
    (profile_dir / "auth" / "accounts.json.lock").write_text("locked", encoding="utf-8")
    (profile_dir / "sessions" / "sess-1" / "history.jsonl").write_text("private", encoding="utf-8")
    (profile_dir / "memory.db").write_text("private", encoding="utf-8")
    (profile_dir / "config.json").write_text(
        json.dumps({
            "providers": {"deepseek": {"enabled": True}},
            "last_used_model": "deepseek/deepseek-flash",
            "secret_local_only": "must-not-be-copied",
            "webui_token": "must-not-be-copied",
        }),
        encoding="utf-8",
    )
    return profile_dir


def test_resolve_host_profile_dir_respects_env_and_defaults_to_the_usual_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".openprogram").mkdir(parents=True)
    (fake_home / ".openprogram-dev").mkdir(parents=True)
    monkeypatch.setattr(live_harness, "host_home", lambda: fake_home)

    monkeypatch.delenv("OPENPROGRAM_LIVE_PROFILE", raising=False)
    assert live_harness.resolve_host_profile_dir() == fake_home / ".openprogram"

    monkeypatch.setenv("OPENPROGRAM_LIVE_PROFILE", "default")
    assert live_harness.resolve_host_profile_dir() == fake_home / ".openprogram"

    monkeypatch.setenv("OPENPROGRAM_LIVE_PROFILE", "dev")
    assert live_harness.resolve_host_profile_dir() == fake_home / ".openprogram-dev"

    monkeypatch.setenv("OPENPROGRAM_LIVE_PROFILE", "missing")
    assert live_harness.resolve_host_profile_dir() is None


def test_stage_live_state_copies_auth_and_safe_config_without_sessions_or_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    src_profile = _write_profile(fake_home, ".openprogram-dev", secret="sk-live-abc")
    before_auth = (src_profile / "auth" / "accounts.json").read_text(encoding="utf-8")
    monkeypatch.setattr(live_harness, "host_home", lambda: fake_home)

    env = live_harness.stage_live_state(tmp_path / "run", monkeypatch, profile="dev")
    try:
        assert env.source_profile_dir == src_profile
        # The copy cannot renew a sign-in, which would end the one it was copied from.
        assert json.loads((env.state_dir / "auth" / "accounts.json").read_text(encoding="utf-8")) == {
            "deepseek": [{"token": "sk-live-abc", "data": {"refresh_token": ""}}]}
        assert not (env.state_dir / "auth" / "accounts.json.lock").exists()
        assert not (env.state_dir / "sessions").exists()
        assert not (env.state_dir / "memory.db").exists()

        staged_cfg = json.loads((env.state_dir / "config.json").read_text(encoding="utf-8"))
        assert staged_cfg == {
            "providers": {"deepseek": {"enabled": True}},
            "last_used_model": "deepseek/deepseek-flash",
        }

        # Mutating staged state never writes back to source profile.
        (env.state_dir / "auth" / "accounts.json").write_text("mutated", encoding="utf-8")
        assert (src_profile / "auth" / "accounts.json").read_text(encoding="utf-8") == before_auth
    finally:
        env.close()


def test_live_tests_runner_fails_when_zero_tests_pass_or_exit_code_5(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live_tests.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=5))
    assert live_tests.main(["--suite", "core"]) == 1

    def _run_all_skipped(cmd, **_kwargs):
        junit_arg = next(arg for arg in cmd if str(arg).startswith("--junitxml="))
        xml_path = Path(junit_arg.split("=", 1)[1])
        xml_path.write_text(
            '<testsuites><testsuite tests="2" skipped="2" failures="0" errors="0" /></testsuites>',
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(live_tests.subprocess, "run", _run_all_skipped)
    assert live_tests.main(["--suite", "core"]) == 1

    def _run_with_pass(cmd, **_kwargs):
        junit_arg = next(arg for arg in cmd if str(arg).startswith("--junitxml="))
        xml_path = Path(junit_arg.split("=", 1)[1])
        xml_path.write_text(
            '<testsuites><testsuite tests="3" skipped="1" failures="0" errors="0" /></testsuites>',
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(live_tests.subprocess, "run", _run_with_pass)
    assert live_tests.main(["--suite", "core"]) == 0
