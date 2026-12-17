"""Tests for openprogram.host.sandbox — system-level sandbox."""
from __future__ import annotations

import os
import asyncio
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading

import pytest

from openprogram.host import sandbox
from openprogram.state.sandbox import settings as sandbox_settings
from openprogram.state.sandbox.settings import DEFAULT_DENY_READ, MODE_AUTO, MODE_WORKSPACE_WRITE
from openprogram.host.sandbox import (
    SandboxPolicy,
    SandboxUnavailable,
    _bwrap_unavailable_reason,
    _bwrap_args,
    _glob_to_regex,
    _seatbelt_profile,
    _wsl_bwrap_args,
    child_env,
    is_available,
    policy_from_dict,
    policy_hash,
    policy_snapshot,
    policy_to_dict,
    resolve_policy,
    validate_read_path,
    validate_write_path,
    wrap_command,
)


@pytest.fixture
def cfg(monkeypatch):
    """A config the sandbox module reads, without touching the real one."""
    state: dict = {}
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: state)
    monkeypatch.setattr(
        sandbox, "_process_policy_override", sandbox._NO_PROCESS_POLICY,
    )
    return state


def on(cfg: dict, **extra) -> None:
    cfg["sandbox"] = {"mode": MODE_WORKSPACE_WRITE, **extra}


# --- policy resolution -----------------------------------------------------

def test_default_is_off_until_a_conversation_turns_it_on(cfg, monkeypatch):
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)
    assert resolve_policy() is not None
    assert sandbox.ui_state(None)["sandbox"] is True
    assert resolve_policy(session_enabled=False) is None
    assert sandbox.ui_state(False)["sandbox"] is False

    cfg["sandbox"] = {"mode": sandbox_settings.MODE_OFF}
    assert resolve_policy() is None
    assert sandbox.ui_state(None)["sandbox"] is False
    assert resolve_policy(session_enabled=True) is not None
    assert sandbox.ui_state(True)["sandbox"] is True


def test_auto_uses_an_available_backend(cfg, monkeypatch):
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)
    cfg["sandbox"] = {"mode": MODE_AUTO}
    assert resolve_policy() is not None


def test_auto_keeps_commands_usable_without_a_backend(cfg, monkeypatch):
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: "not installed")
    cfg["sandbox"] = {"mode": MODE_AUTO}
    assert resolve_policy() is None


def test_explicit_workspace_write_stays_enabled_without_a_backend(cfg, monkeypatch):
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: "not installed")
    cfg["sandbox"] = {"mode": MODE_WORKSPACE_WRITE}
    assert resolve_policy() is not None


def test_explicit_off_disables_sandbox(cfg):
    cfg["sandbox"] = {"mode": "danger-full-access"}
    assert resolve_policy() is None


def test_mode_on_resolves_a_policy(cfg):
    on(cfg)
    pol = resolve_policy()
    assert pol is not None
    assert pol.deny_read == DEFAULT_DENY_READ
    assert pol.network is False


def test_policy_json_roundtrip_keeps_hash_and_hard_floor(cfg):
    original = SandboxPolicy(
        writable_roots=("/workspace/extra",),
        deny_read=("/secret",),
        deny_write=(),
        network=True,
        pass_env=("CARGO_HOME",),
    )
    encoded = policy_to_dict(original)
    restored = policy_from_dict(encoded)
    assert policy_hash(restored) == policy_hash(policy_from_dict(encoded))
    assert restored.writable_roots == original.writable_roots
    assert restored.network is True


def test_unknown_mode_reads_as_off(cfg):
    cfg["sandbox"] = {"mode": "banana"}
    assert resolve_policy() is None


def test_an_emptied_deny_write_leaves_nothing_on_it(cfg):
    """No directory is written to the list behind the owner's back."""
    on(cfg, deny_write=[])
    pol = resolve_policy()
    assert not any(
        p.endswith(os.path.join("applications", "**")) for p in pol.deny_write
    )


def test_policy_resolves_in_a_fresh_thread(cfg):
    """The regression that made the web toggle a no-op: a bare thread
    starts with an empty Context, so anything carried on a ContextVar is
    lost. Config is not."""
    on(cfg)
    seen: list[bool] = []
    t = threading.Thread(target=lambda: seen.append(resolve_policy() is not None))
    t.start()
    t.join()
    assert seen == [True]


def test_installed_process_snapshot_survives_config_change_and_thread(
    cfg, monkeypatch,
):
    on(cfg, network=True, writable_roots=["/owner-extra"])
    snapshot = policy_snapshot()
    cfg["sandbox"]["mode"] = "danger-full-access"
    monkeypatch.setattr(
        sandbox, "_process_policy_override", sandbox._NO_PROCESS_POLICY,
    )
    sandbox.install_policy_snapshot(snapshot)

    seen = []
    thread = threading.Thread(target=lambda: seen.append(resolve_policy()))
    thread.start()
    thread.join()

    assert seen[0] is not None
    assert seen[0].network is True
    assert seen[0].writable_roots == ("/owner-extra",)


