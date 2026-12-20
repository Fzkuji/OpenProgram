"""Built-in SkillTool — injects a SKILL.md into the model context.

``invoke(name)`` returns the SKILL.md text (including frontmatter)
and writes an invocation trace line to
``~/.openprogram/skills/invoke_log.jsonl``::

    {"ts": 1716624321.123, "skill": "deploy", "source": "user",
     "md_hash": "9a3c..."}
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Iterable
import urllib.parse

from .loader import get_skill, resolve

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


def invoke(name: str, cwd: str | None = None) -> str:
    """Return the full SKILL.md text for ``name`` and record the call.

    ``name`` may be a full hierarchical path (``research/literature/survey``)
    or any short form the resolver accepts (alias / leaf / suffix /
    unambiguous substring). Ambiguous matches raise
    :class:`AmbiguousSkillError` with the candidate list.
    """
    skill = get_skill(name, cwd=cwd) or resolve(name, cwd=cwd)
    if skill is None:
        raise KeyError(f"skill not found: {name}")
    text = _read_skill_text(skill)
    full_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if skill.source in {"remote-cache", "project"} or skill.source.startswith("openprogram:"):
        from openprogram.state.safeguards.extension_supply_chain import get_extension_supply_chain_store

        pin_mode = os.environ.get("OPENPROGRAM_EXTENSION_PIN_MODE", "strict").strip().lower() or "strict"
        pin_ok, pin_reason = get_extension_supply_chain_store().verify_pin(
            "skill",
            f"{skill.source}:{skill.name}",
            full_sha,
            auto_pin_missing=(skill.source == "remote-cache"),
            source=skill.source,
        )
        if not pin_ok and pin_mode != "warn":
            raise PermissionError(pin_reason)
    md_hash = full_sha[:16]
    _append_log({
        "ts": time.time(),
        "skill": skill.name,
        "query": name,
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
    def invoke(name: str, cwd: str | None = None) -> str:
        return invoke(name, cwd=cwd)

    @staticmethod
    def names(cwd: str | None = None) -> Iterable[str]:
        from .loader import list_skills
        return [s.name for s in list_skills(cwd=cwd)]
