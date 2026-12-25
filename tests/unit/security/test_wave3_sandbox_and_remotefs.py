"""Wave 3D unit tests: bwrap/WSL wildcard deny_read expansion, Docker hardening, and 1-RTT RemoteFS."""
from __future__ import annotations

import sys
import types

from openprogram.host._platform import environment
from openprogram.host.backend.docker import DockerBackend
from openprogram.host.machines.remote import MAX_READ_BYTES, RemoteFS
from openprogram.host.sandbox import SandboxPolicy, _bwrap_args, _wsl_bwrap_args
from openprogram.programs.tools.files import _remote


def test_bwrap_and_wsl_expand_wildcard_deny_read_and_respect_allow_read(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET=1", encoding="utf-8")
    nested_dir = tmp_path / "sub"
    nested_dir.mkdir()
    pem_secret = nested_dir / "key.pem"
    pem_secret.write_text("PRIVATE", encoding="utf-8")
    pem_allowed = nested_dir / "public.pem"
    pem_allowed.write_text("PUBLIC", encoding="utf-8")

    policy = SandboxPolicy(
        writable_roots=(str(tmp_path),),
        deny_read=("**/.env", "**/*.pem"),
        allow_read=(str(pem_allowed),),
    )
    args = _bwrap_args("echo hi", str(tmp_path), policy)
    assert args[args.index(str(env_file)) - 1] == "/dev/null"
    assert str(pem_secret) in args
    assert args[args.index(str(pem_secret)) - 1] == "/dev/null"
    # Narrower allow_read keeps public.pem readable rather than bound to /dev/null
    for i in range(len(args) - 2):
        if args[i : i + 2] == ["--ro-bind", "/dev/null"]:
            assert args[i + 2] != str(pem_allowed)

    # WSL bwrap preserves WSL-native POSIX deny paths and translates Windows/test paths cleanly
    monkeypatch.setattr(environment, "windows_wsl_exec_prefix", lambda: ["wsl.exe", "-d", "Ubuntu", "--exec"])
    monkeypatch.setattr(
        environment,
        "windows_path_to_wsl",
        lambda p: p if str(p).startswith("/") else "/mnt/c" + str(p).replace("\\", "/"),
    )
    monkeypatch.setattr(sys, "platform", "win32")
    wsl_policy = SandboxPolicy(
        writable_roots=(str(tmp_path),),
        deny_read=("**/.env", "/root/.ssh", "/etc/secret.key"),
    )
    wsl_args = _wsl_bwrap_args("echo hi", str(tmp_path), wsl_policy)
    # Directory-style WSL path uses 0000 tmpfs (avoids ENOTDIR on /dev/null bind), file uses /dev/null
    assert any(
        wsl_args[i : i + 4] == ["--perms", "0000", "--tmpfs", "/root/.ssh"]
        for i in range(len(wsl_args) - 3)
    )
    assert any(
        wsl_args[i : i + 3] == ["--ro-bind-try", "/dev/null", "/etc/secret.key"]
        for i in range(len(wsl_args) - 2)
    )
    assert any("/.env" in tok for tok in wsl_args)
    assert environment.fast_windows_drive_to_wsl(r"D:\Projects\app") == "/mnt/d/Projects/app"

    # /**/.env must not walk "/" and symlinked .env -> /outside must still be masked
    from openprogram.host.sandbox import _expand_deny_read_globs

    outside = tmp_path / "outside.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")
    proj_sym = tmp_path / "symproj"
    proj_sym.mkdir()
    (proj_sym / ".env").symlink_to(outside)
    sym_policy = SandboxPolicy(writable_roots=(str(proj_sym),), deny_read=("/**/.env",))
    expanded_sym = _expand_deny_read_globs(sym_policy, str(proj_sym))
    assert str(proj_sym / ".env") in expanded_sym or any(
        p.endswith("/.env") for p in expanded_sym
    )
    assert all(not p.startswith("/usr") for p in _expand_deny_read_globs(sym_policy, "/"))