def test_write_path_uses_process_policy_roots(tmp_path, cfg, monkeypatch):
    work = tmp_path / "work"
    extra = tmp_path / "extra"
    outside = tmp_path / "outside"
    work.mkdir(); extra.mkdir(); outside.mkdir()
    monkeypatch.setattr(
        sandbox, "_process_policy_override", sandbox._NO_PROCESS_POLICY,
    )
    sandbox.install_policy_snapshot({
        "enabled": True,
        "policy": policy_to_dict(SandboxPolicy(
            writable_roots=(str(extra),),
            deny_read=(),
            deny_write=(str(extra / "blocked") + "/**",),
        )),
    })

    assert validate_write_path(work / "ok.txt", cwd=str(work)) is None
    assert validate_write_path(extra / "ok.txt", cwd=str(work)) is None
    assert validate_write_path(outside / "no.txt", cwd=str(work))
    assert validate_write_path(extra / "blocked" / "no.txt", cwd=str(work))


def test_write_tool_enforces_process_policy(tmp_path, cfg, monkeypatch):
    from openprogram.programs.tools.files.write import write

    work = tmp_path / "work"
    outside = tmp_path / "outside"
    work.mkdir(); outside.mkdir()
    monkeypatch.setattr(
        sandbox, "_process_policy_override", sandbox._NO_PROCESS_POLICY,
    )
    sandbox.install_policy_snapshot({
        "enabled": True,
        "policy": policy_to_dict(SandboxPolicy(deny_read=(), deny_write=())),
    })

    tool_result = asyncio.run(write.execute(
        "c", {"file_path": str(outside / "blocked.txt"), "content": "secret"},
        None, None,
    ))
    result = "".join(block.text for block in tool_result.content)

    assert result.startswith("[blocked by sandbox]")
    assert tool_result.details["denied"] is True
    assert not (outside / "blocked.txt").exists()


# --- in-process read enforcement -------------------------------------------

def _install_deny_read(monkeypatch, *patterns: str) -> None:
    monkeypatch.setattr(
        sandbox, "_process_policy_override", sandbox._NO_PROCESS_POLICY,
    )
    sandbox.install_policy_snapshot({
        "enabled": True,
        "policy": policy_to_dict(SandboxPolicy(
            deny_read=patterns, deny_write=(),
        )),
    })


def _tool_text(tool, args) -> str:
    result = asyncio.run(tool.execute("c", args, None, None))
    return "".join(block.text for block in result.content)


@pytest.fixture
def secrets(tmp_path):
    """A workspace holding one denied file and one allowed file."""
    work = tmp_path / "work"
    vault = tmp_path / "vault"
    work.mkdir(); vault.mkdir()
    (vault / "id_rsa").write_text("PRIVATE KEY", encoding="utf-8")
    (work / "ok.txt").write_text("PRIVATE KEY lookalike", encoding="utf-8")
    return work, vault


def test_read_path_allows_everything_without_policy(cfg, secrets):
    _work, vault = secrets
    cfg["sandbox"] = {"mode": "danger-full-access"}
    assert validate_read_path(vault / "id_rsa") is None


def test_read_path_denies_configured_glob(cfg, monkeypatch, secrets):
    work, vault = secrets
    _install_deny_read(monkeypatch, str(vault) + "/**")
    assert validate_read_path(vault / "id_rsa")
    assert validate_read_path(work / "ok.txt") is None


def test_read_tool_refuses_denied_path(cfg, monkeypatch, secrets):
    from openprogram.programs.tools.files.read import read

    work, vault = secrets
    _install_deny_read(monkeypatch, str(vault) + "/**")

    denied = _tool_text(read, {"file_path": str(vault / "id_rsa")})
    assert denied.startswith("[blocked by sandbox]")
    assert "PRIVATE KEY" not in denied

    allowed = _tool_text(read, {"file_path": str(work / "ok.txt")})
    assert "PRIVATE KEY lookalike" in allowed


def test_list_tool_hides_denied_entries(cfg, monkeypatch, secrets):
    from openprogram.programs.tools.files.list import list_dir

    _work, vault = secrets
    _install_deny_read(monkeypatch, str(vault / "id_rsa"))

    out = _tool_text(list_dir, {"path": str(vault)})
    assert "id_rsa" not in out


def test_list_tool_refuses_denied_directory(cfg, monkeypatch, secrets):
    from openprogram.programs.tools.files.list import list_dir

    _work, vault = secrets
    _install_deny_read(monkeypatch, str(vault) + "/**")

    out = _tool_text(list_dir, {"path": str(vault)})
    assert out.startswith("[blocked by sandbox]")


