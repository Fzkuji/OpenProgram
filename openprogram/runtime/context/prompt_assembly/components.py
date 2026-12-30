"""Registry-based context assembly (registry of ContextComponents).

Design: docs/reference/design/context/composition.md. Instead of hardcoding
system-prompt blocks in one function, each piece of context is a registered
``ContextComponent`` declaring its layer (L0/L1/L2), in-layer order, an
appearance condition, and a builder. The assembler collects the registered
components for a layer, sorts by order, drops the ones whose condition is
false, builds the rest, and joins them.

Layers:
    L0  system-level  — always present, constant for the whole session
    L1  session/project-level — carried forward; project files + call tree
    L2  task-level — this-call only (situation + current input/output)
"""
from __future__ import annotations

import atexit
from collections import OrderedDict
import contextvars
import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from openprogram.state.memory.policy import MemoryPolicyError
from .environment import _command_shell_note, current_date_note, environment_block, worktree_notice

_log = logging.getLogger(__name__)

Layer = Literal["L0", "L1", "L2"]

# Per-call context: builders that need turn-specific info (e.g. channel) read
# these instead of requiring a signature change.  Set by callers of assemble().
_channel_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_channel_var", default="",
)
# Only a conversation turn sets this (loop_runner): "" for a chat read in the
# App, a channel name when the reply also goes there, None for everything else
# that builds a prompt (Programs, verifiers, sub-agents, accounting).
_chat_delivery_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "_chat_delivery_var", default=None,
)
# Session-dag.md §7: the tool-runtime block, the deferred-tool catalog and the
# plan-mode reminder used to be hand-appended by the dispatcher after calling
# the assembler. They are components like everything else; the per-call inputs
# they need (the resolved tool list, extra working dirs, plan-mode flag) ride
# these contextvars so builder signatures stay single-arg.
_tools_var: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar(
    "_tools_var", default=None,
)
_working_dirs_var: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar(
    "_working_dirs_var", default=None,
)
_plan_mode_var: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_plan_mode_var", default=False,
)
# A conversation's own turn gets the deferred-tool catalog beside its message
# (``turn_context`` section ``deferred_catalog``), not in its prompt.
_catalog_beside_var: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_catalog_beside_var", default=False,
)
# L2 builders describe this one call; what they read about it (the turn's
# surface context, whether its browser tools are on …) rides this var.
_turn_var: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "_turn_var", default=None,
)


@dataclass(frozen=True)
class AssemblyContext:
    """Explicit per-call assembly inputs exposed to prompt component builders."""

    channel: str = ""
    chat_delivery: Optional[str] = None
    tools: Optional[list] = None
    additional_working_dirs: Optional[list] = None
    plan_mode: bool = False
    catalog_beside: bool = False
    turn: Optional[dict] = None


_assembly_ctx_var: contextvars.ContextVar[Optional[AssemblyContext]] = contextvars.ContextVar(
    "_assembly_ctx_var", default=None,
)


def current_assembly_context() -> AssemblyContext:
    """Return the active :class:`AssemblyContext` synchronized with legacy vars."""
    cur = _assembly_ctx_var.get()
    if cur is not None:
        return cur
    return AssemblyContext(
        channel=_channel_var.get(),
        chat_delivery=_chat_delivery_var.get(),
        tools=_tools_var.get(),
        additional_working_dirs=_working_dirs_var.get(),
        plan_mode=_plan_mode_var.get(),
        catalog_beside=_catalog_beside_var.get(),
        turn=_turn_var.get(),
    )


def turn_inputs() -> dict:
    """The inputs of the call whose L2 sections are being built."""
    cur = _assembly_ctx_var.get()
    if cur is not None and cur.turn is not None:
        return dict(cur.turn)
    return dict(_turn_var.get() or {})


