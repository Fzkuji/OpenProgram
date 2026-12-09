"""Unified CLI and stdio MCP server for Auto Research tasks."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

if __name__ == "__main__" and not __package__:
    # Run as a file (`python cli.py`): run this folder's package as a module.
    # Importing openprogram can load an installed auto_research first, so drop
    # any copy already in sys.modules and put this one ahead of it.
    import runpy
    import sys

    _here = Path(__file__).resolve().parent
    sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != _here]
    sys.path.insert(0, str(_here.parent))
    for _name in [m for m in sys.modules if m == "auto_research" or m.startswith("auto_research.")]:
        del sys.modules[_name]
    runpy.run_module("auto_research.cli", run_name="__main__", alter_sys=True)
    raise SystemExit(0)

from openprogram import App
from openprogram.programs.host_api import add_program_root

from . import registry
from .workflow import ENTRY_OPTIONS, auto_research

# Ensure caller docstrings are captured when invoked via standalone CLI or MCP.
add_program_root(Path(__file__).resolve().parent)

_OPTION_DOCS: dict[str, dict[str, str]] = ENTRY_OPTIONS["auto_research"]["input"]
_WORKFLOW_PARAMS = inspect.signature(auto_research).parameters

app = App(
    "auto_research",
    description=(
        "Check research paper readiness and run Auto Research workflows "
        "(survey, ideas, experiments, writing, review, release)."
    ),
)


@app.command(
    always_load=True,
    search_hint="auto_research status overview tasks",
)
def status(paper_dir: str) -> dict[str, Any]:
    """List every Auto Research task, input readiness, and last runs for a paper repo.

    Args:
        paper_dir: Path to the paper's Git repository.
    """
    return json.loads(auto_research(paper_dir, task="status"))


def _build_task_docstring(spec: registry.Task) -> str:
    summary = f"{spec.title} ({spec.phase}): {spec.goal}".strip()
    parts = [summary]
    if spec.brief:
        parts.append(spec.brief)
    args_lines = [
        f"    paper_dir: {_OPTION_DOCS.get('paper_dir', {}).get('description', 'Git repository of the paper.')}",
    ]
    for name in spec.inputs:
        desc = _OPTION_DOCS.get(name, {}).get("description") or f"Optional {name} input."
        args_lines.append(f"    {name}: {desc}")
    parts.append("Args:\n" + "\n".join(args_lines))
    return "\n\n".join(parts)


def _register_task_command(spec: registry.Task) -> None:
    params = [
        inspect.Parameter(
            "paper_dir",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            annotation=str,
        ),
    ]
    annotations: dict[str, Any] = {"paper_dir": str, "return": dict[str, Any]}

    for name in spec.inputs:
        if name in spec.required:
            default = inspect.Parameter.empty
        else:
            default = _WORKFLOW_PARAMS[name].default
        params.append(
            inspect.Parameter(
                name,
                inspect.Parameter.KEYWORD_ONLY if len(params) > 1 else inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=default,
                annotation=str,
            )
        )
        annotations[name] = str

    def _run(paper_dir: str, **kwargs: str) -> dict[str, Any]:
        return json.loads(auto_research(paper_dir, task=spec.name, **kwargs))

    _run.__name__ = spec.name
    _run.__qualname__ = spec.name
    _run.__doc__ = _build_task_docstring(spec)
    _run.__annotations__ = annotations
    _run.__signature__ = inspect.Signature(params, return_annotation=dict[str, Any])  # type: ignore[attr-defined]

    app.add_command(
        _run,
        name=spec.name,
        search_hint=f"{spec.name} {spec.phase} {spec.title}",
    )


for _task in registry.TASKS:
    _register_task_command(_task)


if __name__ == "__main__":
    raise SystemExit(app.run())