def test_glob_tool_drops_denied_matches(cfg, monkeypatch, tmp_path):
    from openprogram.programs.tools.files.glob import glob_tool

    root = tmp_path / "root"
    (root / "keys").mkdir(parents=True)
    (root / "keys" / "id_rsa").write_text("k", encoding="utf-8")
    (root / "app.py").write_text("x", encoding="utf-8")
    _install_deny_read(monkeypatch, str(root / "keys") + "/**")

    out = _tool_text(glob_tool, {"pattern": "**/*", "path": str(root)})
    assert "id_rsa" not in out
    assert "app.py" in out


def test_grep_tool_drops_denied_files(cfg, monkeypatch, tmp_path):
    from openprogram.programs.tools.files.grep import grep

    root = tmp_path / "root"
    (root / "keys").mkdir(parents=True)
    (root / "keys" / "id_rsa").write_text("NEEDLE", encoding="utf-8")
    (root / "app.py").write_text("NEEDLE", encoding="utf-8")
    _install_deny_read(monkeypatch, str(root / "keys") + "/**")

    for mode in ("files_with_matches", "content", "count"):
        out = _tool_text(grep, {
            "pattern": "NEEDLE", "path": str(root), "output_mode": mode,
        })
        assert "id_rsa" not in out, mode
        assert "app.py" in out, mode