def _attr(obj: Any, name: str, default: Any) -> Any:
    """Read ``name`` off an AgentSpec object or a plain dict (webui passes
    profile dicts). Mirrors system_prompt._attr."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


@dataclass(frozen=True)
class ContextComponent:
    """One registered piece of context.

    name       identifier (for debugging / dedup).
    layer      which layer it belongs to (L0/L1/L2).
    order      in-layer sort key — smaller = earlier = more stable (cache).
    condition  returns True when this component should appear this turn.
               Defaults to always-on.
    build      produces the component's text; "" / None ⇒ contributes nothing.
    """
    name: str
    layer: Layer
    order: int
    build: Callable[[Any], Optional[str]]
    condition: Callable[[Any], bool] = field(default=lambda ctx: True)


# Three registries — one per layer. Populated at import time below.
_REGISTRY: dict[Layer, list[ContextComponent]] = {"L0": [], "L1": [], "L2": []}


def register(component: ContextComponent) -> None:
    """Register a component into its layer. Idempotent on name within a layer
    (re-registering the same name replaces the old one — handy for tests)."""
    bucket = _REGISTRY[component.layer]
    for i, existing in enumerate(bucket):
        if existing.name == component.name:
            bucket[i] = component
            return
    bucket.append(component)


def unregister(name: str, layer: Optional[Layer] = None) -> None:
    """Remove a component by name, from one layer or every layer — the
    inverse of :func:`register`, used when a plugin unloads."""
    for key in ([layer] if layer else list(_REGISTRY)):
        _REGISTRY[key][:] = [c for c in _REGISTRY[key] if c.name != name]


def assemble(
    agent: Any,
    layers: list[Layer],
    *,
    channel: str = "",
    tools: Optional[list] = None,
    additional_working_dirs: Optional[list] = None,
    plan_mode: bool = False,
) -> list[str]:
    """Collect → sort by order → filter by condition → build → drop empties.

    Returns the list of non-empty block strings, in order, across the given
    layers (layers are concatenated in the order requested; within each layer
    components are ordered by ``order``).

    ``channel`` / ``tools`` / ``additional_working_dirs`` / ``plan_mode`` are
    exposed to builders via contextvars so existing single-arg builders need
    no signature change."""
    return [text for _name, text in assemble_sections(
        agent, layers, channel=channel, tools=tools,
        additional_working_dirs=additional_working_dirs, plan_mode=plan_mode,
    )]


def assemble_sections(
    agent: Any,
    layers: list[Layer],
    *,
    channel: str = "",
    tools: Optional[list] = None,
    additional_working_dirs: Optional[list] = None,
    plan_mode: bool = False,
    chat_delivery: Optional[str] = None,
) -> list[tuple[str, str]]:
    """:func:`assemble`, with each block paired with its component name."""
    t_asm = _assembly_ctx_var.set(AssemblyContext(
        channel=channel,
        chat_delivery=chat_delivery,
        tools=tools,
        additional_working_dirs=additional_working_dirs,
        plan_mode=plan_mode,
        catalog_beside=_catalog_beside_var.get(),
        turn=_turn_var.get(),
    ))
    token = _channel_var.set(channel)
    t_delivery = _chat_delivery_var.set(chat_delivery)
    t_tools = _tools_var.set(tools)
    t_dirs = _working_dirs_var.set(additional_working_dirs)
    t_plan = _plan_mode_var.set(plan_mode)
    try:
        parts: list[tuple[str, str]] = []
        for layer in layers:
            for comp in sorted(_REGISTRY[layer], key=lambda c: c.order):
                try:
                    if not comp.condition(agent):
                        continue
                    text = comp.build(agent)
                except MemoryPolicyError:
                    raise
                except Exception:
                    _log.warning("context component %s failed", comp.name, exc_info=True)
                    continue
                if text and str(text).strip():
                    parts.append((comp.name, str(text)))
        return parts
    finally:
        _plan_mode_var.reset(t_plan)
        _working_dirs_var.reset(t_dirs)
        _tools_var.reset(t_tools)
        _chat_delivery_var.reset(t_delivery)
        _channel_var.reset(token)
        _assembly_ctx_var.reset(t_asm)


def build_turn_sections(
    agent: Any,
    turn: dict,
    *,
    channel: str = "",
    tools: Optional[list] = None,
) -> str:
    """The L2 (this-call) sections, joined. Builders read ``turn`` through
    :func:`turn_inputs`; the caller appends the text to the call's prompt."""
    turn_copy = dict(turn)
    token = _turn_var.set(turn_copy)
    t_asm = _assembly_ctx_var.set(AssemblyContext(
        channel=channel,
        chat_delivery=_chat_delivery_var.get(),
        tools=tools,
        additional_working_dirs=_working_dirs_var.get(),
        plan_mode=_plan_mode_var.get(),
        catalog_beside=_catalog_beside_var.get(),
        turn=turn_copy,
    ))
    try:
        return _SEPARATOR.join(assemble(agent, ["L2"], channel=channel, tools=tools))
    finally:
        _assembly_ctx_var.reset(t_asm)
        _turn_var.reset(token)


# System prompt: same fence as the legacy _compose

_FENCE_OPEN = ""
_FENCE_CLOSE = ""


_SEPARATOR = "\n\n"
_RECENT_LOCK = threading.Lock()
#: Prompts built recently, by text, with the component behind each block:
#: the turn records these lengths next to the prompt so /context can show
#: the system prompt by component.
_RECENT_SECTIONS: dict[str, list[dict]] = {}
_RECENT_SECTIONS_MAX = 32


class AssembledPrompt(str):
    """System prompt string carrying its own section and part boundaries."""

    _sections: Optional[list[dict]]
    _parts: Optional[list[tuple[str, str]]]

    def __new__(
        cls,
        text: str,
        *,
        sections: Optional[list[dict]] = None,
        parts: Optional[list[tuple[str, str]]] = None,
    ) -> "AssembledPrompt":
        obj = super().__new__(cls, text)
        obj._sections = [dict(row) for row in sections] if sections else None
        obj._parts = list(parts) if parts else None
        return obj


def _section_rows(sections: list[tuple[str, str]]) -> list[dict]:
    return [{"name": name, "chars": len(block)} for name, block in sections]


def _remember_sections(text: str, sections: list[tuple[str, str]]) -> list[dict]:
    rows = _section_rows(sections)
    key = str(text)
    with _RECENT_LOCK:
        _RECENT_SECTIONS.pop(key, None)
        _RECENT_SECTIONS[key] = rows
        while len(_RECENT_SECTIONS) > _RECENT_SECTIONS_MAX:
            _RECENT_SECTIONS.pop(next(iter(_RECENT_SECTIONS)))
    return [dict(row) for row in rows]


def prompt_sections(text: str) -> Optional[list[dict]]:
    """``[{"name", "chars"}]`` for a prompt :func:`build_system_prompt` made
    in this process, in order; None for any other text."""
    inline = getattr(text, "_sections", None)
    if inline:
        return [dict(row) for row in inline]
    with _RECENT_LOCK:
        found = _RECENT_SECTIONS.get(str(text))
        return [dict(row) for row in found] if found else None


#: Prompts a turn composed from a built prompt and text it appended, by
#: text, as ``(name, part)`` pairs that join back to the text.
_RECENT_PARTS: dict[str, list[tuple[str, str]]] = {}


