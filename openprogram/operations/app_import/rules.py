"""What another agent may do without a question, as permission rules here.

Claude Code's rules (``permissions`` in ``settings.json``) and Codex's
(``rules/*.rules``) are translated where a rule here means the same. A rule
that would allow more here than there, or that names something OpenProgram
has no word for, is left out and counted.
"""
from __future__ import annotations

import ast
import itertools
import re
from pathlib import Path
from typing import Any, Iterable

from openprogram.runtime.permissions.claude_rules import claude_rule

#: More than this from one Codex rule is a generated list, not a rule a person reads.
_MAX_FROM_ONE = 24


def translated(rules: Iterable[Any], behavior: str, settings_folder: Path) -> tuple[list[str], int]:
    """The rules here, and how many of ``rules`` have none."""
    kept: list[str] = []
    left = 0
    for rule in rules:
        here = claude_rule(rule, behavior, settings_folder)
        kept += [r for r in here if r not in kept]
        left += not here
    return kept, left


_DECISIONS = {"allow": "allow", "prompt": "ask", "forbidden": "deny"}


def codex_rules(text: str) -> tuple[dict[str, list[str]], int]:
    """The ``prefix_rule(...)`` calls of one ``.rules`` file by behavior, and how many are left out.

    The file is Starlark; its calls are read as Python's grammar reads them
    and never run. Raises ``SyntaxError`` for a file that is neither.
    """
    found: dict[str, list[str]] = {"deny": [], "ask": [], "allow": []}
    left = 0
    for statement in ast.parse(text).body:
        call = statement.value if isinstance(statement, ast.Expr) else None
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != "prefix_rule":
            continue
        try:
            given = {k.arg: ast.literal_eval(k.value) for k in call.keywords if k.arg in ("pattern", "decision")}
        except ValueError:
            left += 1
            continue
        behavior = _DECISIONS.get(given.get("decision", "allow"))
        words = [part if isinstance(part, (list, tuple)) else [part] for part in given.get("pattern") or ()]
        prefixes = [" ".join(map(str, one)) for one in itertools.islice(itertools.product(*words), _MAX_FROM_ONE + 1)]
        # A word with a blank or a quote in it has no spelling in a prefix.
        if not behavior or not words or len(prefixes) > _MAX_FROM_ONE \
                or any(re.search(r"[\s\"'()\\]", str(word)) for part in words for word in part):
            left += 1
            continue
        found[behavior] += [f"bash({prefix}:*)" for prefix in prefixes if f"bash({prefix}:*)" not in found[behavior]]
    return found, left