def test_sandbox_module_does_not_import_function_registry():
    """A broken tool import must not be able to break policy construction."""
    import ast
    source = Path(__file__).resolve().parents[3] / "openprogram/host/sandbox/__init__.py"
    with open(source, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    imported = {
        node.module for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    } | {
        alias.name for node in ast.walk(tree)
        if isinstance(node, ast.Import) for alias in node.names
    }
    assert not any(name.startswith("openprogram.programs") for name in imported)


# --- glob translation ------------------------------------------------------

@pytest.mark.parametrize("pattern,expected", [
    ("/a/b", r"^/a/b$"),
    ("/a/b/**", r"^/a/b(/.*)?$"),
    ("**/.env", r"^(.*/)?\.env$"),
    ("/a/*.key", r"^/a/[^/]*\.key$"),
    ("/a/?.key", r"^/a/[^/]\.key$"),
    (".netrc", r"^(.*/)?\.netrc$"),
])
def test_glob_to_regex(pattern, expected):
    assert _glob_to_regex(pattern) == expected


def test_glob_regex_avoids_non_capturing_groups():
    """Seatbelt's regex engine silently fails to match `(?:...)`, which
    turns a deny rule into a no-op instead of an error."""
    for pattern in DEFAULT_DENY_READ + ("**/.env", "a/**/b"):
        assert "(?:" not in (_glob_to_regex(pattern) or "")


def test_glob_to_regex_expands_home():
    import re
    rx = _glob_to_regex("~/.ssh/**")
    target = os.path.realpath(os.path.expanduser("~/.ssh/id_rsa"))
    if os.sep == "\\":
        target = target.replace("\\", "/")
    assert re.match(rx, target)
    # Also verify the public policy check against the resolved path.
    assert sandbox.read_is_denied(
        os.path.realpath(os.path.expanduser("~/.ssh/id_rsa")),
        SandboxPolicy(deny_read=("~/.ssh/**",)),
    )


def test_glob_to_regex_matches_native_windows_separators(monkeypatch):
    monkeypatch.setattr(sandbox.os, "sep", "\\")
    rx = _glob_to_regex(r"C:\Users\owner\.ssh\**")
    assert rx is not None
    assert __import__("re").match(rx, r"C:/Users/owner/.ssh/id_rsa")


# --- macOS profile ---------------------------------------------------------

def test_seatbelt_profile_allows_the_working_directory():
    p = _seatbelt_profile("/my/project", SandboxPolicy(deny_read=(), deny_write=()))
    assert '(allow file-write* (subpath "/my/project"))' in p
    assert "(version 1)" in p
    assert "(deny default)" in p


def test_seatbelt_profile_does_not_restrict_exec():
    """Children inherit the profile, so an exec allowlist only breaks the
    toolchain — git, python3 and make all live behind /usr/bin shims."""
    p = _seatbelt_profile("/w", SandboxPolicy())
    assert "(allow process-exec)" in p
    assert '(allow process-exec (subpath "/bin")' not in p


def test_seatbelt_profile_grants_the_character_devices():
    p = _seatbelt_profile("/w", SandboxPolicy())
    for dev in ("/dev/null", "/dev/zero", "/dev/urandom"):
        assert f'(literal "{dev}") (vnode-type CHARACTER-DEVICE)' in p


def test_seatbelt_profile_limits_signals_to_the_sandbox():
    p = _seatbelt_profile("/w", SandboxPolicy())
    assert "(allow signal (target same-sandbox))" in p
    assert "(allow process-info* (target same-sandbox))" in p


def test_seatbelt_profile_limits_sysctl_and_mach_services():
    p = _seatbelt_profile("/w", SandboxPolicy())
    assert '(sysctl-name-prefix "hw.")' in p
    assert '(sysctl-name "kern.ostype")' in p
    assert "(allow sysctl-read)" not in p
    assert "mach-lookup" not in p


def test_seatbelt_profile_only_allows_the_current_tmpdir(monkeypatch):
    tmpdir = "/private/var/folders/example/T"
    monkeypatch.setenv("TMPDIR", tmpdir)
    p = _seatbelt_profile("/w", SandboxPolicy())
    expected = os.path.realpath(tmpdir).replace("\\", "\\\\")
    assert f'(allow file-write* (subpath "{expected}"))' in p
    assert '(allow file-write* (subpath "/private/var/folders"))' not in p


def test_seatbelt_deny_read_emits_both_rules():
    p = _seatbelt_profile("/w", SandboxPolicy(deny_read=("/secret/**",),
                                              deny_write=()))
    assert '(deny file-read* (regex #"^/secret(/.*)?$"))' in p
    # Without the unlink rule a denied path is still probeable by trying
    # to delete it.
    assert '(deny file-write-unlink (regex #"^/secret(/.*)?$"))' in p


def test_seatbelt_denies_come_after_the_allows():
    """SBPL takes the last matching rule, so a deny placed above the
    blanket read grant does nothing."""
    p = _seatbelt_profile("/w", SandboxPolicy(deny_read=("/secret/**",)))
    assert p.index('(allow file-read* (subpath "/"))') < p.index("(deny file-read*")


def test_seatbelt_network_off_by_default():
    assert "(allow network" not in _seatbelt_profile("/w", SandboxPolicy())
    assert "(allow network*)" in _seatbelt_profile("/w", SandboxPolicy(network=True))


def test_seatbelt_escapes_the_working_directory():
    """A path that closes the string and opens another rule used to widen
    the write scope; the payload has to end up inert inside one literal."""
    evil = '/tmp/proj") (subpath "/Users/Shared'
    p = _seatbelt_profile(evil, SandboxPolicy(deny_read=(), deny_write=()))
    assert '(subpath "/Users/Shared")' not in p
    assert p.count("(allow file-write* (subpath ") == 4  # cwd + the 3 temp roots


def test_seatbelt_extra_writable_roots():
    p = _seatbelt_profile("/w", SandboxPolicy(writable_roots=("/extra",),
                                              deny_read=(), deny_write=()))
    expected = os.path.realpath("/extra").replace("\\", "\\\\")
    assert f'(allow file-write* (subpath "{expected}"))' in p


# --- Linux arguments -------------------------------------------------------

def test_bwrap_mounts_tmpfs_before_binding_the_working_directory():
    """The other order lets `--tmpfs /tmp` cover a working directory under
    /tmp, and the workspace vanishes inside the sandbox."""
    args = _bwrap_args("echo hi", "/tmp/myproj",
                       SandboxPolicy(deny_read=(), deny_write=()))
    tmpfs = args.index("--tmpfs")
    bind = args.index("--bind")
    assert tmpfs < bind
    assert args[bind + 1] == args[bind + 2] == "/tmp/myproj"


def test_bwrap_isolates_the_pid_namespace():
    args = _bwrap_args("x", "/w", SandboxPolicy())
    for flag in ("--unshare-pid", "--new-session", "--die-with-parent",
                 "--cap-drop", "--unshare-net"):
        assert flag in args


def test_bwrap_network_flag_follows_the_policy():
    assert "--unshare-net" not in _bwrap_args("x", "/w",
                                              SandboxPolicy(network=True))


def test_bwrap_skips_deny_paths_that_do_not_exist(tmp_path):
    """The root is bound read-only, so bwrap cannot create a mount point
    for a missing path — it fails the whole invocation instead."""
    missing = str(tmp_path / "nope")
    args = _bwrap_args("x", "/w", SandboxPolicy(deny_read=(missing,),
                                                deny_write=()))
    assert missing not in args


def test_bwrap_masks_an_existing_deny_read_directory(tmp_path):
    secret = tmp_path / "secret"
    secret.mkdir()
    args = _bwrap_args("x", "/w", SandboxPolicy(deny_read=(str(secret) + "/**",),
                                                deny_write=()))
    i = args.index(str(secret))
    assert args[i - 1] == "--tmpfs"
    assert args[i - 3:i - 1] == ["--perms", "0000"]


def test_bwrap_masks_an_existing_deny_read_file(tmp_path):
    secret = tmp_path / "creds.json"
    secret.write_text("token")
    args = _bwrap_args("x", "/w", SandboxPolicy(deny_read=(str(secret),),
                                                deny_write=()))
    i = args.index(str(secret))
    assert args[i - 2:i] == ["--ro-bind", "/dev/null"]


def test_bwrap_ends_with_bash():
    args = _bwrap_args("echo hi", "/w", SandboxPolicy())
    assert args[-3:] == ["/bin/bash", "-c", "echo hi"]


def test_bwrap_availability_requires_working_namespaces(monkeypatch):
    class FailedProbe:
        returncode = 1
        stdout = ""
        stderr = "bwrap: No permissions to create new namespace"

    monkeypatch.setattr(sandbox.subprocess, "run", lambda *a, **kw: FailedProbe())
    reason = _bwrap_unavailable_reason("/test/bwrap-no-userns")
    assert reason is not None
    assert "cannot create the required namespaces" in reason


def test_wsl_bwrap_translates_windows_roots_without_acl_changes(
    monkeypatch, tmp_path,
):
    work = tmp_path / "work"
    secret = tmp_path / "secret"
    work.mkdir()
    secret.mkdir()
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
    args = _wsl_bwrap_args(
        "echo ok",
        str(work),
        SandboxPolicy(deny_read=(str(secret) + "/**",), deny_write=()),
    )

    assert args[:5] == [
        "wsl.exe", "--distribution", "Ubuntu", "--exec", "bwrap",
    ]
    assert "--unshare-pid" in args
    assert "--unshare-net" in args
    assert "--clearenv" in args
    assert "--chdir" in args
    assert args[-3:] == ["/bin/bash", "-c", "echo ok"]
    assert not any(value.lower() in {"icacls", "chmod", "takeown"} for value in args)


# --- child environment -----------------------------------------------------

def test_child_env_drops_credentials():
    env = child_env(SandboxPolicy(), {
        "PATH": "/bin", "HOME": "/h", "LC_ALL": "C",
        "OPENAI_API_KEY": "sk-secret", "GITHUB_TOKEN": "t",
        "SOME_NEW_PROVIDER_CREDENTIAL": "c",
    })
    assert env == {"PATH": "/bin", "HOME": "/h", "LC_ALL": "C"}


def test_child_env_passes_named_extras():
    env = child_env(SandboxPolicy(pass_env=("CARGO_HOME",)),
                    {"CARGO_HOME": "/c", "NOPE": "x"})
    assert env == {"CARGO_HOME": "/c"}


def test_child_env_refuses_a_credential_named_extra():
    """The escape hatch must not be able to hand a key to every command."""
    env = child_env(SandboxPolicy(pass_env=("MY_API_KEY", "AWS_SECRET")),
                    {"MY_API_KEY": "k", "AWS_SECRET": "s"})
    assert env == {}


# --- wrap_command ----------------------------------------------------------

def test_wrap_command_returns_a_list(monkeypatch):
    if sys.platform == "win32":
        monkeypatch.setattr(
            sandbox.platform_environment,
            "windows_wsl_sandbox_reason",
            lambda: None,
        )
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
    args, shell = wrap_command("ls", "/tmp/test")
    assert isinstance(args, list)
    assert shell is False
    assert args[-3:] == ["/bin/bash", "-c", "ls"]


def test_is_available_returns_bool():
    assert isinstance(is_available(), bool)


# --- the backend seam ------------------------------------------------------

def _assert_unsandboxed_environment(env):
    if sys.platform != "win32":
        assert env is None
        return
    # Native shell transport may add UTF-8 defaults and an internal command
    # value, but must not replace inheritance with the sandbox's filtered env.
    assert isinstance(env, dict)
    assert all(env.get(key) == value for key, value in os.environ.items()
               if key != "OPENPROGRAM_INTERNAL_SHELL_COMMAND")


def test_invocation_plain_when_off(cfg):
    from openprogram.host.backend.local import _invocation
    cfg["sandbox"] = {"mode": "danger-full-access"}
    args, shell, env, sandboxed = _invocation("echo hi", cwd="/tmp")
    _assert_unsandboxed_environment(env)
    assert sandboxed is False
    if sys.platform != "win32":
        from openprogram.host._platform.command_shell import host_shell
        assert (args, shell) == ([host_shell().path, "-c", "echo hi"], False)


def test_invocation_auto_runs_plain_when_backend_is_unavailable(
    cfg, monkeypatch,
):
    from openprogram.host.backend.local import _invocation

    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: "not installed")
    args, _shell, _env, sandboxed = _invocation("echo hi", cwd="/tmp")
    assert args
    assert sandboxed is False