def prompt_parts(text: str) -> Optional[list[tuple[str, str]]]:
    """``text`` cut into the named parts it was composed from in this
    process, joining back to it exactly; None for any other text. The
    prompt-cache check names a changed part by these
    (``models/providers/recording/capture.py``)."""
    inline_parts = getattr(text, "_parts", None)
    if inline_parts is not None:
        return list(inline_parts)
    inline_sections = getattr(text, "_sections", None)
    if inline_sections is not None:
        sections = [dict(r) for r in inline_sections]
    else:
        key = str(text)
        with _RECENT_LOCK:
            composed = _RECENT_PARTS.get(key)
            if composed is not None:
                return list(composed)
            recent_sections = _RECENT_SECTIONS.get(key)
            sections = [dict(r) for r in recent_sections] if recent_sections else None
    if not sections:
        return None
    parts: list[tuple[str, str]] = []
    pos = len(_FENCE_OPEN)
    for index, row in enumerate(sections):
        start = pos if index == 0 else pos - len(_SEPARATOR)
        pos += int(row.get("chars") or 0)
        parts.append((str(row.get("name") or "other"), text[start:pos]))
        pos += len(_SEPARATOR)
    if parts:
        name, first = parts[0]
        parts[0] = (name, text[:len(_FENCE_OPEN)] + first)
        consumed = sum(len(part) for _name, part in parts)
        if consumed < len(text):
            parts.append(("other", text[consumed:]))
    return parts


def remember_composed(parts: list[tuple[str, str]]) -> str:
    """Join ``parts`` into the prompt a turn sends and remember its parts; a
    part named ``base`` that is a built prompt is cut into its sections."""
    named: list[tuple[str, str]] = []
    base_sections: Optional[list[dict]] = None
    for name, part in parts:
        if not part:
            continue
        if name == "base":
            if base_sections is None:
                base_sections = prompt_sections(part)
            built = prompt_parts(part)
        else:
            built = None
        named.extend(built or [(name, part)])
    text = "".join(part for _name, part in named)
    with _RECENT_LOCK:
        _RECENT_PARTS.pop(text, None)
        _RECENT_PARTS[text] = list(named)
        while len(_RECENT_PARTS) > _RECENT_SECTIONS_MAX:
            _RECENT_PARTS.pop(next(iter(_RECENT_PARTS)))
    return AssembledPrompt(text, sections=base_sections, parts=named)


def split_sections(text: str, sections: list[dict]) -> list[tuple[str, str]]:
    """Cut a recorded prompt back into ``(component, block)`` pairs using
    the lengths :func:`prompt_sections` gave. Text past the last section
    (a turn may append to the recorded prompt) comes back as ``other``."""
    out: list[tuple[str, str]] = []
    pos = len(_FENCE_OPEN)
    for row in sections:
        chars = max(0, int(row.get("chars") or 0))
        out.append((str(row.get("name") or "other"), text[pos:pos + chars]))
        pos += chars + len(_SEPARATOR)
    rest = text[pos - len(_SEPARATOR):].strip() if sections else text.strip()
    if rest:
        out.append(("other", rest))
    return out


def _short_repo_map(block: str) -> str:
    """Fit the generated map before its section lengths and cache identity are recorded."""
    body = block.removeprefix("<repo-map>").removesuffix("</repo-map>").strip()
    if len(body) <= 1600:
        return block
    excerpt = body[:1600].rsplit("\n", 1)[0].strip()
    return f"<repo-map>\n{excerpt}\n...\n</repo-map>"


def build_system_prompt(
    agent: Any,
    *,
    channel: str = "",
    tools: Optional[list] = None,
    additional_working_dirs: Optional[list] = None,
    plan_mode: bool = False,
    chat_delivery: Optional[str] = None,
    catalog_beside: bool = False,
    context_window: int | None = None,
) -> str:
    """Compose the system prompt from registered L0 + L1-project components.

    The ONE assembler (dag/overview.md §7): every model call — top-level chat,
    function body, budget accounting — goes through here, so the counted
    string is the wire string.

    ``channel`` (e.g. "telegram", "discord") is threaded through to builders
    that emit platform-specific rendering guidance. ``tools`` drives the
    tool-runtime block and the deferred-tool catalog; ``plan_mode`` appends
    the plan-mode reminder. ``chat_delivery`` marks a conversation turn (see
    ``_chat_delivery_var``); only those are told they are messaging someone.
    ``catalog_beside`` leaves the deferred-tool catalog out: the
    conversation's own turn sends it beside its message instead, so a tool
    that appears or goes never changes the prompt."""
    t_catalog = _catalog_beside_var.set(catalog_beside)
    try:
        from .rollout_port import get_active_rollout_template, render_rollout_template

        sections = assemble_sections(
            agent, ["L0", "L1"],
            channel=channel,
            tools=tools,
            additional_working_dirs=additional_working_dirs,
            plan_mode=plan_mode,
            chat_delivery=chat_delivery,
        )
        if context_window is not None and context_window <= 16_384:
            sections = [(name, _short_repo_map(block) if name == "repo_map" else block)
                        for name, block in sections]
        tpl = get_active_rollout_template()
        if isinstance(tpl, dict):
            raw_body = tpl.get("template_body")
            if isinstance(raw_body, str) and raw_body.strip():
                render_vars: dict[str, Any] = {
                    "agent_id": str(_attr(agent, "id", "") or ""),
                    "agent_name": str(_attr(agent, "name", "") or _attr(agent, "id", "") or ""),
                    "workspace_id": str(_attr(agent, "workspace_id", "") or "default"),
                }
                if isinstance(tpl.get("variables"), dict):
                    render_vars.update(tpl["variables"])
                rendered = render_rollout_template(raw_body, render_vars)
                tpl_mode = str(tpl.get("mode") or tpl.get("template_mode") or "append").strip().lower()
                if tpl_mode == "replace":
                    sections = [("rollout_template", rendered)]
                elif tpl_mode == "prepend":
                    sections = [("rollout_template", rendered), *sections]
                else:
                    sections = [*sections, ("rollout_template", rendered)]
        if not sections:
            return ""
        text = _FENCE_OPEN + _SEPARATOR.join(t for _n, t in sections) + _FENCE_CLOSE
        rows = _remember_sections(text, sections)
        return AssembledPrompt(text, sections=rows)
    except MemoryPolicyError:
        raise
    except Exception:
        _log.warning("build_system_prompt fell back to inline system_prompt", exc_info=True)
        inline = _attr(agent, "system_prompt", "") or ""
        return str(inline).strip()
    finally:
        _catalog_beside_var.reset(t_catalog)


