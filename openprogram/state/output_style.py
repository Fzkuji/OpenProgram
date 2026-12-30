"""Output styles: a named block of system-prompt text that shapes how the
model writes its replies.

A style is just markdown. Built-in styles live in ``BUILTIN_STYLES``; user
styles are ``<name>.md`` files discovered the same way skills are — user dir
first, project dir overriding it:

    1. Built-in    — :data:`BUILTIN_STYLES`
    2. User        — ``~/.openprogram/output-styles/<name>.md``
    3. Project     — ``<project>/output-styles/<name>.md``, for a
       conversation of that project and once the person trusts the file
       (``state.safeguards.project_files``)

Later sources win on a name collision, so a user file named ``concise``
replaces the built-in of that name. The file's stem is the style name; its
body (frontmatter stripped) is the text appended to the system prompt.

``default`` is the empty style: it contributes nothing, which is exactly the
behaviour before output styles existed.

The active style is a global preference (``agent.output_style`` in
config.json), like the theme and thinking effort — the assembler receives an
agent profile, not a session handle, so a per-session lookup would need its
own plumbing through every call site.
"""
from __future__ import annotations

import os
from pathlib import Path
import threading

from openprogram.state import paths as state_paths
from openprogram.state.files import frontmatter as _h
from openprogram.state.files.text_encoding import text_or_none
from openprogram.state.safeguards.project_files import ProjectFile

DEFAULT_STYLE = "default"

# Built-in styles. Neutral and professional — these describe output shape,
# not a character. ``default`` is absent on purpose: it means "add nothing".
BUILTIN_STYLES: dict[str, str] = {
    "concise": (
        "## Output style: concise\n\n"
        "Answer in as few words as the question allows. Lead with the result, "
        "then only the detail needed to act on it. Prefer a short sentence or a "
        "small list over a paragraph. Omit preamble, restatement of the "
        "question, and closing summaries."
    ),
    "explanatory": (
        "## Output style: explanatory\n\n"
        "Give the answer, then explain the reasoning behind it. Name the "
        "trade-offs considered and why the chosen approach wins. When touching "
        "code, say what the surrounding code does and how the change fits it. "
        "Depth serves understanding, so skip explanation the reader plainly "
        "already has."
    ),
    "direct": (
        "## Output style: direct\n\n"
        "State conclusions without hedging. Say what is true and what to do. "
        "Skip caveats that do not change the decision. Disagree plainly when "
        "the premise of a question is wrong, and give the correction."
    ),
    "detailed": (
        "## Output style: detailed\n\n"
        "Cover the task thoroughly. Include edge cases, failure modes, and the "
        "assumptions the answer rests on. Structure longer answers with "
        "headings or lists so the reader can navigate them. Completeness is "
        "the goal, but every sentence still has to carry information."
    ),
}


def user_dir() -> Path:
    return state_paths.get_state_dir() / "output-styles"


def _body(text: str) -> str:
    _, body = _h.parse_frontmatter(text)
    return body.strip()


def _style_files(root: Path) -> list[tuple[Path, str]]:
    """Each ``*.md`` file of a folder that holds a style, with its text."""
    try:
        found = sorted(root.glob("*.md")) if root.is_dir() else []
    except OSError:
        return []
    texts = ((md, text_or_none(md)) for md in found)
    return [(md, text) for md, text in texts if text is not None and _body(text)]


def project_files(project: str | os.PathLike) -> list[ProjectFile]:
    """Every style file of a project, trusted or not. A repository can hold
    links: one that leads out of the project is left out."""
    folder = Path(project).resolve()
    return [ProjectFile("output-style", md.stem, str(md.resolve()), text)
            for md, text in _style_files(folder / "output-styles") if md.resolve().is_relative_to(folder)]


_PLUGIN_STYLES_LOCK = threading.RLock()
_PLUGIN_STYLES: dict[tuple[str, str], str] = {}


def register_plugin_style(plugin_name: str, style_name: str, text: str) -> None:
    """Register one plugin-contributed output style (strictly below built-ins, user, and project styles)."""
    pname = str(plugin_name or "").strip()
    sname = str(style_name or "").strip()
    body = str(text or "").strip()
    if not pname or not sname or sname == DEFAULT_STYLE or sname in BUILTIN_STYLES or not body:
        return
    with _PLUGIN_STYLES_LOCK:
        _PLUGIN_STYLES[(pname, sname)] = body


def unregister_plugin_style(plugin_name: str, style_name: str | None = None) -> None:
    """Unregister one or all output styles contributed by *plugin_name*."""
    pname = str(plugin_name or "").strip()
    with _PLUGIN_STYLES_LOCK:
        if style_name is None:
            for key in [k for k in _PLUGIN_STYLES if k[0] == pname]:
                _PLUGIN_STYLES.pop(key, None)
        else:
            _PLUGIN_STYLES.pop((pname, str(style_name).strip()), None)


def list_styles(project: str | os.PathLike | None = None) -> dict[str, str]:
    """Every available style name mapped to its prompt text.

    Precedence (lowest to highest): plugin-contributed styles, built-ins,
    the user's ``*.md`` files, and the trusted ones of ``project`` (a folder).
    ``default`` is always present and always empty.
    """
    styles: dict[str, str] = {}
    with _PLUGIN_STYLES_LOCK:
        plugin_items = sorted(_PLUGIN_STYLES.items())
    for (_plugin, style_name), body in plugin_items:
        if style_name != DEFAULT_STYLE and style_name not in BUILTIN_STYLES and body:
            styles[style_name] = body
    styles.update(BUILTIN_STYLES)
    styles[DEFAULT_STYLE] = ""
    styles.update((md.stem, _body(text)) for md, text in _style_files(user_dir()))
    if project is not None:
        styles.update((file.name, _body(file.text)) for file in project_files(project) if file.refusal is None)
    styles[DEFAULT_STYLE] = ""
    return styles


def get_active_style() -> str:
    """Name of the configured style. Unset or unknown ⇒ ``default``."""
    from openprogram.state.user.config import read_config
    try:
        cfg = read_config()
    except Exception:
        return DEFAULT_STYLE
    agent = cfg.get("agent")
    name = agent.get("output_style") if isinstance(agent, dict) else None
    return str(name).strip() if name and str(name).strip() else DEFAULT_STYLE


def style_text(name: str | None = None, project: str | os.PathLike | None = None) -> str:
    """Prompt text for ``name`` (default: the active style).

    An unknown name resolves to ``""`` rather than raising — a stale config
    entry must not break every turn.
    """
    resolved = name or get_active_style()
    if resolved == DEFAULT_STYLE:
        return ""
    return list_styles(project).get(resolved, "")


__all__ = [
    "BUILTIN_STYLES",
    "DEFAULT_STYLE",
    "get_active_style",
    "list_styles",
    "project_files",
    "register_plugin_style",
    "style_text",
    "unregister_plugin_style",
    "user_dir",
]