def test_invocation_wraps_when_on(cfg):
    from openprogram.host.backend.local import _invocation
    on(cfg)
    if not is_available():
        pytest.skip("no sandbox backend on this machine")
    args, shell, env, sandboxed = _invocation("echo hi", cwd="/tmp")
    assert isinstance(args, list) and shell is False
    assert "OPENAI_API_KEY" not in env
    assert sandboxed is True


def test_invocation_refuses_when_unavailable(cfg, monkeypatch):
    from openprogram.host.backend.local import _invocation
    on(cfg)
    cfg["sandbox"]["unavailable_policy"] = "refuse"
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: "no tool here")
    with pytest.raises(SandboxUnavailable) as e:
        _invocation("echo hi", cwd="/tmp")
    assert "no tool here" in str(e.value)
    assert "sandbox.mode=danger-full-access" in str(e.value)


def test_invocation_warns_and_runs_when_configured_to(cfg, monkeypatch):
    from openprogram.host.backend.local import _invocation
    on(cfg)
    cfg["sandbox"]["unavailable_policy"] = "warn"
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: "no tool here")
    args, shell, env, sandboxed = _invocation("echo hi", cwd="/tmp")
    _assert_unsandboxed_environment(env)
    assert sandboxed is False


def test_run_reports_the_refusal_instead_of_raising(cfg, monkeypatch):
    from openprogram.host.backend.local import LocalBackend
    # Windows defaults to warn (its sandbox needs WSL2), so ask for the
    # refusal this test is about instead of relying on the POSIX default.
    on(cfg, unavailable_policy="refuse")
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: "no tool here")
    r = LocalBackend().run("echo hi", timeout=5, cwd=str(Path.cwd()))
    assert r.exit_code == 1
    assert "no tool here" in r.stderr
    assert r.sandbox_error == "unavailable"


