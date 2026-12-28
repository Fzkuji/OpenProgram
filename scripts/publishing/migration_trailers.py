"""Carry the destructive-migration declaration across a squash, without publishing private messages."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys


def _git(*args: str, repo: Path = Path(".")) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def _previous(source: str, parent: str, repo: Path) -> str | None:
    """Only a matching tree on the source's own history can bound the scan."""
    if not parent:
        return None
    fmt = "%T%x00%(trailers:key=Official-Commit,valueonly)%x00%(trailers:key=Local-Source,valueonly)%x00%b"
    tree, official, base, body = _git("log", "-1", f"--format={fmt}", parent, repo=repo).split("\0", 3)
    # A checkout install names dev directly. A downloaded installation names the
    # published commit instead, whose Local-Source is in this checkout's main.
    if official:
        published = official.strip()
        if not _matches(published, tree):
            return None
        base = _git("log", "-1", "--format=%(trailers:key=Local-Source,valueonly)", published)
    elif body.startswith("This computer's "):
        base = body.splitlines()[0].removeprefix("This computer's ")
    base = base.strip()
    if not _matches(base, tree):
        return None
    if subprocess.run(["git", "merge-base", "--is-ancestor", base, source]).returncode:
        return None
    return base


def _matches(commit: str, tree: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        return False
    known = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}"],
                           capture_output=True, text=True)
    return known.returncode == 0 and known.stdout.strip() == tree


def declaration(source: str, parent: str, local_repo: Path | None = None) -> str:
    base = _previous(source, parent, local_repo or Path("."))
    if base == source:
        return ""
    # Follow all parents, as versions.build does. If the previous checkout
    # cannot be identified, scan all reachable commits instead of only HEAD.
    revisions = f"{base}..{source}" if base else source
    values = _git("log", "--format=%(trailers:key=Destructive-Migration,valueonly)", revisions).split()
    if values:
        return " ".join(values) if local_repo else "declared"
    # A shallow boundary can hide a declaration, even on a merged branch.
    return "history-incomplete" if _git("rev-parse", "--is-shallow-repository") == "true" else ""


if __name__ == "__main__":
    marker = declaration(sys.argv[1], sys.argv[2], Path(sys.argv[3]) if len(sys.argv) == 4 else None)
    if marker:
        print(f"Destructive-Migration: {marker}")
