"""allow_read: narrower wins; hard floor cannot be opened."""
from __future__ import annotations

import os
from types import SimpleNamespace

from openprogram.host.sandbox import (
    SANDBOX_DENIAL_GUIDANCE,
    SandboxPolicy,
    _bwrap_args,
    _seatbelt_profile,
    is_hard_floor_read,
    match_deny_read,
    named_denial_text,
    read_is_denied,
)


def test_narrower_allow_reopens_inside_wider_deny(tmp_path):
    denied = tmp_path / "vault"
    allowed = denied / "ok.txt"
    denied.mkdir()
    allowed.write_text("x")
    policy = SandboxPolicy(
        deny_read=(str(denied) + "/**",),
        allow_read=(str(allowed),),
        deny_write=(),
    )
    assert read_is_denied(str(denied / "secret"), policy)
    assert not read_is_denied(str(allowed), policy)


def test_equally_specific_deny_beats_allow(tmp_path):
    secret = tmp_path / "secret.env"
    secret.write_text("x")
    path = str(secret)
    policy = SandboxPolicy(
        deny_read=(path,),
        allow_read=(path,),
        deny_write=(),
    )
    assert read_is_denied(path, policy)


def test_hard_floor_ignores_allow_read():
    from openprogram.state.paths import get_state_dir
    auth = str(get_state_dir() / "auth" / "default.json")
    policy = SandboxPolicy(
        deny_read=(str(get_state_dir() / "auth") + "/**",),
        allow_read=(auth,),
        deny_write=(),
    )
    assert is_hard_floor_read(auth)
    assert read_is_denied(os.path.realpath(auth), policy)


def test_seatbelt_allow_follows_deny(tmp_path):
    allowed = tmp_path / "vault" / "ok.txt"
    allowed.parent.mkdir()
    allowed.write_text("x")
    profile = _seatbelt_profile("/w", SandboxPolicy(
        deny_read=(str(allowed.parent) + "/**",),
        allow_read=(str(allowed),),
        deny_write=(),
    ))
    deny_at = profile.index("(deny file-read*")
    escaped = os.path.realpath(allowed).replace("\\", "\\\\")
    allow_at = profile.index(f'(allow file-read* (subpath "{escaped}")')
    assert deny_at < allow_at


