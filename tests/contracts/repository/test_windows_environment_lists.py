"""Lists of the environment variables a program is started with."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_a_list_with_systemroot_has_systemdrive_too():
    """Windows spells its own folders with %SystemDrive%.

    A program started without it writes a folder of that name, or PowerShell's
    module cache, below the working directory.
    """
    missing = []
    for part in ("openprogram", "scripts", "tests"):
        for path in (ROOT / part).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "systemroot" not in text.lower():
                continue
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                    names = {item.value.upper() for item in node.elts
                             if isinstance(item, ast.Constant) and isinstance(item.value, str)}
                    if "SYSTEMROOT" in names and "SYSTEMDRIVE" not in names:
                        missing.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno}")
    assert not missing, "SYSTEMDRIVE is missing from: " + ", ".join(missing)
