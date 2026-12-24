"""The files of a project that give instructions once the person trusts them.

``openprogram projects trust`` and ``/api/project-files`` show the same ones:
the project's skills, commands, Agents and output styles. Each kind is found
by the module that reads it; which text counts is decided in one place
(``state.safeguards.project_files``).
"""
from __future__ import annotations

import os
from pathlib import Path

from openprogram.state.safeguards.project_files import ProjectFile


def _skills(folder: Path) -> list[ProjectFile]:
    from openprogram.extensions.skills.loader import all_skills, skill_text

    return [ProjectFile("skill", skill.name, skill.path, skill_text(skill.path), skill.description)
            for skill in all_skills(folder) if skill.source == "project"]


def project_files(folder: str | os.PathLike) -> list[ProjectFile]:
    """Every such file of the project in ``folder``, trusted or not. The home
    folder is no project: what lies there is the person's own."""
    from openprogram.runtime.agent_registry import markdown_imports
    from openprogram.runtime.commands import loader
    from openprogram.state.user import output_style

    folder = Path(folder).resolve()
    if folder == Path.home().resolve():
        return []
    return [*_skills(folder), *loader.project_files(folder),
            *markdown_imports.project_files(folder), *output_style.project_files(folder)]


__all__ = ["project_files"]
