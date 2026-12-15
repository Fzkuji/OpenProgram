"""Check that a Program imports OpenProgram only through public SDK or host_api surfaces.

Usage:
    python -m scripts.programs.check_imports <dir> [<dir> ...]
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import sys

ALLOWED_MODULES = frozenset({
    "openprogram",
    "openprogram.errors",
    "openprogram.mcp",
    "openprogram.programs.host_api",
})

SKIP_DIRS = frozenset({
    ".git",
    ".pytest_cache",
    ".ruff_cache",
    ".runtime",
    ".removed",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
})

REPLACEMENT_HINTS: dict[str, str] = {
    "openprogram.runtime.agent.scopes.state": "from openprogram import check_cancelled  # or host_api.current_runtime",
    "openprogram.runtime.agent.scopes.site": "from openprogram.programs.host_api import add_program_root",
    "openprogram.runtime.agent.runtime.factory": "from openprogram import create_runtime",
    "openprogram.runtime.agent.durable_steps": "from openprogram import step",
    "openprogram.runtime.agent": "from openprogram import Agent  # / agent / create_runtime",
    "openprogram.models.providers.structured_output": "from openprogram import JsonSchemaOutput, StructuredOutputError",
    "openprogram.models.providers.failures.errors": "from openprogram import LLMError",
    "openprogram.models.providers.utils.failures.errors": "from openprogram import LLMError",
    "openprogram.models.usage": "from openprogram.programs.host_api import register_usage_hook",
    "openprogram.host.cancellation": "from openprogram import Cancelled",
    "openprogram.host.sandbox": "from openprogram.programs.host_api import validate_read_path, validate_write_path",
    "openprogram.programs._authoring.testing": "from openprogram import script_roles",
    "openprogram.programs._host.packages": "from openprogram.programs.host_api import load_user_packages",
    "openprogram.runtime.scheduler": "from openprogram.programs.host_api import scheduler_service",
    "openprogram.runtime.scheduler.service": "from openprogram.programs.host_api import scheduler_service",
    "openprogram.runtime.scheduler.time_limits": "from openprogram.programs.host_api import SCHEDULED_RUN_LIMIT_S",
    "openprogram.state.store.project.project_store": "from openprogram.programs.host_api import list_projects",
}


@dataclass(frozen=True)
class Violation:
    file: Path
    line: int
    module: str
    names: tuple[str, ...]
    hint: str = ""

    def format(self, base: Path | None = None) -> str:
        rel = self.file.relative_to(base).as_posix() if base is not None else str(self.file)
        imported = f"{self.module} ({', '.join(self.names)})" if self.names else self.module
        suffix = f"  -> {self.hint}" if self.hint else ""
        return f"{rel}:{self.line}: {imported}{suffix}"


def _hint_for(module: str, names: tuple[str, ...]) -> str:
    if module == "openprogram.runtime.agent" and "llm" in names:
        return "from openprogram import Agent  # or create_runtime"
    if module in REPLACEMENT_HINTS:
        return REPLACEMENT_HINTS[module]
    for prefix, hint in REPLACEMENT_HINTS.items():
        if module.startswith(prefix + "."):
            return hint
    return ("use top-level openprogram, openprogram.errors, openprogram.mcp, "
            "or openprogram.programs.host_api")


def _iter_python_files(root: Path):
    for path in sorted(root.rglob("*.py")):
        if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        yield path


def find_violations(root: Path) -> list[Violation]:
    root = root.resolve()
    violations: list[Violation] = []
    for path in _iter_python_files(root):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                module = node.module or ""
                if module == "openprogram" or not module.startswith("openprogram."):
                    continue
                if module in ALLOWED_MODULES:
                    continue
                names = tuple(alias.name for alias in node.names)
                violations.append(
                    Violation(
                        file=path,
                        line=node.lineno,
                        module=module,
                        names=names,
                        hint=_hint_for(module, names),
                    )
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    module = alias.name
                    if not module.startswith("openprogram.") or module in ALLOWED_MODULES:
                        continue
                    violations.append(
                        Violation(
                            file=path,
                            line=node.lineno,
                            module=module,
                            names=(),
                            hint=_hint_for(module, ()),
                        )
                    )
    return sorted(violations, key=lambda v: (str(v.file), v.line, v.module))


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("usage: python -m scripts.programs.check_imports <dir> [...]", file=sys.stderr)
        return 2
    found_any = False
    for raw in args:
        target = Path(raw).expanduser().resolve()
        if not target.exists():
            print(f"missing path: {raw}", file=sys.stderr)
            return 2
        violations = find_violations(target)
        print(f"=== {raw}: {len(violations)} private import(s) ===")
        for item in violations:
            print(" ", item.format(target))
        if violations:
            found_any = True
    return 1 if found_any else 0


if __name__ == "__main__":
    raise SystemExit(main())