# Builders for the existing 5 blocks (migrated from system_prompt)

_GUIDES = Path(__file__).with_name("guides")


def _build_base(agent: Any) -> str:
    """The base prompt: who the agent is, how it works, what it trusts.

    One file, ``guides/base.md``, in place of the identity line and the
    separate act-don't-describe, per-provider and prompt-injection snippets
    — the shape of Codex's and Claude Code's single base prompt."""
    agent_id = _attr(agent, "id", "") or ""
    identity = _attr(agent, "identity", None)
    name = (_attr(identity, "name", "") or _attr(agent, "name", "")
            or agent_id).strip()
    mentions = _attr(identity, "mention_patterns", None) or []
    text = (_GUIDES / "base.md").read_text(encoding="utf-8")
    return text.format(
        name=name, agent_id=agent_id,
        mentions=(" Users may address you via: " + ", ".join(mentions) + ".") if mentions else "",
    ).strip()


def product_docs_dir() -> Optional[Path]:
    """The documentation site this install ships, as the server's ``/docs``
    serves it; None when the build has none.

    In versioned runtime installs, returns a version-invariant path (such as
    ``<runtime>/docs`` or a ``current`` symlink path) that resolves to the
    live served version's docs so deploys do not invalidate prompt caches."""
    from openprogram.host._platform.served_version import docs_dir
    return docs_dir()


def _build_product_docs(agent: Any) -> str:
    """Where OpenProgram's own documentation is, so a question about the
    product is answered from it, as Pi's prompt points at its bundled docs
    and Claude Code's at its own."""
    site = product_docs_dir()
    if site is None:
        return ""
    return (f"OpenProgram's documentation is on disk at {site}. When asked about OpenProgram itself "
            "(its settings, commands, Programs, models, channels or Apps), read index.html.md there and "
            "the pages it links before answering; do not answer from memory. A link to .../docs/<page>.html "
            "is the file <page>.html.md in that folder.")


def _build_agents_md(agent: Any) -> str:
    """The AGENTS.md chain at the turn's working directory: the global file,
    then the project root down to the working directory (``agents_md``)."""
    from . import agents_md
    return agents_md.system_prompt_block()


def _build_inline(agent: Any) -> str:
    return (_attr(agent, "system_prompt", "") or "").strip()


def _build_output_style(agent: Any) -> str:
    """The active output style's text — how replies should be written.

    ``default`` (and an unknown style name) contributes nothing, so the
    prompt is byte-identical to what it was before styles existed."""
    from openprogram.state.standalone import is_standalone_run
    if is_standalone_run():
        # The output style is the profile owner's choice for their chats.
        return ""
    try:
        from openprogram.state.store.project.current import current_folder
        from openprogram.state.output_style import style_text
        return style_text(project=current_folder()).strip()
    except Exception:
        _log.debug("output style unavailable", exc_info=True)
        return ""


def _build_skills(agent: Any) -> str:
    """The ``<available_skills>`` listing — what this conversation offers its
    Agent (its project's trusted skills among them), one renderer.

    Loader and renderer are the skills extension's (``extension_link``),
    the same pair ``Runtime._skills_block`` calls, so a skill reads
    identically whether the model is in a chat turn or inside an agentic
    function."""
    from openprogram.runtime import extension_link

    try:
        skills = extension_link.offered_skills(agent)
    except Exception:
        _log.warning("skills not listed", exc_info=True)
        return ""
    return extension_link.skills().format_skills_for_prompt(skills).strip("\n") if skills else ""


_FACT_STORE_CACHE_LOCK = threading.Lock()
_FACT_STORE_CACHE: OrderedDict[Path, Any] = OrderedDict()
_FACT_STORE_CACHE_CAP = 16
_FACT_STORE_ATEXIT_REGISTERED = False


def reset_verified_fact_store_cache() -> None:
    """Close and clear pooled ``MemoryFactStore`` read handles."""
    with _FACT_STORE_CACHE_LOCK:
        stores = list(_FACT_STORE_CACHE.values())
        _FACT_STORE_CACHE.clear()
    for st in stores:
        try:
            st.close()
        except Exception:
            _log.debug("fact store close failed", exc_info=True)


def _get_cached_fact_store(db_path: Path, store_cls: Any) -> Any:
    global _FACT_STORE_ATEXIT_REGISTERED
    resolved = db_path.resolve()
    evicted: list[Any] = []
    with _FACT_STORE_CACHE_LOCK:
        cached = _FACT_STORE_CACHE.get(resolved)
        if cached is not None:
            _FACT_STORE_CACHE.move_to_end(resolved)
            return cached
        created = store_cls(resolved)
        _FACT_STORE_CACHE[resolved] = created
        if not _FACT_STORE_ATEXIT_REGISTERED:
            atexit.register(reset_verified_fact_store_cache)
            _FACT_STORE_ATEXIT_REGISTERED = True
        while len(_FACT_STORE_CACHE) > _FACT_STORE_CACHE_CAP:
            _, old = _FACT_STORE_CACHE.popitem(last=False)
            evicted.append(old)
    for old in evicted:
        try:
            old.close()
        except Exception:
            _log.debug("evicted fact store close failed", exc_info=True)
    return created