@pytest.mark.parametrize(("returncode", "stderr", "sandbox_error", "sandbox_rule"), [
    (1, "bash: /outside/file: Operation not permitted", "denied", None),
    (1, "ordinary command failure", None, None),
    (1, "Abort trap: 6", "denied", "host_services"),
    (0, "sysmon request failed with error: sysmond service not found", None, None),
])
def test_run_structures_only_likely_sandbox_denials(
    cfg, monkeypatch, returncode, stderr, sandbox_error, sandbox_rule,
):
    from openprogram.host.backend.local import LocalBackend

    on(cfg)
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)
    if sys.platform == "win32":
        monkeypatch.setattr(
            sandbox.platform_environment,
            "windows_wsl_sandbox_reason",
            lambda: None,
        )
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
    class CompletedPopen:
        pid = 123
        stdout = None
        stderr = None

        def __init__(self):
            self.returncode = returncode

        def communicate(self, timeout=None):
            return "", stderr

    class Owner:
        def popen(self, *_a, **_kw):
            return CompletedPopen()

        def release(self):
            return None

        def terminate(self):
            return True

    monkeypatch.setattr("openprogram.host.backend.local.ProcessTreeOwner", Owner)
    result = LocalBackend().run("false", timeout=5, cwd="/tmp")
    assert result.sandbox_error == sandbox_error
    assert result.sandbox_rule == sandbox_rule


def test_escalated_policy_preserves_only_the_hard_floor(cfg):
    on(cfg, deny_read=["/secret"], network=False)
    with sandbox.escalated_policy():
        policy = resolve_policy()
    assert policy is not None
    assert policy.network is True
    assert policy.deny_read == ()
    assert "/" in policy.writable_roots
    assert not any(p.endswith(os.path.join("applications", "**"))
                   for p in policy.deny_write)


# --- config surface --------------------------------------------------------

def test_sandbox_settings_are_registered():
    from openprogram.state.settings import SETTINGS, _BY_KEY
    keys = {s.key for s in SETTINGS}
    assert {"sandbox.mode", "sandbox.deny_read", "sandbox.allow_read",
            "sandbox.deny_write",
            "sandbox.writable_roots", "sandbox.network",
            "sandbox.unavailable_policy", "sandbox.pass_env"} <= keys
    assert _BY_KEY["sandbox.mode"].default == sandbox_settings.MODE_AUTO


def test_deny_read_ships_loaded():
    """Both harnesses that inspired this ship the engine with an empty
    list. The memory writer is a network-free egress path, so ours does
    not."""
    from openprogram.state.settings import _BY_KEY
    assert "~/.ssh/**" in _BY_KEY["sandbox.deny_read"].default
    assert "~/.openprogram/auth/**" in _BY_KEY["sandbox.deny_read"].default


def test_mode_setting_rejects_an_unknown_value(monkeypatch):
    from openprogram.state import settings
    monkeypatch.setattr(settings.user_config, "update_config",
                        lambda mutator: None)
    assert "error" in settings.set_setting("sandbox.mode", "banana")


# --- end to end ------------------------------------------------------------

