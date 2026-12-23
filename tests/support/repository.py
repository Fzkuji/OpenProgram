from __future__ import annotations

from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[2]


def tracked_python_files(root: Path) -> tuple[Path, ...]:
    """Return tracked Python files below a repository-owned directory."""
    relative = Path(root).resolve().relative_to(ROOT)
    result = subprocess.run(
        ["git", "ls-files", "-z", "--", relative.as_posix()],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    paths = (
        ROOT / path.decode()
        for path in result.stdout.split(b"\0")
        if path.endswith(b".py")
    )
    return tuple(path for path in paths if path.is_file())


def tracked_source_files(*folders: str) -> tuple[Path, ...]:
    """Every tracked text file below ``folders`` except the tests, in any language."""
    result = subprocess.run(
        ["git", "grep", "--cached", "-I", "-l", "-z", "", "--", *folders, ":(exclude,glob)**/tests/**"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    paths = (ROOT / path.decode() for path in result.stdout.split(b"\0") if path)
    return tuple(path for path in paths if path.is_file())