def _escape_fact_text(text: Any) -> str:
    return (
        str(text or "")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\r", " ")
        .replace("\n", " ")
        .strip()
    )


def _build_verified_facts_block(agent: Any) -> str:
    """Format active citation-backed claims from accessible ``MemoryFactStore`` DBs."""
    try:
        from openprogram.state.memory import policy as mem_policy
        from openprogram.state.memory.facts import MemoryFactStore
        from openprogram.state.paths import get_state_dir
    except Exception:
        return ""

    raw_mem = _attr(agent, "memory", None)
    if isinstance(raw_mem, dict) and raw_mem.get("mode") == "off":
        return ""

    pol = mem_policy.current()
    if pol is None:
        agent_id = str(_attr(agent, "id", None) or "main")
        try:
            pol = mem_policy.resolve(agent_id, agent)
        except Exception:
            if raw_mem is None:
                pol = mem_policy.MemoryPolicy(agent_id=agent_id)
            else:
                return ""
    if pol.mode == "off" or not pol.read_spaces:
        return ""

    db_paths: list[Path] = []
    seen_paths: set[Path] = set()
    for space in pol.read_spaces:
        try:
            candidate = mem_policy.space_path(pol, space) / "facts.db"
        except Exception:
            continue
        if candidate not in seen_paths and candidate.is_file():
            seen_paths.add(candidate)
            db_paths.append(candidate)
    if "global" in pol.read_spaces:
        fallback_db = get_state_dir() / "memory" / "facts.db"
        if fallback_db not in seen_paths and fallback_db.is_file():
            seen_paths.add(fallback_db)
            db_paths.append(fallback_db)

    if not db_paths:
        return ""

    caller_ws = _attr(agent, "workspace_id", None) or getattr(pol, "workspace_id", None)
    caller_ws_str = str(caller_ws).strip() if isinstance(caller_ws, str) and caller_ws.strip() else None

    lines: list[str] = []
    seen_facts: set[str] = set()
    total_chars = 0
    max_chars = 4000
    for db_path in db_paths:
        try:
            store = _get_cached_fact_store(db_path, MemoryFactStore)
            for fact in store.query_facts(active_only=True, min_confidence=0.5, limit=25):
                if fact.fact_id in seen_facts:
                    continue
                meta = getattr(fact, "metadata", None)
                fact_ws = meta.get("workspace_id") if isinstance(meta, dict) else None
                fact_ws_str = str(fact_ws).strip() if isinstance(fact_ws, str) and fact_ws.strip() else None
                if caller_ws_str is None:
                    if fact_ws_str is not None:
                        continue
                elif fact_ws_str is not None and fact_ws_str != caller_ws_str:
                    continue
                seen_facts.add(fact.fact_id)
                cite_suffix = ""
                if fact.citations:
                    c = fact.citations[0]
                    cite_suffix = f" [cite:{_escape_fact_text(c.session_id)}:{_escape_fact_text(c.msg_id)}]"
                line = (
                    f"- [{_escape_fact_text(fact.topic)}/{_escape_fact_text(fact.subject_key)}] "
                    f"{_escape_fact_text(fact.claim)}{cite_suffix}"
                )
                if total_chars + len(line) + 1 > max_chars:
                    break
                lines.append(line)
                total_chars += len(line) + 1
        except Exception:
            _log.debug("MemoryFactStore query failed for %s", db_path, exc_info=True)
        if total_chars >= max_chars:
            break

    if not lines:
        return ""
    return "<verified-facts>\n" + "\n".join(lines) + "\n</verified-facts>"


def _build_memory(agent: Any) -> str:
    from openprogram.state.standalone import is_standalone_run

    if is_standalone_run() and getattr(agent, "memory", None) is None:
        # A script's Agent that names no memory gets none: the profile
        # owner's personal memory is not the script's to read.
        return ""
    mem_block = ""
    try:
        from openprogram.state.memory.policy import prompt_for_agent

        mem_block = prompt_for_agent(agent).strip()
    except Exception as exc:
        from openprogram.state.memory.policy import MemoryPolicyError, require_or_empty

        if isinstance(exc, MemoryPolicyError):
            raise
        require_or_empty(exc)
        # Optional memory may degrade; required memory errors propagate
        # through the assembler and terminate the turn before generation.
        _log.debug("memory system prompt unavailable", exc_info=True)

    facts_block = _build_verified_facts_block(agent)
    parts = [part for part in (mem_block, facts_block) if part]
    return "\n\n".join(parts)


def _build_environment(agent: Any) -> str:
    return environment_block(_tools_var.get(), _working_dirs_var.get(), _channel_var.get())


def _always_on_chat_turn(agent: Any) -> bool:
    """A conversation turn of an always-on Agent."""
    if _chat_delivery_var.get() is None:
        return False
    return bool((_attr(agent, "always_on", None) or {}).get("enabled"))


def _build_messaging(agent: Any) -> str:
    return (_GUIDES / "messaging.md").read_text(encoding="utf-8").strip()


_CHANNEL_NAMES = {
    "telegram": "Telegram", "discord": "Discord", "slack": "Slack", "wechat": "WeChat",
    "feishu": "Feishu", "dingtalk": "DingTalk",
}
_CHANNEL_SURFACE = (
    "This conversation is also delivered to {app} and read in that app. Write standard Markdown, "
    "which is converted for it; this replaces any formatting note above. Keep to one or two sentences "
    "unless asked for more. Never use tables or drawings: write each row as its own line. There are no "
    "buttons here: offer choices as a short numbered list and ask for the number. Do not send the user "
    "to a screen they cannot see from here; give a link, a file or the content itself."
)


