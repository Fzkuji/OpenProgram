"""路径安全判定——acceptEdits 自动放行 / safetyCheck 强制审批的共用底座。

见 docs/reference/design/runtime/security/permission-decision.html。参照 Claude Code 的
filesystem.ts（DANGEROUS_FILES / DANGEROUS_DIRECTORIES + Windows 绕过检测）。

一个路径"安全"的必要条件：
  1. 落在允许的工作目录集内（cwd + additional_working_dirs）；
  2. 不是危险配置文件（.bashrc / .gitconfig / …）；
  3. 不在危险目录内（.git / .ssh / .aws / …，从包含它的工作目录往下判断）；
  4. 在 Windows 上，无文件名绕过手法（NTFS 流、8.3 短名、UNC、尾部点空格、
     DOS 设备名、整段路径名为三连点）。
任一不满足 → 不安全 → acceptEdits 下不自动放行、safetyCheck 下强制审批。
"""
from __future__ import annotations

import os
import re
import logging

from openprogram.host._platform.filesystem import drive_path

_log = logging.getLogger(__name__)

# 危险配置文件：改它们能改 shell 行为、git 配置、凭据等。
# 工作区内的 .env / .mcp.json / .ripgreprc 允许正常编辑，不在此强制审批。
DANGEROUS_FILES = frozenset({
    ".bashrc", ".bash_profile", ".bash_login", ".profile",
    ".zshrc", ".zprofile", ".zshenv", ".zlogin",
    ".gitconfig", ".gitmodules", ".git-credentials",
    ".npmrc", ".pypirc", ".netrc",
    ".claude.json",
    "id_rsa", "id_ed25519", "id_ecdsa",
    # The PowerShell profiles: all hosts, the console, ISE and VS Code.
    "profile.ps1", "microsoft.powershell_profile.ps1",
    "microsoft.powershellise_profile.ps1", "microsoft.vscode_profile.ps1",
})

# Files blocked on unattended check-in reads even though in-workspace edits are allowed.
_UNWATCHED_READ_FILES = frozenset({".env"})

_SAFE_ENV_TEMPLATES = frozenset({
    ".env.example", ".env.sample", ".env.template", ".env.dist",
})

# 危险目录：凭据目录与版本库内部目录，其内任何写入都不该自动放行。
DANGEROUS_DIRECTORIES = frozenset({
    ".git", ".hg", ".svn",
    ".ssh", ".gnupg",
    ".aws", ".kube", ".docker",
})

# A named profile keeps its data beside the default one, as .openprogram-<profile>.
_PROFILE_DIRECTORY_PREFIX = ".openprogram-"

# Windows 文件名绕过：NTFS 数据流、8.3 短名、UNC、尾部点/空格、DOS 设备名、三连点。
# 这些写法只在 Windows 上指向别的文件；其他系统上是普通文件名（``app/[...slug]/page.tsx``）。
_WIN_BYPASS = re.compile(
    r"::\$|"                    # NTFS 备用数据流  foo.txt::$DATA
    r"~\d|"                     # 8.3 短名        PROGRA~1
    r"^\\\\|"                   # UNC 路径        \\server\share
    r"[ .]$|"                   # 尾部点或空格    foo. / foo(空格)
    r"(?:^|[\\/])\.{3,}(?:[\\/]|$)|"  # 三连点遍历  .../
    r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)",  # DOS 设备名
    re.IGNORECASE,
)


def _norm_dirs(working_dirs) -> list[str]:
    out = []
    for d in working_dirs or []:
        try:
            out.append(os.path.realpath(d))
        except Exception:
            # An unresolvable working dir is skipped; the cwd is the fallback root.
            _log.debug("working dir %r not resolvable", d, exc_info=True)
    return out or [os.path.realpath(os.getcwd())]