def test_docker_backend_hardens_containers_and_preserves_oneshot_contract(monkeypatch):
    from openprogram.host.backend import docker

    # Default one-shot _argv contract preserved for backwards compatibility
    assert DockerBackend("alpine:3")._argv("ls") == ["docker", "run", "--rm", "-i", "alpine:3", "sh", "-c", "ls"]
    # Opt-in hardened one-shot includes capability/privilege/PID limits & optional --network none
    hard = DockerBackend("alpine:3", network=False, hardened=True)._argv("ls")
    assert "--cap-drop" in hard and "ALL" in hard
    assert "--security-opt" in hard and "no-new-privileges:true" in hard
    assert "--pids-limit" in hard and "--network" in hard and "none" in hard

    # Persistent conversation containers always include hardening flags
    calls = []
    monkeypatch.setattr(docker, "_ready", {})
    monkeypatch.setattr(
        docker.subprocess,
        "run",
        lambda argv, **_kw: (
            calls.append(argv),
            types.SimpleNamespace(returncode=1 if argv[1] == "inspect" else 0, stdout="", stderr=""),
        )[1],
    )
    d = DockerBackend("alpine:3", container="openprogram-sec-s1", network=False)
    assert d._ensure_container() is None
    run_argv = next(argv for argv in calls if argv[1] == "run")
    assert "--cap-drop" in run_argv and "no-new-privileges:true" in run_argv and "--network" in run_argv


def test_remotefs_single_rtt_read_apply_patch_and_glob(monkeypatch):
    class _Backend:
        def __init__(self, handler):
            self.calls: list[str] = []
            self.handler = handler

        def run_bytes(self, command, data=None, timeout=60.0):
            self.calls.append(command)
            return self.handler(command, data)

    class _Machine:
        id = "m1"
        remote_files = True
        method = "ssh"
        is_local = False
        connection = None

        def __init__(self, backend):
            self._backend = backend

    monkeypatch.setattr("openprogram.host.backend.backend_for", lambda m: m._backend)

    # read_bytes takes 1 RTT for file, not-found, directory, and size limit
    b_ok = _Backend(lambda _cmd, _d: (0, b"hello", b""))
    fs_ok = RemoteFS(_Machine(b_ok))
    assert fs_ok.read_bytes("/tmp/a.txt") == b"hello"
    assert len(b_ok.calls) == 1

    b_nf = _Backend(lambda _cmd, _d: (22, b"", b""))
    try:
        RemoteFS(_Machine(b_nf)).read_bytes("/tmp/missing")
        assert False, "expected FileNotFoundError"
    except FileNotFoundError:
        pass
    assert len(b_nf.calls) == 1

    b_dir = _Backend(lambda _cmd, _d: (21, b"", b""))
    try:
        RemoteFS(_Machine(b_dir)).read_bytes("/tmp/dir")
        assert False, "expected IsADirectoryError"
    except IsADirectoryError:
        pass

    b_big = _Backend(lambda _cmd, _d: (24, b"", f"{MAX_READ_BYTES + 5}\n".encode()))
    try:
        RemoteFS(_Machine(b_big)).read_bytes("/tmp/huge")
        assert False, "expected OSError"
    except OSError:
        pass

    # glob takes 1 RTT total (directory check + find combined)
    b_glob = _Backend(lambda _cmd, _d: (0, b"100.0\t7\t./a.py\n", b""))
    out = _remote.glob(RemoteFS(_Machine(b_glob)), "*.py", "/proj")
    assert "/proj/a.py" in out
    assert len(b_glob.calls) == 1

    # apply_patch does NOT issue a separate stat before read_bytes
    b_patch = _Backend(lambda cmd, _d: (22, b"", b"") if "cat -- /proj/new.txt" in cmd else (0, b"", b""))
    monkeypatch_mod = sys.modules["openprogram.programs.tools.files._remote"]
    assert hasattr(monkeypatch_mod, "apply_patch")
    res = _remote.apply_patch(RemoteFS(_Machine(b_patch)), [("add", "/proj/new.txt", ["+hi"])])
    assert "Added m1:/proj/new.txt" in res
    assert len(b_patch.calls) == 2  # 1 read_bytes + 1 write_bytes (no separate stat!)

    # RemoteFS.read_bytes preserves wc exit code without masking behind pipe to tr
    assert "wc -c < /tmp/a.txt) || exit 23" in b_ok.calls[0]
    assert DockerBackend("alpine:3", network=True).mount_key != DockerBackend("alpine:3", network=False).mount_key
    assert DockerBackend("alpine:3", hardened=True).mount_key != DockerBackend("alpine:3", hardened=False).mount_key
