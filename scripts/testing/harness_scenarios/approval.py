"""The approval task starts empty and authorizes two specific writes."""
from collections.abc import Mapping
from pathlib import Path

STAGES = (("first.txt", "first"), ("last.txt", "last"))


def requested_write(request: Mapping, stage: int, root: Path) -> bool:
    if not 0 <= stage < len(STAGES):
        return False
    name, content = STAGES[stage]
    return (request.get("tool") == "write"
            and request.get("working_dir") == str(root.absolute())
            and request.get("args") == {"file_path": name, "content": content})


def project_matches(root: Path, completed: int) -> bool:
    """Allow the runtime's project marker files but no other hidden changes."""
    if root.is_symlink() or not root.is_dir() or not 0 <= completed <= len(STAGES):
        return False
    expected = dict(STAGES[:completed])
    for path in root.iterdir():
        if path.is_symlink():
            return False
        if path.name == ".openprogram":
            if not path.is_dir() or any(
                file.name not in (".gitignore", "project.json") or file.is_symlink() or not file.is_file()
                for file in path.iterdir()
            ):
                return False
            continue
        content = expected.pop(path.name, None)
        if content is None or not path.is_file() or path.read_bytes() != content.encode():
            return False
    return not expected
