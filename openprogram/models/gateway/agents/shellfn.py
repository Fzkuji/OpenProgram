"""A shell function OpenProgram puts in the user's shell profiles for an agent.

After yetone/magpie ``internal/update/shellfn.go``, ``shellfn_other.go``,
``shellfn_windows.go`` and ``cli_path.go`` ``cliProfile`` (MIT License,
Copyright (c) yetone). The Codex CLI takes the gateway only from how it is
started (``codex_cli.py``), so OpenProgram puts a function named ``codex`` in
the profile of each shell the user has, which starts it through OpenProgram
(no command to copy at each start). The function sits in a block
of its own between two marked lines, which is all OpenProgram ever writes or
takes out of the profile; the rest of the file is the user's.

The shells are zsh (its ``.zshrc`` in ``ZDOTDIR`` when that is set), bash
(the file a terminal's bash reads) and fish (``config.fish``) on macOS and
Linux, PowerShell 7 and Windows PowerShell on Windows, each only where its
execution policy runs a profile. A profile that isn't there yet is made only
for the shell a terminal opens, and only a profile inside the home is
written, so a test's temporary home keeps it from the real one. PowerShell
finds its profiles in the Documents folder, which OneDrive's backup or the
folder's Location tab moves, also to another drive: it counts as inside the
home Windows keeps it for.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

from openprogram.host._platform.command_shell import powershell_quoted

_lock = threading.Lock()


@dataclass(frozen=True)
class Profile:
    """One shell's profile a function goes in."""

    kind: str          # posix, fish, powershell
    path: Path
    create: bool       # made when it isn't there: the shell a terminal opens


def _open(name: str) -> str:
    return f"# >>> openprogram {name} >>>"


def _close(name: str) -> str:
    return f"# <<< openprogram {name} <<<"


def _home() -> str:
    return os.environ.get("USERPROFILE" if sys.platform == "win32" else "HOME", "")


