"""Native OS sandbox isolation backends: Linux Landlock (ABI v1–v5) and Windows Job Object.

Used automatically when stronger container/namespace wrappers (Linux ``bwrap``
without unprivileged userns, or Windows without WSL2) are unavailable so
OpenProgram's default ``auto`` sandbox enforces real kernel boundaries out of
the box without breaking developer workflows.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import errno
import functools
import json
import logging
import os
import platform
import signal
import subprocess
import sys
from typing import Any

if sys.platform != "win32":
    import resource
else:  # pragma: no cover - Windows runtime guard
    resource = None  # type: ignore[assignment]

_log = logging.getLogger(__name__)

# Landlock ABI rule types
_LANDLOCK_RULE_PATH_BENEATH = 1
_LANDLOCK_RULE_NET_PORT = 2

_PROXY_ENV_KEYS = frozenset({
    "http_proxy", "HTTP_PROXY",
    "https_proxy", "HTTPS_PROXY",
    "all_proxy", "ALL_PROXY",
    "ws_proxy", "WS_PROXY",
    "wss_proxy", "WSS_PROXY",
    "no_proxy", "NO_PROXY",
})


@dataclass(frozen=True)
class SandboxResourceQuotas:
    """Kernel resource limits enforced on sandboxed child processes."""

    max_memory_bytes: int | None = None
    max_cpu_seconds: int | None = None
    max_processes: int | None = None
    max_file_size_bytes: int | None = None


def _parse_pos_int_env(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def parse_resource_quotas(policy: Any | None = None) -> SandboxResourceQuotas:
    """Resolve optional memory/CPU/process/fsize kernel quotas from policy or environment."""
    mem_mb = getattr(policy, "max_memory_mb", None) if policy is not None else None
    if mem_mb is None:
        mem_mb = _parse_pos_int_env("OPENPROGRAM_SANDBOX_MAX_MEMORY_MB")
    cpu_s = getattr(policy, "max_cpu_seconds", None) if policy is not None else None
    if cpu_s is None:
        cpu_s = _parse_pos_int_env("OPENPROGRAM_SANDBOX_MAX_CPU_S")
    nproc = getattr(policy, "max_processes", None) if policy is not None else None
    if nproc is None:
        nproc = _parse_pos_int_env("OPENPROGRAM_SANDBOX_MAX_NPROC")
    fsize_mb = getattr(policy, "max_file_size_mb", None) if policy is not None else None
    if fsize_mb is None:
        fsize_mb = _parse_pos_int_env("OPENPROGRAM_SANDBOX_MAX_FSIZE_MB")

    return SandboxResourceQuotas(
        max_memory_bytes=(int(mem_mb) * 1024 * 1024) if mem_mb and int(mem_mb) > 0 else None,
        max_cpu_seconds=int(cpu_s) if cpu_s and int(cpu_s) > 0 else None,
        max_processes=max(1, int(nproc)) if nproc and int(nproc) > 0 else None,
        max_file_size_bytes=(int(fsize_mb) * 1024 * 1024) if fsize_mb and int(fsize_mb) > 0 else None,
    )


def _apply_posix_rlimits(quotas: SandboxResourceQuotas) -> None:
    """Best-effort apply POSIX resource limits before child exec, clamping safely to hard limits."""
    if resource is None:
        return

    def _set_bounded(res_const: int, limit_val: int) -> None:
        try:
            _cur_soft, cur_hard = resource.getrlimit(res_const)
            inf = getattr(resource, "RLIM_INFINITY", -1)
            if cur_hard != inf and limit_val > cur_hard:
                eff = cur_hard
            else:
                eff = limit_val
            if eff >= 0:
                resource.setrlimit(res_const, (eff, eff if cur_hard == inf else min(eff, cur_hard)))
        except (OSError, ValueError):
            _log.debug("setrlimit skipped for resource %s=%s", res_const, limit_val, exc_info=True)

    if quotas.max_memory_bytes is not None and hasattr(resource, "RLIMIT_AS"):
        _set_bounded(resource.RLIMIT_AS, quotas.max_memory_bytes)
    if quotas.max_cpu_seconds is not None and hasattr(resource, "RLIMIT_CPU"):
        _set_bounded(resource.RLIMIT_CPU, quotas.max_cpu_seconds)
    # Only enforce RLIMIT_NPROC when explicitly configured (counts per-UID tasks on Linux).
    if quotas.max_processes is not None and quotas.max_processes > 0 and hasattr(resource, "RLIMIT_NPROC"):
        _set_bounded(resource.RLIMIT_NPROC, quotas.max_processes)
    if quotas.max_file_size_bytes is not None and hasattr(resource, "RLIMIT_FSIZE"):
        _set_bounded(resource.RLIMIT_FSIZE, quotas.max_file_size_bytes)

# Linux syscall numbers (x86_64, aarch64, riscv64, loongarch64, i386 unified table)
_LANDLOCK_SYSCALLS: dict[str, tuple[int, int, int]] = {
    "x86_64": (444, 445, 446),
    "amd64": (444, 445, 446),
    "aarch64": (444, 445, 446),
    "arm64": (444, 445, 446),
    "riscv64": (444, 445, 446),
    "loongarch64": (444, 445, 446),
    "i386": (444, 445, 446),
    "i686": (444, 445, 446),
}

_LANDLOCK_CREATE_RULESET_VERSION = 1 << 0

_PR_SET_PDEATHSIG = 1
_PR_SET_NO_NEW_PRIVS = 38

# Landlock FS access flags
_FS_EXECUTE = 1 << 0
_FS_WRITE_FILE = 1 << 1
_FS_READ_FILE = 1 << 2
_FS_READ_DIR = 1 << 3
_FS_REMOVE_DIR = 1 << 4
_FS_REMOVE_FILE = 1 << 5
_FS_MAKE_CHAR = 1 << 6
_FS_MAKE_DIR = 1 << 7
_FS_MAKE_REG = 1 << 8
_FS_MAKE_SOCK = 1 << 9
_FS_MAKE_FIFO = 1 << 10
_FS_MAKE_BLOCK = 1 << 11
_FS_MAKE_SYM = 1 << 12
_FS_REFER = 1 << 13      # ABI v2
_FS_TRUNCATE = 1 << 14   # ABI v3

# Landlock Net access flags (ABI v4)
_NET_BIND_TCP = 1 << 0
_NET_CONNECT_TCP = 1 << 1

_FS_READ_EXEC = _FS_EXECUTE | _FS_READ_FILE | _FS_READ_DIR
_FS_WRITE_ALL_V1 = (
    _FS_WRITE_FILE
    | _FS_REMOVE_DIR
    | _FS_REMOVE_FILE
    | _FS_MAKE_CHAR
    | _FS_MAKE_DIR
    | _FS_MAKE_REG
    | _FS_MAKE_SOCK
    | _FS_MAKE_FIFO
    | _FS_MAKE_BLOCK
    | _FS_MAKE_SYM
)


class _LandlockRulesetAttrV1(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class _LandlockRulesetAttrV4(ctypes.Structure):
    _fields_ = [
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
    ]


class _LandlockPathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
    ]


class _LandlockNetPortAttr(ctypes.Structure):
    _fields_ = [
        ("allowed_access", ctypes.c_uint64),
        ("port", ctypes.c_uint64),
    ]


@functools.cache
def _libc() -> ctypes.CDLL | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        return ctypes.CDLL("libc.so.6", use_errno=True)
    except OSError:
        return None


def _landlock_nrs() -> tuple[int, int, int] | None:
    return _LANDLOCK_SYSCALLS.get(platform.machine().lower())


@functools.cache
def landlock_abi_version() -> int:
    """Return supported Linux Landlock ABI version (>=1), or 0 when unavailable."""
    if not sys.platform.startswith("linux"):
        return 0
    libc = _libc()
    nrs = _landlock_nrs()
    if libc is None or nrs is None:
        return 0
    sys_create = nrs[0]
    ctypes.set_errno(0)
    res = int(
        libc.syscall(
            ctypes.c_long(sys_create),
            ctypes.c_void_p(0),
            ctypes.c_size_t(0),
            ctypes.c_uint32(_LANDLOCK_CREATE_RULESET_VERSION),
        )
    )
    if res < 1:
        return 0
    return res


def landlock_unavailable_reason() -> str | None:
    """Return None if Linux Landlock kernel isolation can run on this host, else reason."""
    if not sys.platform.startswith("linux"):
        return "Landlock requires Linux"
    if landlock_abi_version() >= 1:
        return None
    return "Linux kernel Landlock LSM is unavailable (requires Linux >= 5.13 with Landlock enabled)"


def windows_native_available() -> bool:
    """Return True on Windows when Win32 Job Object isolation is supported."""
    return sys.platform == "win32" and hasattr(ctypes, "windll")


def windows_native_unavailable_reason() -> str | None:
    """Return None when native Windows Job Object isolation is available."""
    if windows_native_available():
        return None
    return "Native Windows Job Object isolation requires Windows"


def _landlock_masks(abi: int, *, allow_network: bool, restrict_tcp_ports: bool = False) -> tuple[int, int]:
    handled_fs = _FS_READ_EXEC | _FS_WRITE_ALL_V1
    if abi >= 2:
        handled_fs |= _FS_REFER
    if abi >= 3:
        handled_fs |= _FS_TRUNCATE
    handled_net = 0
    if abi >= 4 and (not allow_network or restrict_tcp_ports):
        handled_net = _NET_BIND_TCP | _NET_CONNECT_TCP
    return handled_fs, handled_net


def _add_net_port_rule(
    libc: ctypes.CDLL,
    sys_add: int,
    ruleset_fd: int,
    port: int,
    allowed_access: int,
) -> bool:
    if not (1 <= int(port) <= 65535):
        return False
    attr = _LandlockNetPortAttr(
        allowed_access=ctypes.c_uint64(allowed_access),
        port=ctypes.c_uint64(int(port)),
    )
    res = int(
        libc.syscall(
            ctypes.c_long(sys_add),
            ctypes.c_int(ruleset_fd),
            ctypes.c_uint32(_LANDLOCK_RULE_NET_PORT),
            ctypes.byref(attr),
            ctypes.c_uint32(0),
        )
    )
    return res == 0


def _add_path_rule(
    libc: ctypes.CDLL,
    sys_add: int,
    ruleset_fd: int,
    path: str,
    allowed_access: int,
) -> bool:
    flags = os.O_PATH | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except OSError:
        return False
    try:
        attr = _LandlockPathBeneathAttr(
            allowed_access=ctypes.c_uint64(allowed_access),
            parent_fd=ctypes.c_int32(fd),
        )
        res = int(
            libc.syscall(
                ctypes.c_long(sys_add),
                ctypes.c_int(ruleset_fd),
                ctypes.c_uint32(_LANDLOCK_RULE_PATH_BENEATH),
                ctypes.byref(attr),
                ctypes.c_uint32(0),
            )
        )
        return res == 0
    finally:
        os.close(fd)


def _deny_ancestor_prefixes(policy: Any, home_dir: str) -> tuple[set[str], set[str]]:
    """Return expanded static ``deny_read`` prefixes and all ancestor dirs up to ``home_dir``."""
    denied_targets: set[str] = set()
    ancestors: set[str] = set()
    for raw in getattr(policy, "deny_read", ()) or ():
        pat = os.path.expanduser(str(raw or "").strip())
        if not pat:
            continue
        static = pat.split("*", 1)[0].split("?", 1)[0].split("[", 1)[0].rstrip("/\\")
        if not static:
            continue
        if not os.path.isabs(static):
            static = os.path.join(home_dir, static)
        norm = os.path.realpath(static)
        denied_targets.add(norm)
        cur = os.path.dirname(norm)
        while cur and len(cur) >= len(home_dir) and cur != os.path.dirname(cur):
            if cur == home_dir or cur.startswith(home_dir + os.sep):
                ancestors.add(cur)
            if cur == home_dir:
                break
            cur = os.path.dirname(cur)
    for extra_name in (".openprogram", ".openprogram-dev", ".claude", ".config", ".docker"):
        cand = os.path.realpath(os.path.join(home_dir, extra_name))
        ancestors.add(cand)
    ancestors.discard(home_dir)
    return denied_targets, ancestors


def _collect_safe_home_ro_paths(
    home_dir: str,
    policy: Any,
    *,
    seen_ro: set[str],
    seen_rw: set[str],
    ro_paths: list[str],
) -> None:
    """Recursively grant read-only HOME entries while skipping denied dirs & their ancestors."""
    from . import read_is_denied

    if not os.path.isdir(home_dir) or read_is_denied(home_dir, policy):
        return
    _denied, ancestors = _deny_ancestor_prefixes(policy, home_dir)

    def _walk(cur_dir: str, depth: int) -> None:
        try:
            entries = list(os.scandir(cur_dir))
        except OSError:
            return
        for entry in entries:
            target = os.path.realpath(entry.path)
            if read_is_denied(entry.path, policy) or read_is_denied(target, policy):
                continue
            if target in seen_ro or target in seen_rw:
                continue
            if entry.is_dir(follow_symlinks=False) and target in ancestors and depth < 3:
                _walk(target, depth + 1)
                continue
            if target in ancestors:
                continue
            seen_ro.add(target)
            ro_paths.append(target)

    _walk(home_dir, 0)


def landlock_can_enforce_policy(cwd: str, policy: Any) -> tuple[bool, str | None]:
    """Verify whether additive-only Linux Landlock can safely enforce *policy* at *cwd*."""
    from . import _expand_deny_read_globs, _writable_roots, protected_writes, read_is_denied

    abi = landlock_abi_version()
    if abi < 1:
        return False, landlock_unavailable_reason() or "Linux Landlock unavailable"
    if not bool(getattr(policy, "network", False)) and abi < 4:
        return False, "Landlock ABI < 4 cannot block TCP egress; install bubblewrap"

    real_cwd = os.path.realpath(cwd)
    home_dir = os.path.realpath(os.path.expanduser("~"))
    rw_roots = [os.path.realpath(r) for r in _writable_roots(real_cwd, policy)]
    for rw in rw_roots:
        if rw == "/" or rw == home_dir or (home_dir.startswith(rw + os.sep)):
            return False, (
                "Landlock cannot isolate deny_read paths inside HOME when cwd or a writable root "
                "covers HOME; install bubblewrap"
            )

    for denied in _expand_deny_read_globs(policy, real_cwd):
        real_d = os.path.realpath(denied)
        for rw in rw_roots:
            if real_d == rw or real_d.startswith(rw + os.sep):
                if read_is_denied(real_d, policy) and os.path.lexists(real_d):
                    return False, (
                        f"Landlock cannot subtract deny_read path {real_d!r} inside writable root "
                        f"{rw!r}; install bubblewrap"
                    )

    if not protected_writes.lifted(getattr(policy, "writable_roots", ())):
        trees, names = protected_writes.concrete_paths(real_cwd, rw_roots)
        for prot in (*trees, *names):
            real_p = os.path.realpath(prot)
            if not os.path.lexists(real_p):
                continue
            for rw in rw_roots:
                if real_p == rw or real_p.startswith(rw + os.sep):
                    return False, (
                        f"Landlock cannot carve out protected path {real_p!r} inside writable root "
                        f"{rw!r}; install bubblewrap"
                    )
    return True, None


def _collect_landlock_roots(
    cwd: str,
    policy: Any,
    *,
    read_only_roots: tuple[str, ...] = (),
) -> tuple[list[str], list[str]]:
    """Build ``(ro_paths, rw_paths)`` excluding ``deny_read`` and preserving non-overlapping roots."""
    from openprogram.host._platform.dev_releases import read_by_children

    from . import protected_writes, read_is_denied, _writable_roots

    rw_candidates = [*_writable_roots(cwd, policy), "/tmp", "/var/tmp", "/dev/shm"]
    rw_paths: list[str] = []
    seen_rw: set[str] = set()
    for p in rw_candidates:
        real = os.path.realpath(p)
        if not os.path.exists(real) or real == "/" or real in seen_rw:
            continue
        if read_is_denied(real, policy):
            continue
        seen_rw.add(real)
        rw_paths.append(real)

    home_dir = os.path.realpath(os.path.expanduser("~"))
    sys_dirs = [
        "/bin", "/usr", "/lib", "/lib64", "/lib32", "/sbin",
        "/etc", "/opt", "/proc", "/sys",
        sys.prefix, sys.base_prefix, *read_by_children(), *read_only_roots,
    ]
    protect = not protected_writes.lifted(policy.writable_roots)
    if protect:
        trees, names = protected_writes.concrete_paths(cwd, rw_paths)
        sys_dirs.extend(trees)
        sys_dirs.extend(names)

    ro_paths: list[str] = []
    seen_ro: set[str] = set()
    for p in sys_dirs:
        real = os.path.realpath(p)
        if not real or real == "/" or real in seen_ro or not os.path.exists(real):
            continue
        if read_is_denied(real, policy):
            continue
        seen_ro.add(real)
        ro_paths.append(real)

    _collect_safe_home_ro_paths(
        home_dir,
        policy,
        seen_ro=seen_ro,
        seen_rw=seen_rw,
        ro_paths=ro_paths,
    )

    for extra_ro in policy.allow_read:
        real = os.path.realpath(os.path.expanduser(extra_ro))
        if real and real != "/" and os.path.exists(real) and not read_is_denied(real, policy):
            if real not in seen_ro:
                seen_ro.add(real)
                ro_paths.append(real)

    return ro_paths, rw_paths


def run_linux_landlock_sandbox(payload: dict[str, Any]) -> int:
    """Confine the current process with Linux Landlock + NO_NEW_PRIVS + rlimits + scrubbed env, then exec."""
    from . import child_env as _sandbox_child_env, policy_from_dict

    abi = landlock_abi_version()
    if abi < 1:
        raise RuntimeError(landlock_unavailable_reason() or "Landlock unavailable")
    libc = _libc()
    nrs = _landlock_nrs()
    if libc is None or nrs is None:
        raise RuntimeError("libc syscall interface unavailable")
    sys_create, sys_add, sys_restrict = nrs

    policy = policy_from_dict(payload["policy"])
    cwd = os.path.realpath(str(payload["cwd"]))
    command = str(payload["command"])
    ro_roots = tuple(str(x) for x in (payload.get("read_only_roots") or ()))
    if bool(policy.network) and getattr(policy, "network_domains", None) is not None:
        raise RuntimeError("Landlock cannot isolate UDP/DNS or remote-IP TCP for network_domains")

    enforce_ok, enforce_reason = landlock_can_enforce_policy(cwd, policy)
    if not enforce_ok:
        raise RuntimeError(enforce_reason or "Landlock cannot enforce sandbox policy on this workspace")

    handled_fs, handled_net = _landlock_masks(
        abi,
        allow_network=bool(policy.network),
    )
    if abi >= 4:
        attr = _LandlockRulesetAttrV4(
            handled_access_fs=ctypes.c_uint64(handled_fs),
            handled_access_net=ctypes.c_uint64(handled_net),
        )
        attr_size = ctypes.sizeof(attr)
    else:
        attr = _LandlockRulesetAttrV1(handled_access_fs=ctypes.c_uint64(handled_fs))
        attr_size = ctypes.sizeof(attr)

    ctypes.set_errno(0)
    ruleset_fd = int(
        libc.syscall(
            ctypes.c_long(sys_create),
            ctypes.byref(attr),
            ctypes.c_size_t(attr_size),
            ctypes.c_uint32(0),
        )
    )
    if ruleset_fd < 0:
        err = ctypes.get_errno() or errno.ENOSYS
        raise OSError(err, os.strerror(err))

    try:
        ro_paths, rw_paths = _collect_landlock_roots(cwd, policy, read_only_roots=ro_roots)
        for p in ro_paths:
            _add_path_rule(libc, sys_add, ruleset_fd, p, _FS_READ_EXEC)
        for p in rw_paths:
            _add_path_rule(libc, sys_add, ruleset_fd, p, handled_fs)
        # /dev needs read/write/truncate for > /dev/null and 2>/dev/null without opening root
        if os.path.exists("/dev"):
            dev_access = _FS_READ_EXEC | _FS_WRITE_FILE | (_FS_TRUNCATE if abi >= 3 else 0)
            _add_path_rule(
                libc,
                sys_add,
                ruleset_fd,
                "/dev",
                dev_access,
            )

        if int(libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)) != 0:
            _log.debug("prctl(PR_SET_PDEATHSIG) failed")
        if int(libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) != 0:
            err = ctypes.get_errno() or errno.EPERM
            raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS): {os.strerror(err)}")
        if int(libc.syscall(ctypes.c_long(sys_restrict), ctypes.c_int(ruleset_fd), ctypes.c_uint32(0))) != 0:
            err = ctypes.get_errno() or errno.EPERM
            raise OSError(err, f"landlock_restrict_self: {os.strerror(err)}")
    finally:
        os.close(ruleset_fd)

    quotas = parse_resource_quotas(policy)
    _apply_posix_rlimits(quotas)

    child_env = _sandbox_child_env(policy, os.environ)
    extra_env = payload.get("extra_env")
    if isinstance(extra_env, dict):
        for k, v in extra_env.items():
            if k in _PROXY_ENV_KEYS and isinstance(v, str):
                child_env[k] = v

    os.chdir(cwd)
    shell = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
    os.execve(shell, [shell, "-c", command], child_env)
    return 1


@functools.cache
def _configured_kernel32() -> Any:
    """Return kernel32 with explicit 64-bit safe HANDLE/DWORD/BOOL ctypes prototypes."""
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    c_void_p = ctypes.c_void_p
    c_uint32 = ctypes.c_uint32
    c_int = ctypes.c_int

    kernel32.CreateJobObjectW.argtypes = [c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = c_void_p
    kernel32.SetInformationJobObject.argtypes = [c_void_p, c_int, c_void_p, c_uint32]
    kernel32.SetInformationJobObject.restype = c_int
    kernel32.AssignProcessToJobObject.argtypes = [c_void_p, c_void_p]
    kernel32.AssignProcessToJobObject.restype = c_int
    kernel32.CreateToolhelp32Snapshot.argtypes = [c_uint32, c_uint32]
    kernel32.CreateToolhelp32Snapshot.restype = c_void_p
    kernel32.Thread32First.argtypes = [c_void_p, c_void_p]
    kernel32.Thread32First.restype = c_int
    kernel32.Thread32Next.argtypes = [c_void_p, c_void_p]
    kernel32.Thread32Next.restype = c_int
    kernel32.OpenThread.argtypes = [c_uint32, c_int, c_uint32]
    kernel32.OpenThread.restype = c_void_p
    kernel32.ResumeThread.argtypes = [c_void_p]
    kernel32.ResumeThread.restype = c_uint32
    kernel32.CloseHandle.argtypes = [c_void_p]
    kernel32.CloseHandle.restype = c_int
    return kernel32


def _win32_apply_job_object(
    proc_handle: int,
    *,
    max_processes: int = 64,
    max_memory_bytes: int | None = None,
    max_cpu_seconds: int | None = None,
) -> int:
    """Create a Win32 Job Object enforcing kill-on-close, process/memory/CPU quotas, and UI limits."""
    kernel32 = _configured_kernel32()
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError()  # type: ignore[attr-defined]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [("ReadOperationCount", ctypes.c_uint64)] * 6

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC_LIMIT),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _UI_RESTRICTIONS(ctypes.Structure):
        _fields_ = [("UIRestrictionsClass", ctypes.c_uint32)]

    ext = _EXTENDED_LIMIT()
    # KILL_ON_JOB_CLOSE (0x2000) | DIE_ON_UNHANDLED_EXCEPTION (0x400) | ACTIVE_PROCESS (0x8)
    flags = 0x2000 | 0x400 | 0x8
    ext.BasicLimitInformation.ActiveProcessLimit = max(1, int(max_processes))
    if max_memory_bytes is not None and max_memory_bytes > 0:
        flags |= 0x0200  # JOB_OBJECT_LIMIT_JOB_MEMORY
        ext.JobMemoryLimit = int(max_memory_bytes)
    if max_cpu_seconds is not None and max_cpu_seconds > 0:
        flags |= 0x0004  # JOB_OBJECT_LIMIT_JOB_TIME
        ext.BasicLimitInformation.PerJobUserTimeLimit = int(max_cpu_seconds) * 10_000_000
    ext.BasicLimitInformation.LimitFlags = flags
    ui = _UI_RESTRICTIONS(UIRestrictionsClass=0x000000FF)
    try:
        if not kernel32.SetInformationJobObject(
            ctypes.c_void_p(job), 9, ctypes.byref(ext), ctypes.sizeof(ext),
        ):
            raise ctypes.WinError()  # type: ignore[attr-defined]
        if not kernel32.SetInformationJobObject(
            ctypes.c_void_p(job), 4, ctypes.byref(ui), ctypes.sizeof(ui),
        ):
            raise ctypes.WinError()  # type: ignore[attr-defined]
        if not kernel32.AssignProcessToJobObject(
            ctypes.c_void_p(job), ctypes.c_void_p(proc_handle),
        ):
            raise ctypes.WinError()  # type: ignore[attr-defined]
        return int(job)
    except BaseException:
        kernel32.CloseHandle(ctypes.c_void_p(job))
        raise


def _win32_resume_process_threads(pid: int) -> int:
    """Resume suspended main threads belonging to *pid* after Job Object assignment."""
    kernel32 = _configured_kernel32()
    invalid_handle = ctypes.c_void_p(-1).value
    snap = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if not snap or snap == invalid_handle:
        return 0

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ThreadID", ctypes.c_uint32),
            ("th32OwnerProcessID", ctypes.c_uint32),
            ("tpBasePri", ctypes.c_int32),
            ("tpDeltaPri", ctypes.c_int32),
            ("dwFlags", ctypes.c_uint32),
        ]

    entry = _THREADENTRY32()
    entry.dwSize = ctypes.sizeof(_THREADENTRY32)
    resumed = 0
    try:
        ok = kernel32.Thread32First(ctypes.c_void_p(snap), ctypes.byref(entry))
        while ok:
            if int(entry.th32OwnerProcessID) == int(pid):
                th = kernel32.OpenThread(0x0002, 0, int(entry.th32ThreadID))  # THREAD_SUSPEND_RESUME
                if th:
                    try:
                        kernel32.ResumeThread(ctypes.c_void_p(th))
                        resumed += 1
                    finally:
                        kernel32.CloseHandle(ctypes.c_void_p(th))
            ok = kernel32.Thread32Next(ctypes.c_void_p(snap), ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(snap))
    return resumed


def run_windows_native_sandbox(payload: dict[str, Any]) -> int:
    """Run command under native Windows Job Object isolation with sanitized env."""
    if not windows_native_available():
        raise RuntimeError(windows_native_unavailable_reason() or "Windows required")
    from . import child_env as _sandbox_child_env, policy_from_dict
    from openprogram.host._platform import command_shell
    from openprogram.host._platform.process_ownership import no_window_creation_flags
    from openprogram.host._platform.terminal import git_bash_invocation, powershell_invocation

    policy = policy_from_dict(payload["policy"])
    quotas = parse_resource_quotas(policy)
    cwd = os.path.realpath(str(payload["cwd"]))
    command = str(payload["command"])
    profile = command_shell.host_shell("win32")
    env = _sandbox_child_env(policy, os.environ)
    extra_env = payload.get("extra_env")
    if isinstance(extra_env, dict):
        for k, v in extra_env.items():
            if k in _PROXY_ENV_KEYS and isinstance(v, str):
                env[k] = v
    if profile.kind == "git-bash":
        args, child_env = git_bash_invocation(profile.path, command, env, utf8_console=True)
        use_shell = False
    elif profile.is_powershell:
        args, child_env = powershell_invocation(profile.path, command, env)
        use_shell = False
    else:
        args, use_shell, child_env = command, True, env

    creationflags = no_window_creation_flags() | 0x00000004  # CREATE_SUSPENDED
    proc = subprocess.Popen(
        args,
        shell=use_shell,
        cwd=cwd,
        env=child_env,
        creationflags=creationflags,
        # Named, because Windows gives a process with no window none of this one's.
        stdin=0,
        stdout=1,
        stderr=2,
    )
    job = 0
    kernel32 = _configured_kernel32()
    try:
        proc_handle = int(getattr(proc, "_handle", 0) or 0)
        if not proc_handle:
            raise RuntimeError("failed to obtain Win32 process handle for Job Object assignment")
        job = _win32_apply_job_object(
            proc_handle,
            max_processes=quotas.max_processes if quotas.max_processes is not None else 64,
            max_memory_bytes=quotas.max_memory_bytes,
            max_cpu_seconds=quotas.max_cpu_seconds,
        )
        if _win32_resume_process_threads(proc.pid) == 0:
            proc.kill()
            return 1
        return proc.wait()
    except BaseException:
        if proc.poll() is None:
            proc.kill()
        raise
    finally:
        if job:
            kernel32.CloseHandle(ctypes.c_void_p(job))


@dataclass(frozen=True)
class NativeIsolationStatus:
    backend: str
    abi_version: int
    available: bool
    reason: str | None


def main() -> int:
    if len(sys.argv) < 2:
        _log.error("native_isolation requires a JSON payload argument")
        return 2
    try:
        payload = json.loads(sys.argv[1])
        if sys.platform.startswith("linux"):
            return run_linux_landlock_sandbox(payload)
        if sys.platform == "win32":
            return run_windows_native_sandbox(payload)
        raise RuntimeError(f"unsupported native_isolation platform: {sys.platform!r}")
    except Exception as exc:
        _log.error("Native sandbox isolation failed: %s: %s", type(exc).__name__, exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