def test_bwrap_keeps_deny_mount_when_allow_is_equally_specific(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    args = _bwrap_args("x", "/w", SandboxPolicy(
        deny_read=(str(vault) + "/**",),
        allow_read=(str(vault),),
        deny_write=(),
    ))
    assert str(vault) in args


def test_bwrap_rebinds_narrower_allow_file(tmp_path):
    vault = tmp_path / "vault"
    allowed = vault / "ok.txt"
    vault.mkdir()
    allowed.write_text("x")
    args = _bwrap_args("x", "/w", SandboxPolicy(
        deny_read=(str(vault) + "/**",),
        allow_read=(str(allowed),),
        deny_write=(),
    ))
    i = args.index(str(vault))
    assert args[i - 1] == "--tmpfs"
    binds = [
        (args[n + 1], args[n + 2])
        for n, item in enumerate(args) if item == "--ro-bind"
    ]
    assert (str(allowed), str(allowed)) in binds


def test_named_denial_matches_command_path(tmp_path):
    secret = tmp_path / ".env"
    secret.write_text("k=v")
    policy = SandboxPolicy(deny_read=("**/.env",), deny_write=())
    hit = match_deny_read(f"cat {secret}\nOperation not permitted", policy)
    assert hit is not None
    path, rule = hit
    assert path == str(secret.resolve())
    assert rule == "**/.env"
    text = named_denial_text(path, rule)
    assert path in text and "**/.env" in text
    assert SANDBOX_DENIAL_GUIDANCE in text
    assert match_deny_read("false\nordinary failure", policy) is None


def test_validate_read_path_honors_narrower_allow(tmp_path, monkeypatch):
    from openprogram.host import sandbox
    from openprogram.host.sandbox import policy_to_dict, validate_read_path

    vault = tmp_path / "vault"
    allowed = vault / "ok.txt"
    vault.mkdir()
    allowed.write_text("x")
    monkeypatch.setattr(
        sandbox, "_process_policy_override", sandbox._NO_PROCESS_POLICY,
    )
    sandbox.install_policy_snapshot({
        "enabled": True,
        "policy": policy_to_dict(SandboxPolicy(
            deny_read=(str(vault) + "/**",),
            allow_read=(str(allowed),),
            deny_write=(),
        )),
    })
    assert validate_read_path(vault / "secret")
    assert validate_read_path(allowed) is None


def test_system_prompt_forbids_relocating_secrets():
    from openprogram.runtime.context.prompt_assembly.components import build_system_prompt
    out = build_system_prompt({"id": "main", "name": "bot"})
    assert "never move or copy secrets" in out.lower()


def test_local_backend_attaches_matched_path_and_rule(monkeypatch):
    from openprogram.host import sandbox
    from openprogram.host.backend.local import LocalBackend

    secret = os.path.expanduser("~/.ssh/id_ed25519")
    monkeypatch.setattr(
        sandbox, "_process_policy_override", sandbox._NO_PROCESS_POLICY,
    )
    monkeypatch.setattr(
        "openprogram.state.user.config.read_config",
        lambda: {"sandbox": {"mode": "workspace-write"}},
    )
    monkeypatch.setattr("openprogram.host.sandbox.unavailable_reason", lambda: None)
    if os.name == "nt":
        monkeypatch.setattr(sandbox.platform_environment, "windows_wsl_sandbox_reason", lambda: None)
        monkeypatch.setattr(
            sandbox.platform_environment,
            "windows_wsl_exec_prefix",
            lambda: ["wsl.exe", "--distribution", "Ubuntu", "--exec"],
        )
        monkeypatch.setattr(
            sandbox.platform_environment,
            "windows_path_to_wsl",
            lambda path: "/mnt/c/" + str(path).replace("\\", "/").replace(":", ""),
        )
    completed = SimpleNamespace(
        pid=123,
        returncode=1,
        stdout=None,
        stderr=None,
        communicate=lambda timeout=None: (
            "",
            f"cat: {secret}: Operation not permitted",
        ),
    )
    class Owner:
        def popen(self, *_a, **_kw):
            return completed

        def release(self):
            return None

        def terminate(self):
            return True

    monkeypatch.setattr("openprogram.host.backend.local.ProcessTreeOwner", Owner)
    result = LocalBackend().run(f"cat {secret}", timeout=5, cwd="/tmp")
    assert result.sandbox_error == "denied"
    assert result.sandbox_rule == "~/.ssh/**"
    assert result.sandbox_path


def test_network_failure_reads_as_a_sandbox_denial_only_without_network():
    from openprogram.host.sandbox import SandboxPolicy, is_network_denial, network_denial_text

    err = "fatal: unable to access 'https://github.com/x.git/': Could not resolve host: github.com\n"
    assert is_network_denial(128, "", err, sandboxed=True, policy=SandboxPolicy(network=False))
    assert not is_network_denial(128, "", err, sandboxed=True, policy=SandboxPolicy(network=True))
    assert not is_network_denial(128, "", err, sandboxed=False, policy=SandboxPolicy())
    assert "require_escalated" in network_denial_text()


def test_an_escalated_policy_lets_bash_start_anywhere(tmp_path, monkeypatch):
    from openprogram.host.sandbox import escalated_policy, validate_write_path

    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {"sandbox": {"mode": "workspace-write"}})
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert validate_write_path(outside, cwd=str(workspace))
    with escalated_policy():
        assert validate_write_path(outside, cwd=str(workspace)) is None


def test_the_credential_carry_over_backup_is_under_the_hard_floor():
    from openprogram.models.auth.carry_over import BACKUP_DIR
    from openprogram.models.auth.store import default_root
    backup = default_root() / "auth" / BACKUP_DIR / "openai" / "default.json"
    assert is_hard_floor_read(str(backup))