def _build_chat_surface(agent: Any) -> str:
    """Comes after ``environment``, whose drawing guide it narrows."""
    delivery = _chat_delivery_var.get()
    if delivery:
        return _CHANNEL_SURFACE.format(app=_CHANNEL_NAMES.get(delivery, delivery.title()))
    if _channel_var.get() == "web" and delivery == "":
        return "Draw only when the user asks or a picture is the answer; this overrides the drawing advice above."
    return ""






# Session-dag.md §7 — blocks the dispatcher used to append by hand after
# calling the assembler. They live here now so the assembler is the single
# producer of the wire system prompt.

def _build_deferred_catalog(agent: Any) -> str:
    """Layer 6 catalog: the deferred tools' names, so the model can discover
    (and ``tool_search``) them even though their schemas aren't shipped.
    Left out of a conversation's own prompt (``catalog_beside``)."""
    tools = _tools_var.get()
    if not tools or _catalog_beside_var.get():
        return ""
    if not any(getattr(t, "name", None) == "tool_search" for t in tools):
        return ""
    from openprogram.runtime import program_host
    program = program_host.host()
    _, deferred = program.split_tools_for_dispatch(list(tools))
    if not deferred:
        return ""
    return program.deferred_catalog_text(deferred) or ""


#: What a tool adds to a prompt of its own when it is offered, by tool
#: name (``register_tool_section``): ``computer_use`` lists what it can
#: operate.
_TOOL_SECTIONS_LOCK = threading.Lock()
_TOOL_SECTIONS: dict[str, Callable[[], str]] = {}


def register_tool_section(tool_name: str, text: Callable[[], str]) -> None:
    """Add ``text()`` to the capabilities of a prompt whose tools offer
    ``tool_name``. The tool's Program registers it when it loads."""
    with _TOOL_SECTIONS_LOCK:
        _TOOL_SECTIONS[tool_name] = text


def _build_tool_sections(agent: Any) -> str:
    """What the offered tools add, for a prompt of its own. A
    conversation's turns get it beside their message instead
    (``catalog_beside``), so connecting a device never changes their prompt."""
    tools = _tools_var.get()
    if not tools or _catalog_beside_var.get():
        return ""
    offered = {getattr(t, "name", None) for t in tools}
    with _TOOL_SECTIONS_LOCK:
        entries = sorted(_TOOL_SECTIONS.items(), key=lambda kv: kv[0])
    parts = []
    for tool_name, text in entries:
        if tool_name not in offered:
            continue
        try:
            parts.append(text())
        except Exception:
            _log.debug("prompt section of %s unavailable", tool_name, exc_info=True)
    return "\n\n".join(part for part in parts if part and part.strip())


_PLAN_MODE_TEXT = (
    "<plan-mode>\n"
    "This conversation is in plan mode: investigate and propose, "
    "but change nothing. Use read-only tools only. Do not edit "
    "files, run shell commands, change configuration or commit. "
    "These limits take priority over every other instruction "
    "until a plan is approved.\n\n"
    "Steps:\n"
    "1. Read the relevant code with read, glob and grep.\n"
    "2. Write a specific plan.\n"
    "3. Send it with `exit_plan_mode(plan=...)`. That call is the "
    "approval request, so do not also ask in your reply.\n\n"
    "After a rejection, change the plan to answer the reason given "
    "and send it again. You stay in plan mode until a plan is "
    "approved.\n"
    "</plan-mode>"
)


def _authoring_guide() -> str:
    """The Program authoring guide on this computer, as a file the agent can read."""
    from openprogram.runtime import interface_link

    try:
        return interface_link.document_file("capabilities/workflows/authoring")
    except Exception:
        return ""


def _sdk_guide() -> str:
    """The standalone SDK guide on this computer, as a file the agent can read."""
    from openprogram.runtime import interface_link

    try:
        return interface_link.document_file("capabilities/agentic-programming/embedding-in-your-own-stack")
    except Exception:
        return ""


def _build_programs(agent: Any) -> str:
    """How the chat agent writes a Program when the user asks for a workflow.

    Only with tools: writing a package needs the file and shell tools."""
    tools = _tools_var.get()
    if not tools:
        return ""
    names = {getattr(t, "name", "") for t in tools}
    from openprogram.state.program_directory import programs_root
    root = programs_root()
    guide = _authoring_guide()
    sdk_guide = _sdk_guide()
    history = ("earlier conversations (`list_agents`, `read_conversation`), "
               if {"list_agents", "read_conversation"} <= names else "earlier conversations, ")
    lines = [
        "<programs>",
        f"The user's Programs are Python packages in {root}/<name>/, each its own Git repository. "
        "An entry becomes a tool once `openprogram programs check <directory>` passes.",
    ]
    if guide:
        lines.append(f"Read the authoring guide at {guide} before writing or changing a Program.")
    if sdk_guide:
        lines.append(
            "When the user asks for standalone LLM-embedded software (such as a Python web app or CLI), "
            "use the primary pattern (`from openprogram import Agent, Context, App, run_scope` with "
            "`tools=`, `response_format=`, `on_stream=`, and `role.choose(...)`, plus "
            "`from openprogram.mcp import connect` for configured MCP servers) and read "
            f"{sdk_guide} first."
        )
    lines += [
        "When the user asks for a workflow or a Program, or sends a recorded demonstration to turn into one:",
        "1. Fill its contract (purpose, inputs, output, effects, failure behavior, tests) from this conversation.",
        f"2. Fill what is still missing from {history}memory, and any recorded demonstration.",
        "3. Ask the user, in one short message, only for what is still missing or ambiguous.",
        "4. Write the package with a test, run `openprogram programs check`, and summarize the steps, "
        "inputs and assumptions.",
        "</programs>",
    ]
    return "\n".join(lines)