def _find_shell(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for folder in ("/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin"):
        candidate = Path(folder) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return ""


def _installed_shells() -> list[tuple[str, bool]]:
    """The shells installed here, ``(name, is the one a terminal opens)`` (magpie ``installedShells``)."""
    login = os.environ.get("SHELL", "")
    out = [(name, os.path.basename(login) == name) for name in ("zsh", "bash", "fish") if _find_shell(name)]
    if login and os.path.isabs(login) and not any(default for _, default in out):
        out.insert(0, (os.path.basename(login), True))
    return out


def _cli_profile(shell: str) -> str:
    """The profile of ``shell`` (magpie ``cliProfile``), "" for none."""
    home = os.environ.get("HOME", "")
    if not home:
        return ""
    if shell == "zsh":
        zdot = os.environ.get("ZDOTDIR", "")
        return os.path.join(zdot if os.path.isabs(zdot) else home, ".zshrc")
    if shell == "bash":
        # Terminal on the Mac opens a login bash; a Linux terminal an interactive one
        return os.path.join(home, ".bash_profile" if sys.platform == "darwin" else ".bashrc")
    if shell == "fish":
        config = os.environ.get("XDG_CONFIG_HOME", "")
        return os.path.join(config if os.path.isabs(config) else os.path.join(home, ".config"), "fish", "config.fish")
    return ""


def _posix_profiles() -> list[Profile]:
    """zsh's, bash's and fish's profiles, the one a terminal opens made when
    it isn't there yet. A Mac's login bash reads the first of
    ``.bash_profile``, ``.bash_login`` and ``.profile`` there is."""
    out = []
    for name, default in _installed_shells():
        path = _cli_profile(name)
        if not path:
            continue
        kind, create = "posix", default
        if name == "fish":
            kind = "fish"
            # fish makes ~/.config/fish on its first start, and reads config.fish there when there is one
            if os.path.isdir(os.path.dirname(path)):
                create = True
        elif name == "bash" and sys.platform == "darwin" and not os.path.lexists(path):
            for other in (".bash_login", ".profile"):
                candidate = os.path.join(os.path.dirname(path), other)
                if os.path.lexists(candidate):
                    path = candidate
                    break
        out.append(Profile(kind, Path(path), create))
    return out


def _windows_policy(root: int, key: str) -> str:
    try:
        import winreg  # type: ignore[import-not-found]
        with winreg.OpenKey(root, key) as handle:
            if key == r"SOFTWARE\Policies\Microsoft\Windows\PowerShell":
                try:
                    if winreg.QueryValueEx(handle, "EnableScripts")[0] == 0:
                        return "Restricted"
                except OSError:
                    pass
            return str(winreg.QueryValueEx(handle, "ExecutionPolicy")[0])
    except (ImportError, OSError):
        return ""


def _runs_profile(policy: str) -> bool:
    return policy.lower() in ("remotesigned", "unrestricted", "bypass")


def _documents(home: str) -> Path:
    """The Documents folder PowerShell finds its profiles in: Windows' known
    folder for ``home``, else ``home\\Documents``."""
    from .user_folders import DOCUMENTS, user_folder
    return user_folder(DOCUMENTS, Path(home))


def _windows_profiles() -> list[Profile]:
    """PowerShell 7's and Windows PowerShell's profiles, each only where its
    execution policy runs a profile: Windows PowerShell's is Restricted
    until the user changes it, and a profile it may not run would put an
    error in each terminal it opens. cmd has no profile."""
    home = os.environ.get("USERPROFILE", "")
    if not home:
        return []
    docs = _documents(home)
    try:
        import winreg  # type: ignore[import-not-found]
        machine, user = winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER
    except ImportError:
        return []
    gpo = _windows_policy(machine, r"SOFTWARE\Policies\Microsoft\Windows\PowerShell")
    out = []
    seven = docs / "PowerShell"
    if seven.exists() or shutil.which("pwsh"):
        # RemoteSigned unless a policy says otherwise
        if not gpo or _runs_profile(gpo):
            out.append(Profile("powershell", seven / "Microsoft.PowerShell_profile.ps1", True))
    policy = gpo or _windows_policy(user, r"SOFTWARE\Microsoft\PowerShell\1\ShellIds\Microsoft.PowerShell") \
        or _windows_policy(machine, r"SOFTWARE\Microsoft\PowerShell\1\ShellIds\Microsoft.PowerShell")
    if _runs_profile(policy):
        out.append(Profile("powershell", docs / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1", True))
    return out


def _unread_profiles(profiles: list[Profile]) -> list[Profile]:
    """The PowerShell profiles that may hold a function beside ``profiles``:
    one whose execution policy no longer runs it, and one in the home's own
    ``Documents`` while the Documents folder is elsewhere. None is made."""
    home = _home()
    if sys.platform != "win32" or not os.path.isabs(home):
        return []
    seen = {os.path.normcase(p.path) for p in profiles}
    out = []
    for docs in (_documents(home), Path(home) / "Documents"):
        for shell in ("PowerShell", "WindowsPowerShell"):
            path = docs / shell / "Microsoft.PowerShell_profile.ps1"
            if os.path.normcase(path) not in seen:
                seen.add(os.path.normcase(path))
                out.append(Profile("powershell", path, False))
    return out


def shell_profiles() -> list[Profile]:
    """This machine's shells' profiles (a test sets it)."""
    return _windows_profiles() if sys.platform == "win32" else _posix_profiles()


def _in_home(path: Path) -> bool:
    """``path`` is inside the home, or on Windows inside its Documents folder."""
    home = _home()
    if not home or not os.path.isabs(home) or not path.is_absolute():
        return False
    for folder in [home, _documents(home)] if sys.platform == "win32" else [home]:
        try:
            rel = os.path.relpath(path, folder)
        except ValueError:
            # on another drive
            continue
        if rel != "." and not rel.startswith(".."):
            return True
    return False


def home_profiles() -> list[Profile]:
    """This machine's shells' profiles inside the user's home (:func:`_in_home`)."""
    return [p for p in shell_profiles() if _in_home(p.path)]


def _find(lines: list[str], name: str) -> int:
    for i, line in enumerate(lines):
        if line.rstrip("\r") == _open(name):
            return i
    return -1


def with_fn_block(text: str, name: str, body: str, crlf: bool = False) -> str:
    """The profile text with the function ``name``'s block as ``body``, in
    place of the one it has or after the rest; ``body`` "" takes the block
    out, and the blank line put before it. The file's own line endings are
    kept; a new file gets CRLF for PowerShell."""
    nl = "\r\n" if ("\r\n" in text or (text == "" and crlf)) else "\n"
    block = [_open(name), *body.replace("\r\n", "\n").split("\n"), _close(name)] if body else []
    lines = text.replace("\r\n", "\n").split("\n")
    i = _find(lines, name)
    if i >= 0:
        end = next((j for j in range(i + 1, len(lines)) if lines[j] == _close(name)), -1)
        if end < 0:
            # opened and never closed: someone cut it; the open line alone is OpenProgram's
            end = i
        if body:
            return nl.join(lines[:i] + block + lines[end + 1:])
        start = i - 1 if i > 0 and lines[i - 1] == "" else i
        return nl.join(lines[:start] + lines[end + 1:])
    if not body:
        return text
    out = text
    if text:
        if not text.endswith("\n"):
            out += nl
        out += nl
    return out + nl.join(block) + nl


def _set_block(profile: Profile, name: str, body: str) -> bool:
    """Write the function's block in ``profile`` as ``body`` ("" takes it out);
    whether the block is there after."""
    try:
        raw: Optional[bytes] = profile.path.read_bytes()
    except FileNotFoundError:
        if not body or not profile.create:
            return False
        raw = None
    bom = b"\xef\xbb\xbf"
    text = (raw or b"").removeprefix(bom).decode("utf-8", errors="surrogateescape")
    out = with_fn_block(text, name, body, profile.kind == "powershell")
    if out == text and raw is not None:
        return bool(body)
    if not out and profile.kind == "powershell" and not profile.path.is_symlink():
        # nothing is left in it, and PowerShell reports an error in each
        # terminal for a profile its execution policy doesn't run, an empty one too
        profile.path.unlink()
        return False
    data = out.encode("utf-8", errors="surrogateescape")
    if raw is None:
        # Windows PowerShell reads a profile without a byte order mark in the
        # system's code page, which a path of the user's name outside ASCII would be garbled in
        if profile.kind == "powershell":
            data = bom + data
    elif raw.startswith(bom):
        data = bom + data
    # a profile linked into a dotfiles folder stays a link, its file written,
    # and one with other hard links is written in place (magpie edit.WriteAtomic)
    from ..edit import write_bytes_atomic
    write_bytes_atomic(profile.path, data, keep_mode=raw is not None, mode=0o644)
    return bool(body)


def shell_function_at(profiles: list[Profile], name: str, body: Callable[[str], str]) -> list[str]:
    """:func:`shell_function` for the profiles ``profiles`` (magpie
    ``ShellFunctionAt``), ``body`` taking the shell's kind alone."""
    found = []
    with _lock:
        for profile in profiles:
            if not profile.path.is_absolute():
                continue
            try:
                if _set_block(profile, name, body(profile.kind).rstrip("\n")):
                    found.append(str(profile.path))
            except OSError:
                continue
    return found


def drop_shell_function_at(profiles: list[Profile], name: str) -> None:
    """:func:`drop_shell_function` for the profiles ``profiles``."""
    with _lock:
        for profile in profiles:
            if profile.path.is_absolute():
                try:
                    _set_block(profile, name, "")
                except OSError:
                    continue


def shell_function_in_at(profiles: list[Profile], name: str) -> list[str]:
    """:func:`shell_function_in` for the profiles ``profiles``."""
    out = []
    for profile in profiles:
        try:
            text = profile.path.read_bytes().removeprefix(b"\xef\xbb\xbf").decode("utf-8", errors="replace")
        except OSError:
            continue
        if _find(text.replace("\r\n", "\n").split("\n"), name) >= 0:
            out.append(str(profile.path))
    return out


def console_python() -> str:
    """The Python a terminal's command runs. The packaged Windows worker runs
    on ``pythonw.exe``, a GUI program, which PowerShell doesn't wait for and
    which has no console to give the agent; ``python.exe`` is beside it."""
    exe = Path(sys.executable)
    if sys.platform == "win32" and exe.name.lower() == "pythonw.exe":
        console = exe.with_name("python.exe")
        if console.is_file():
            return str(console)
    return sys.executable


def cli_program() -> list[str]:
    """The command that runs this OpenProgram, by a path that stays put
    (magpie ``cliExe``): its Python with ``-I -m openprogram``, and the profile
    when it isn't the default."""
    # -I: a cwd holding a package or module of the same name (a cloned repo's
    # openprogram/, a json.py) is never imported, as in the App's own launch
    command = [sys.executable, "-I", "-m", "openprogram"]
    try:
        from openprogram.state.paths import get_active_profile
        profile = get_active_profile()
    except Exception:  # noqa: BLE001 - the default profile
        profile = None
    if profile and profile != "default":
        command += ["--profile", profile]
    return command


def shell_function(name: str, body: Callable[[str, list[str]], str]) -> list[str]:
    """Put the function ``name``, as ``body(kind, program)`` gives it for each
    shell, in the profile of every shell the user has, or bring one there up
    to date (magpie ``ShellFunction``); the profiles that have it now. A
    profile that can't be read or written is left as it is, and one PowerShell
    doesn't read loses it."""
    prog = cli_program()
    profiles = home_profiles()
    held = shell_function_at(profiles, name, lambda kind: body(kind, prog))
    drop_shell_function_at(_unread_profiles(profiles), name)
    return held


def drop_shell_function(name: str) -> None:
    """Take the function ``name`` out of every profile OpenProgram put it in,
    those PowerShell doesn't read now too."""
    profiles = home_profiles()
    drop_shell_function_at([*profiles, *_unread_profiles(profiles)], name)


def shell_function_in(name: str) -> list[str]:
    """The profiles a shell reads that hold the function ``name``."""
    return shell_function_in_at(home_profiles(), name)


def powershells_without(name: str) -> list[str]:
    """The PowerShells on this computer whose profile doesn't hold the
    function ``name``. Each has an execution policy and a profile of its own,
    and Windows PowerShell is part of Windows."""
    held = {os.path.basename(os.path.dirname(path)).lower() for path in shell_function_in(name)}
    here = [("powershell", "PowerShell 7")] if shutil.which("pwsh") else []
    return [label for folder, label in [*here, ("windowspowershell", "Windows PowerShell")] if folder not in held]


def shell_function_unread(name: str) -> bool:
    """Whether PowerShell reads a profile here, and the function ``name`` is
    only in one it doesn't read (:func:`_unread_profiles`)."""
    profiles = home_profiles()
    return bool(profiles) and not shell_function_in_at(profiles, name) \
        and bool(shell_function_in_at(_unread_profiles(profiles), name))


def posix_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def fish_quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def ps_quote(value: str) -> str:
    return powershell_quoted(value)


def ps_escaped(value: str) -> str:
    """``value`` in ASCII without a line break, for ``[uri]::UnescapeDataString``:
    each byte of the UTF-8 of the rest, and ``%``, as ``%XX``."""
    return quote(value, safe=_ASCII_KEPT)


#: The ASCII characters :func:`ps_escaped` keeps: every printable one but ``%``.
_ASCII_KEPT = "".join(chr(code) for code in range(32, 127) if chr(code) != "%")


def ps_literal(value: str) -> str:
    """``value`` as an expression for a profile, in ASCII: Windows PowerShell
    reads a profile without a byte order mark, as one of the user's may be, in
    the system's code page."""
    if value.isascii():
        return ps_quote(value)
    return f"([uri]::UnescapeDataString({ps_quote(ps_escaped(value))}))"