def dangerous_path(path: str, within=(), *, unwatched_read: bool = False) -> str | None:
    """Why ``path`` is off limits (conditions 2 to 4 above), or ``None``.

    Directories are judged below the deepest of ``within`` that holds the
    path, so a project that itself lives under ``.claude`` stays readable.

    Case folding, symlink-target basename inspection, and profile directory
    protection apply unconditionally so macOS/Windows case-insensitivity and
    workspace symlinks cannot bypass protected-file checks.
    """
    if not path:
        return None
    named = os.path.normpath(path)

    # Windows 绕过（在 realpath 之前查原始字符串——realpath 会规范化掉手法）。
    if os.name == "nt" and _WIN_BYPASS.search(named):
        return f"path uses a Windows filename bypass: {path}"

    ap = os.path.realpath(path)
    fold = str.casefold

    # 危险配置文件（按 basename）。
    names = (named, ap)

    def _is_dangerous_file(basename: str) -> bool:
        folded = fold(basename)
        if folded in DANGEROUS_FILES:
            return True
        if unwatched_read and folded in _UNWATCHED_READ_FILES:
            return True
        return folded.startswith(".env.") and folded not in _SAFE_ENV_TEMPLATES

    base = next((b for b in map(os.path.basename, names) if _is_dangerous_file(b)), None)
    if base:
        return f"dangerous config file: {base}"

    holders = [d for d in map(os.path.realpath, within) if ap == d or ap.startswith(d.rstrip(os.sep) + os.sep)]
    below = ap[len(max(holders, key=len)):] if holders else ap

    # 危险目录（路径任一段命中）。
    def protected(part: str) -> bool:
        part = fold(part)
        return part in DANGEROUS_DIRECTORIES or part.startswith(_PROFILE_DIRECTORY_PREFIX)

    hit = next((p for p in below.split(os.sep) if protected(p)), None)
    if hit:
        return f"inside a protected directory: {hit}"
    return None


def check_in_read_refusal(path: str, request) -> str | None:
    """Why a check-in may not read ``path``, as the model named it, or ``None``.

    Other files outside the working directories stay readable.
    """
    if "\0" in path:
        return "the path contains a null character"
    dirs = turn_dirs(request)
    return dangerous_path(os.path.join(dirs[0], drive_path(os.path.expanduser(path))), dirs, unwatched_read=True)


def turn_dirs(request) -> list[str]:
    """The turn's working directories, its first the root a search with no path walks."""
    from openprogram.state.paths import get_default_workdir
    from openprogram.state.worktree.context import current_worktree_path
    return [current_worktree_path() or get_default_workdir(), *getattr(request, "additional_working_dirs", [])]


# Write tools whose target is their ``file_path`` / ``path`` argument; other
# writers (``apply_patch``) list their targets in their tool profile.
_PATH_WRITE_TOOLS = frozenset({"write", "write_file", "edit", "edit_file"})


def names_written_files(tool_name: str) -> bool:
    """Whether a call of this tool names the files it writes (see :func:`written_targets`)."""
    from openprogram.runtime.permissions import tool_profiles
    found = tool_profiles.profile(tool_name)
    return tool_name in _PATH_WRITE_TOOLS or (found is not None and found.written_paths is not None)


def written_targets(tool_name: str, args) -> list[str]:
    """The files a call writes, as its arguments name them; ``[]`` for a call that writes none."""
    if not isinstance(args, dict):
        return []
    if tool_name in _PATH_WRITE_TOOLS:
        raw = args.get("file_path") or args.get("path")
        return [raw] if isinstance(raw, str) and raw.strip() else []
    from openprogram.runtime.permissions import tool_profiles
    found = tool_profiles.profile(tool_name)
    if found is None or found.written_paths is None:
        return []
    try:
        return [path for path in found.written_paths(args) if isinstance(path, str) and path]
    except (KeyError, TypeError, ValueError):
        return []


def read_only_reference_refusal(tool_name: str, args, request) -> str | None:
    """Why a call may not write where it points: a read-only directory
    reference (``state.directory_references``). ``None`` lets it continue."""
    targets = written_targets(tool_name, args)
    if not targets:
        return None
    from openprogram.state.directory_references import read_only_refusal
    dirs = turn_dirs(request)
    for raw in targets:
        target = drive_path(os.path.expanduser(raw))
        reason = read_only_refusal(target if os.path.isabs(target) else os.path.join(dirs[0], target), dirs)
        if reason:
            return reason
    return None


def check_path_safety(path: str, working_dirs=None) -> dict:
    """返回 {"safe": bool, "message": str}。见模块 docstring 的判定条件。"""
    if not path:
        return {"safe": True, "message": ""}

    dirs = _norm_dirs(working_dirs)
    reason = dangerous_path(path, dirs)
    if reason:
        return {"safe": False, "message": reason}

    ap = os.path.realpath(path)

    # 必须落在工作目录集内。
    # The root of a file system or of a Windows drive holds nothing here: it
    # ends in the separator, so no path begins with it and one more. As a
    # working directory it would let every write on the disk go unasked.
    if not any(ap == d or ap.startswith(d + os.sep) for d in dirs):
        return {"safe": False, "message": f"path is outside the working directory: {ap}"}

    return {"safe": True, "message": ""}