@pytest.mark.skipif(
    sys.platform != "darwin" or not os.path.exists("/usr/bin/sandbox-exec"),
    reason="macOS with sandbox-exec required",
)
class TestSeatbeltEndToEnd:
    def _run(self, cmd: str, cwd: str, policy: SandboxPolicy | None = None):
        args, _ = wrap_command(cmd, cwd, policy or SandboxPolicy())
        return subprocess.run(args, capture_output=True, text=True, timeout=20)

    def test_write_inside_cwd_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            r = self._run(f"echo ok > {td}/allowed.txt", td)
            assert r.returncode == 0
            assert os.path.exists(os.path.join(td, "allowed.txt"))

    def test_write_outside_cwd_denied(self):
        with tempfile.TemporaryDirectory() as td:
            # NOT the home directory: the policy allows writes under
            # /private/var/folders (and /tmp), which is exactly where a
            # temp HOME lands.
            target = "/Users/Shared/openprogram_sandbox_should_fail.txt"
            r = self._run(f"echo bad > {target}", td)
            assert r.returncode != 0
            assert not os.path.exists(target)

    @pytest.mark.slow
    def test_linked_worktree_commits_but_cannot_move_other_branches(self, tmp_path):
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        source = tmp_path / "source"
        source.mkdir()
        subprocess.run([*git, "init", "-q", "-b", "main", str(source)], check=True)
        (source / "a.txt").write_text("a\n")
        subprocess.run([*git, "-C", str(source), "add", "a.txt"], check=True)
        subprocess.run([*git, "-C", str(source), "commit", "-qm", "a"], check=True)
        worktree = tmp_path / "wt"
        subprocess.run([*git, "-C", str(source), "worktree", "add", "-q", "-b", "op/wt/x",
                        str(worktree)], check=True)
        main = subprocess.run([*git, "-C", str(source), "rev-parse", "main"], check=True,
                              capture_output=True, text=True).stdout.strip()
        commit = " ".join(git) + " commit -qam b"
        args, _ = wrap_command(f"echo b > a.txt && {commit} && git rev-parse HEAD",
                               str(worktree), SandboxPolicy(), private_tmp=True)
        result = subprocess.run(args, cwd=worktree, capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr
        branch = subprocess.run([*git, "-C", str(source), "rev-parse", "op/wt/x"], check=True,
                                capture_output=True, text=True).stdout.strip()
        assert result.stdout.strip() == branch != main
        (source / "c.txt").write_text("c\n")
        subprocess.run([*git, "-C", str(source), "add", "c.txt"], check=True)
        subprocess.run([*git, "-C", str(source), "commit", "-qm", "c"], check=True)
        main = subprocess.run([*git, "-C", str(source), "rev-parse", "main"], check=True,
                              capture_output=True, text=True).stdout.strip()
        args, _ = wrap_command(" ".join(git) + " rebase main", str(worktree), SandboxPolicy(),
                               private_tmp=True)
        rebase = subprocess.run(args, cwd=worktree, capture_output=True, text=True, timeout=20)
        assert rebase.returncode == 0, rebase.stderr
        # Finishing a rebase deletes its pseudo-refs, which takes packed-refs.lock.
        assert "packed-refs.lock" not in rebase.stderr
        assert not (source / ".git/worktrees/wt/CHERRY_PICK_HEAD").exists()
        branch = subprocess.run([*git, "-C", str(source), "rev-parse", "op/wt/x"], check=True,
                                capture_output=True, text=True).stdout.strip()
        args, _ = wrap_command(f"git update-ref refs/heads/main {branch}", str(worktree),
                               SandboxPolicy(), private_tmp=True)
        assert subprocess.run(args, cwd=worktree, capture_output=True, text=True,
                              timeout=20).returncode != 0
        assert subprocess.run([*git, "-C", str(source), "rev-parse", "main"], check=True,
                              capture_output=True, text=True).stdout.strip() == main

    def test_dev_null_redirect_works(self):
        with tempfile.TemporaryDirectory() as td:
            r = self._run("ls /nonexistent 2>/dev/null; echo done", td)
            assert "done" in r.stdout
            assert "Operation not permitted" not in r.stderr

    def test_git_and_python_run(self):
        with tempfile.TemporaryDirectory() as td:
            r = self._run("git --version && python3 -V", td)
            assert r.returncode == 0, r.stderr

    def test_deny_read_blocks_a_real_file(self):
        with tempfile.TemporaryDirectory() as td:
            secret = os.path.join(td, "secret.key")
            with open(secret, "w") as f:
                f.write("PRIVATE")
            r = self._run(f"cat {secret}", td,
                          SandboxPolicy(deny_read=(secret,), deny_write=()))
            assert "PRIVATE" not in r.stdout
            assert "Operation not permitted" in r.stderr

    def test_deny_read_glob_blocks_dotenv(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, ".env"), "w") as f:
                f.write("SECRET=leak")
            r = self._run(f"cat {td}/.env", td,
                          SandboxPolicy(deny_read=("**/.env",), deny_write=()))
            assert "leak" not in r.stdout

    def test_injected_working_directory_does_not_widen_the_scope(self):
        with tempfile.TemporaryDirectory() as td:
            evil = os.path.join(td, 'proj") (subpath "/Users/Shared')
            os.makedirs(evil)
            target = "/Users/Shared/openprogram_sandbox_injected.txt"
            r = self._run(f"echo pwned > {target}", evil)
            assert r.returncode != 0
            assert not os.path.exists(target)

    def test_escalated_policy_allows_launchservices_and_pgrep(self):
        with tempfile.TemporaryDirectory() as td:
            with sandbox.escalated_policy():
                escalated = sandbox.resolve_policy()
            r = self._run("open -Ra Calculator && pgrep -f launchd >/dev/null && echo OK", td, escalated)
            assert r.returncode == 0, r.stderr
            assert "OK" in r.stdout

    def test_escalated_policy_allows_cocoa_nspanel(self):
        if not shutil.which("swiftc"):
            pytest.skip("swiftc required for Cocoa NSPanel check")
        swift_src = (
            "import Cocoa\n"
            "let app = NSApplication.shared\n"
            "app.setActivationPolicy(.prohibited)\n"
            "let panel = NSPanel(\n"
            "    contentRect: NSRect(x: 0, y: 0, width: 100, height: 100),\n"
            "    styleMask: [.titled],\n"
            "    backing: .buffered,\n"
            "    defer: false\n"
            ")\n"
            'print("PANEL_WINDOW_NUMBER=\\(panel.windowNumber)")\n'
        )
        with tempfile.TemporaryDirectory() as td:
            src_path = os.path.join(td, "panel.swift")
            bin_path = os.path.join(td, "panel")
            with open(src_path, "w", encoding="utf-8") as handle:
                handle.write(swift_src)
            subprocess.run(["swiftc", src_path, "-o", bin_path], check=True, timeout=60)

            blocked = self._run(shlex.quote(bin_path), td, SandboxPolicy())
            assert blocked.returncode == 0, blocked.stderr
            assert "PANEL_WINDOW_NUMBER=0" in blocked.stdout

            with sandbox.escalated_policy():
                escalated = sandbox.resolve_policy()
            allowed = self._run(shlex.quote(bin_path), td, escalated)
            assert allowed.returncode == 0, allowed.stderr
            prefix = "PANEL_WINDOW_NUMBER="
            line = next(l for l in allowed.stdout.splitlines() if l.startswith(prefix))
            assert int(line[len(prefix):]) > 0