def _build_plan_mode(agent: Any) -> str:
    return _PLAN_MODE_TEXT if _plan_mode_var.get() else ""


def _build_capabilities(agent: Any) -> str:
    """What the agent can reach beyond its loaded tools: skills, the
    Program recipe, and the deferred tools it can load by name.

    A script's run lists only its own tools: the installed skills and
    Programs are the profile owner's."""
    from openprogram.state.standalone import is_standalone_run
    owned = () if is_standalone_run() else (_build_skills(agent), _build_programs(agent))
    parts = [part for part in (
        *owned, _build_deferred_catalog(agent), _build_tool_sections(agent),
    ) if part and part.strip()]
    return "\n\n".join(parts)


def _build_mcp_instructions(agent: Any) -> str:
    from openprogram.runtime.context.prompt_assembly import server_instructions

    return server_instructions.block(_tools_var.get() or ())


# The system prompt, top to bottom. Most stable first, so the cached prefix
# survives the longest:
#   L0 — the same in every session of this agent.
#   L1 — this session and project; plan mode at the very end.
register(ContextComponent("base", "L0", 10, _build_base))
# Output style shapes how replies are written; the agent's own instructions
# come after it and win on any conflict.
register(ContextComponent("output_style", "L0", 20, _build_output_style))
# Constant text, so ordinary turns of an always-on chat keep their cache.
register(ContextComponent("messaging", "L0", 25, _build_messaging, _always_on_chat_turn))
register(ContextComponent("product_docs", "L0", 28, _build_product_docs))
register(ContextComponent("inline_prompt", "L0", 30, _build_inline))
register(ContextComponent("environment", "L1", 10, _build_environment))
register(ContextComponent("chat_surface", "L1", 12, _build_chat_surface, _always_on_chat_turn))
_CODING_TOOL_NAMES = frozenset({
    "read", "glob", "grep", "edit", "write", "apply_patch", "repo_code_graph",
})


_REPO_MAP_MAX_ENTRIES = 64
_REPO_MAP_CACHE_LOCK = threading.Lock()
_REPO_MAP_CACHE: OrderedDict[tuple[Any, ...], str] = OrderedDict()


def _current_repo_map_epoch_scope(agent: Any) -> tuple[str, str]:
    """Return ``(session_id, epoch_anchor)`` to freeze ``<repo-map>`` per CLM epoch.

    Within an active conversation epoch, ``<repo-map>`` is pinned byte-for-byte
    until the session starts a new CLM compaction epoch (or a new session begins),
    avoiding mid-epoch L1 KV-cache drift.
    """
    sid = str(_attr(agent, "session_id", "") or "").strip()
    explicit_epoch = str(
        _attr(agent, "epoch_anchor", "") or _attr(agent, "clm_epoch_id", "") or ""
    ).strip()
    head_id: str | None = None

    if not sid:
        try:
            from openprogram.runtime.context.model import Context

            ctx = Context.current()
            if ctx is not None:
                if ctx.session_id:
                    sid = str(ctx.session_id).strip()
                if ctx.head_id:
                    head_id = str(ctx.head_id).strip()
        except Exception:
            _log.debug("failed reading session from Context.current()", exc_info=True)
    if not sid:
        try:
            from openprogram.state.facts.execution import current_session_id

            raw_sid = current_session_id()
            if raw_sid:
                sid = str(raw_sid).strip()
        except Exception:
            _log.debug("failed reading current_session_id for repo_map", exc_info=True)

    if explicit_epoch:
        return sid, explicit_epoch
    if not sid:
        return "", "root"

    try:
        from openprogram.runtime.context import session_database
        from openprogram.runtime.context.prompt_assembly.system_prompt_node import _active_head_id
        from openprogram.state.store.session.reading.one_look import one_reading
        from openprogram.state.store.session.reading.summaries import active_summary_for_chain

        with one_reading():
            store = session_database.turn_store(sid)
            if store is None:
                return sid, "root"
            graph = store.graph(sid)
            if not graph.summaries():
                return sid, "root"
            selected = head_id or _active_head_id(store, sid)
            if not selected:
                return sid, "root"
            conv = getattr(graph, "conversation", None)
            if conv is not None and hasattr(conv, "chain_numbers"):
                chain_ids = [nid for nid, _n in conv.chain_numbers(selected)]
            else:
                from openprogram.state.store.session.reading.visibility import render_spine

                chain_ids = render_spine(graph, selected)
            active = active_summary_for_chain(graph, chain_ids)
            return sid, active.id if active is not None else "root"
    except Exception:
        _log.debug("failed resolving CLM epoch anchor for %s", sid, exc_info=True)
    return sid, "root"


def _store_repo_map_cache(cache_key: tuple[Any, ...], block: str) -> None:
    with _REPO_MAP_CACHE_LOCK:
        _REPO_MAP_CACHE[cache_key] = block
        _REPO_MAP_CACHE.move_to_end(cache_key)
        while len(_REPO_MAP_CACHE) > _REPO_MAP_MAX_ENTRIES:
            _REPO_MAP_CACHE.popitem(last=False)


