"""Built-in SkillTool — injects a SKILL.md into the model context.

``invoke(name)`` returns the SKILL.md text (including frontmatter)
and writes an invocation trace line to
``~/.openprogram/skills/invoke_log.jsonl``::

    {"ts": 1716624321.123, "skill": "deploy", "source": "user",
     "md_hash": "9a3c..."}
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
from typing import Iterable
import urllib.parse

from .loader import Skill, resolve, text_sha256
from .trust import refusal

_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def _read_skill_text(skill) -> str:
    raw_path = str(getattr(skill, "path", "") or "").strip()
    if not raw_path:
        return str(getattr(skill, "body", "") or "")
    if _URI_SCHEME_RE.match(raw_path):
        if raw_path.lower().startswith("file://"):
            parsed = urllib.parse.urlparse(raw_path)
            local_path = urllib.parse.unquote(parsed.path or "")
            if os.name == "nt" and re.match(r"^/[A-Za-z]:", local_path):
                local_path = local_path[1:]
            p = Path(local_path)
            if p.is_file():
                return p.read_text(encoding="utf-8")
        return str(getattr(skill, "body", "") or "")
    return Path(raw_path).read_text(encoding="utf-8")


def _log_path() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "skills" / "invoke_log.jsonl"


def _append_log(entry: dict) -> None:
    p = _log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def invoke(name: str, project: str | os.PathLike | None = None) -> str:
    """Return the full SKILL.md text for ``name`` and record the call.

    ``name`` may be a full hierarchical path (``research/literature/survey``)
    or any short form the resolver accepts (alias / leaf / suffix /
    unambiguous substring). Ambiguous matches raise
    :class:`AmbiguousSkillError` with the candidate list. ``project`` is the
    folder of the conversation's project, whose skills are looked up too.
    """
    skill = resolve(name, project)
    if skill is None:
        raise KeyError(f"skill not found: {name}")
    return open_skill(skill, query=name)


def open_skill(skill: Skill, *, query: str = "") -> str:
    """The SKILL.md text of ``skill`` as it is now, with the call recorded.

    The text read here is checked against its pin (``trust.py``) even though
    a lookup already leaves out what may not be opened: the file can change
    between the two.
    """
    text = _read_skill_text(skill)
    full_sha = text_sha256(text)
    if why := refusal(skill, full_sha, first_opening=True):
        raise PermissionError(why)
    md_hash = full_sha[:16]
    _append_log({
        "ts": time.time(),
        "skill": skill.name,
        "query": query or skill.name,
        "source": skill.source,
        "md_hash": md_hash,
        "sha256": full_sha,
    })
    return text


def read_trace(name: str | None = None, limit: int = 50) -> list[dict]:
    p = _log_path()
    if not p.exists():
        return []
    lines = p.read_text(encoding="utf-8").splitlines()
    rows: list[dict] = []
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except Exception:
            continue
        if name is not None and row.get("skill") != name:
            continue
        rows.append(row)
        if len(rows) >= limit:
            break
    return rows


class SkillTool:
    """Wrapper exposed as a tool for the model.

    The framework should call ``SkillTool.invoke(name)`` and feed the
    returned string back as an assistant-visible message.
    """

    name = "Skill"
    description = "Load a skill's SKILL.md into context"

    @staticmethod
    def invoke(name: str, project: str | None = None) -> str:
        return invoke(name, project)

    @staticmethod
    def names(project: str | None = None) -> Iterable[str]:
        from .loader import offered_skills
        return [s.name for s in offered_skills(project)]