def test_process_info_same_sandbox_by_default_host_wide_when_escalated():
    """默认 profile 只允许查看同沙箱进程；escalated_policy 放开主机
    进程信息（ps/lsof 可用），signal 始终限制在同沙箱内。"""
    default_policy = SandboxPolicy()
    assert default_policy.host_services is False
    default_profile = _seatbelt_profile("/w", default_policy)
    assert "(allow process-info* (target same-sandbox))" in default_profile
    assert "(allow mach-lookup)" not in default_profile

    with sandbox.escalated_policy():
        escalated = sandbox.resolve_policy()
    assert escalated.host_process_info is True
    assert escalated.host_services is True
    escalated_profile = _seatbelt_profile("/w", escalated)
    assert "(allow process-info*)\n" in escalated_profile + "\n"
    assert "(allow process-info* (target same-sandbox))" not in escalated_profile
    assert "(allow signal (target same-sandbox))" in escalated_profile
    assert "(allow mach-lookup)" in escalated_profile
    assert "(allow iokit-open)" in escalated_profile
    assert "(allow lsopen)" in escalated_profile

    # Linux 等价物：默认 --unshare-pid 隐藏主机进程，escalated 不再隐藏。
    assert "--unshare-pid" in _bwrap_args("true", "/w", SandboxPolicy())
    assert "--unshare-pid" not in _bwrap_args("true", "/w", escalated)


def test_private_authoring_tmp_does_not_grant_host_tmp_writes():
    profile = _seatbelt_profile("/workspace", SandboxPolicy(), private_tmp=True)
    assert '(allow file-write* (subpath "/workspace"))' in profile
    assert '(allow file-write* (subpath "/tmp"))' not in profile
    assert '(allow file-write* (subpath "/private/tmp"))' not in profile


def test_authoring_readonly_code_mount_precedes_writes_and_denials(tmp_path):
    code = tmp_path / "code"
    work = tmp_path / "workspace"
    source = work / "snapshot"
    code.mkdir()
    source.mkdir(parents=True)
    args = _bwrap_args("python", str(work), SandboxPolicy(deny_read=(), deny_write=(str(source),)), read_only_roots=(str(code),))
    code_mount = args.index(str(code))
    work_mount = args.index(str(work))
    source_mount = args.index(str(source))
    assert code_mount < work_mount < source_mount
    assert args[code_mount - 1] == "--ro-bind"
    assert args[source_mount - 1] == "--ro-bind"