def _build_repo_map(agent: Any) -> str:
    """Cache-stable PageRank repository symbol summary in L1 when coding tools + workdir are active.

    Never performs a synchronous index refresh on the prompt-assembly critical
    path: cold or warming repositories schedule non-blocking background warmup
    and return ``""``. Once rendered for a session's CLM epoch, the block stays
    frozen for the entire epoch so L1 prompt KV caches never drift mid-epoch.
    """
    import os

    flag = os.environ.get("OPENPROGRAM_AUTO_REPO_MAP", "").strip().lower()
    if flag in {"0", "false", "off"}:
        return ""
    tools = _tools_var.get() or []
    offered = {getattr(t, "name", "") for t in tools}
    if flag != "1" and not (offered & _CODING_TOOL_NAMES):
        return ""

    root: Path | None = None
    extra_dirs = _working_dirs_var.get() or []
    for d in extra_dirs:
        if isinstance(d, (str, Path)) and Path(d).is_dir():
            root = Path(d)
            break
    if root is None:
        raw_wd = _attr(agent, "workdir", None) or _attr(agent, "workspace_dir", None)
        if isinstance(raw_wd, (str, Path)) and str(raw_wd).strip() and Path(raw_wd).is_dir():
            root = Path(raw_wd)
    if root is None:
        try:
            from openprogram.state.worktree.context import current_worktree_path

            wt = current_worktree_path()
            if wt and Path(wt).is_dir():
                root = Path(wt)
        except Exception:
            root = None
    if root is None and flag == "1":
        cwd = Path.cwd()
        if cwd.is_dir():
            root = cwd
    if root is None:
        return ""

    root_resolved = root.resolve()
    try:
        max_toks = max(200, min(2400, int(os.environ.get("OPENPROGRAM_REPO_MAP_MAX_TOKENS", "900"))))
    except (TypeError, ValueError):
        max_toks = 900

    session_id, epoch_anchor = _current_repo_map_epoch_scope(agent)

    raw_focus = _attr(agent, "focus_paths", None) or _attr(agent, "recent_files", None) or ()
    focus_set: set[str] = set()
    if isinstance(raw_focus, (list, tuple, set)):
        for item in sorted(str(x or "").strip() for x in raw_focus if str(x or "").strip()):
            try:
                cand = Path(item)
                resolved_cand = (cand if cand.is_absolute() else (root_resolved / cand)).resolve()
                rel = resolved_cand.relative_to(root_resolved).as_posix()
            except (OSError, ValueError):
                continue
            if rel and rel != ".":
                focus_set.add(rel)
    focus_tuple = tuple(sorted(focus_set)[:12])

    # Inside an active session, freeze per (root, session_id, epoch_anchor) so
    # mid-epoch focus changes or timer ticks never bust the L1 KV prefix cache.
    if session_id:
        cache_key: tuple[Any, ...] = (str(root_resolved), session_id, epoch_anchor, max_toks)
    else:
        cache_key = (str(root_resolved), "", epoch_anchor, focus_tuple, max_toks)

    with _REPO_MAP_CACHE_LOCK:
        cached = _REPO_MAP_CACHE.get(cache_key)
        if cached is not None:
            _REPO_MAP_CACHE.move_to_end(cache_key)
            return cached

    from openprogram.state.code_index_warmup import (
        is_repo_index_warm,
        is_repo_index_warming,
        schedule_repo_index_warmup,
    )
    from openprogram.state.relational import configured_relational_dialect

    if is_repo_index_warming(root_resolved):
        if session_id:
            _store_repo_map_cache(cache_key, "")
        return ""

    is_pg = configured_relational_dialect() == "postgres"
    if not is_pg and not is_repo_index_warm(root_resolved):
        try:
            schedule_repo_index_warmup(root_resolved)
        except Exception:
            _log.debug("repo_map background warmup schedule failed for %s", root_resolved, exc_info=True)
        if session_id:
            _store_repo_map_cache(cache_key, "")
        return ""

    from openprogram.state.code_index import get_pooled_repo_index

    try:
        idx = get_pooled_repo_index(root_resolved, refresh=False)
        if is_pg and not idx.is_warmup_complete():
            try:
                schedule_repo_index_warmup(root_resolved)
            except Exception:
                _log.debug("repo_map background warmup schedule failed for %s", root_resolved, exc_info=True)
            if session_id:
                _store_repo_map_cache(cache_key, "")
            return ""
        rendered = idx.render_repo_map(max_tokens=max_toks, focus_paths=focus_tuple)
    except Exception:
        _log.debug("repo_map L1 build failed for %s", root, exc_info=True)
        return ""

    block = f"<repo-map>\n{rendered}\n</repo-map>" if rendered.strip() else ""
    if block or session_id:
        _store_repo_map_cache(cache_key, block)
    return block


register(ContextComponent("agents_md", "L1", 20, _build_agents_md))
register(ContextComponent("memory", "L1", 30, _build_memory))
# Order 35 in L1 is the conversation package's "open_work" section, which
# it registers on import (openprogram.runtime.conversation.layer_registrations.context_registration).
register(ContextComponent("capabilities", "L1", 40, _build_capabilities))
register(ContextComponent("mcp_instructions", "L1", 45, _build_mcp_instructions))
# Repo map sits after capabilities so edit-driven refreshes never bust the
# agents_md/memory/open_work/capabilities KV prefix.
register(ContextComponent("repo_map", "L1", 85, _build_repo_map))
# No date here: it changes at midnight on its own, so it rides each turn's
# message instead (``current_date_note``, ``context.session_dag.render.turn_block``).
# Plan mode last: it overrides everything above it. Only a turn with a prompt
# of its own has it here; the conversation's own turn gets it beside its
# message (``conversation.session_settings.plan_mode.note_for``), so entering and leaving Plan
# never rebuilds the conversation's prompt.
register(ContextComponent("plan_mode", "L1", 90, _build_plan_mode))


# L2 (task-level, this-call-only) has no components assembled by
# ``build_system_prompt`` (which assembles L0+L1 only); L2 components are
# instead assembled explicitly via ``build_turn_sections()`` and sent alongside
# the turn's user message when appropriate (dag/overview.md §7).


__all__ = [
    "AssembledPrompt",
    "AssemblyContext",
    "ContextComponent",
    "assemble",
    "build_system_prompt",
    "current_assembly_context",
    "current_date_note",
    "prompt_parts",
    "prompt_sections",
    "register",
    "remember_composed",
]