def test_macos_host_service_failure_reads_as_sandbox_denial_only_without_host_services(monkeypatch):
    from openprogram.host import sandbox
    from openprogram.host.sandbox import (
        SandboxPolicy,
        host_service_denial_text,
        is_host_service_denial,
        is_sandbox_denial,
    )

    samples = [
        (1, "Error received in message reply handler: Connection invalid"),
        (1, 'NSOSStatusErrorDomain Code=-10827 "kLSNoExecutableErr: The executable is missing"'),
        (1, "Unable to find application named 'Calculator'"),
        (1, "sysmond service not found"),
        # 1. ggml_metal SIGABRT
        (134, "ggml_metal_init: failed to initialize Metal; libggml-metal"),
        # 2. meetingzh-abort-trap
        (1, "Abort trap: 6\n"),
        # 3. whisper-abort-devnull (stderr redirected to /dev/null, no ggml_metal)
        (134, "bash: line 1: 12345 Abort trap: 6           /opt/homebrew/bin/whisper-cli -m m.bin a.wav"),
    ]
    default_policy = SandboxPolicy(host_services=False)
    escalated = SandboxPolicy(host_services=True)
    for code, err in samples:
        assert is_host_service_denial(code, "", err, sandboxed=True, policy=default_policy)
        assert not is_host_service_denial(code, "", err, sandboxed=True, policy=escalated)
        assert not is_host_service_denial(code, "", err, sandboxed=False, policy=default_policy)

    # 4. tkinter-sigabrt-empty: bare SIGABRT under macOS Seatbelt
    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_kw: default_policy)
    with monkeypatch.context() as mp:
        mp.setattr(sandbox.sys, "platform", "darwin")
        for sigabrt_code in (134, -6):
            assert is_host_service_denial(sigabrt_code, "", "", sandboxed=True, policy=default_policy)
            assert is_sandbox_denial(sigabrt_code, "", "", sandboxed=True)
            assert not is_host_service_denial(sigabrt_code, "", "", sandboxed=True, policy=escalated)
            assert not is_host_service_denial(sigabrt_code, "", "", sandboxed=False, policy=default_policy)

    with monkeypatch.context() as mp:
        mp.setattr(sandbox.sys, "platform", "linux")
        assert not is_host_service_denial(134, "", "", sandboxed=True, policy=default_policy)

    assert is_sandbox_denial(1, "", "sysmond service not found", sandboxed=True)
    assert "require_escalated" in host_service_denial_text()


def test_macos_compound_exit0_host_service_denials_and_bash_session_result(monkeypatch):
    from openprogram.host import sandbox
    from openprogram.host.sandbox import (
        SandboxPolicy,
        host_service_denial_text,
        is_host_service_denial,
        is_sandbox_denial,
    )
    from openprogram.programs.tools.files.bash.bash import session_result
    from openprogram.programs.tools.files.bash.session import Reply, sandbox_denial

    compound_cases = [
        (
            "osacompile -o /tmp/a.app /tmp/a.scp; echo COMPILE:0; open /tmp/a.app || true",
            'COMPILE:0\nThe application cannot be opened for an unexpected reason, '
            'error=Error Domain=NSOSStatusErrorDomain Code=-10827 "kLSNoExecutableErr: The executable is missing"',
        ),
        (
            "open -Ra Calculator || true",
            "Unable to find application named 'Calculator'\n"
            "2026-12-16 open[123:456] Connection Invalid error for service com.apple.hiservices-xpcservice.",
        ),
        (
            "ps -ef; pgrep -f Zoom || echo no proc",
            "/bin/ps: Operation not permitted\n"
            "sysmon request failed with error: sysmond service not found\nno proc",
        ),
    ]
    default_policy = SandboxPolicy(host_services=False)
    escalated = SandboxPolicy(host_services=True)
    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_kw: default_policy)

    for cmd, output in compound_cases:
        # Strict exit-0 gating by default; only allow_zero_exit=True matches.
        assert not is_host_service_denial(0, output, "", sandboxed=True, policy=default_policy)
        assert not is_sandbox_denial(0, output, "", sandboxed=True)
        assert is_host_service_denial(
            0, output, "", sandboxed=True, policy=default_policy, allow_zero_exit=True,
        )
        assert not is_host_service_denial(
            0, output, "", sandboxed=True, policy=escalated, allow_zero_exit=True,
        )

        reply = Reply(
            record={
                "id": "proc-1",
                "status": "exited",
                "exit_code": 0,
                "sandboxed": True,
                "command": cmd,
            },
            output=output,
            wall_time=0.1,
        )
        assert sandbox_denial(reply) == host_service_denial_text()
        result = session_result(reply)
        assert result.is_error is False
        assert host_service_denial_text() in result.content[0].text
        assert result.details["sandbox"]["kind"] == "denied"
        assert result.details["sandbox"]["rule"] == "host_services"

    # Ambiguous or generic strings at exit_code=0 must NOT trigger zero-exit guidance.
    for benign_zero in (
        "Unable to find application named 'NonExistent'",
        "Connection invalid",
        "Abort trap: 6",
        "Operation not permitted",
        "",
    ):
        assert not is_host_service_denial(
            0, benign_zero, "", sandboxed=True, policy=default_policy, allow_zero_exit=True,
        )
        reply = Reply(
            record={
                "id": "proc-2",
                "status": "exited",
                "exit_code": 0,
                "sandboxed": True,
                "command": "echo ok",
            },
            output=benign_zero,
            wall_time=0.1,
        )
        assert sandbox_denial(reply) == ""
        result = session_result(reply)
        assert result.is_error is False
        assert "sandbox" not in result.details
