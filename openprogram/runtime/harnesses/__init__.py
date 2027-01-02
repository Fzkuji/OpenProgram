"""Outside coding agents that run a conversation's turns (Codex, Claude Code, DeepSeek Harness, Gemini CLI and Hermes over ACP, any other agent with an ACP server, Antigravity's app or its headless ``agy``, Cursor's CLI).

A conversation whose model belongs to a harness provider (``codex-harness``)
hands each turn to that agent's engine instead of OpenProgram's agent loop:
the agent makes the model calls and runs the tools, OpenProgram streams what
it does, asks the person its approvals and keeps the record.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Protocol

from .acp.agents import BUILT_IN as _ACP_AGENTS, CUSTOM_PREFIX as _CUSTOM_PREFIX
from .capabilities import ENGINES as _ENGINES


class HarnessEngine(Protocol):
    """Runs one turn of a conversation in an outside agent.

    An engine may declare ``keeps_helper_threads_apart = True`` when a helper
    the ``agent`` tool started gets a thread of its own, apart from the branch
    its caller is on: only then may a helper that runs beside the conversation
    (``advance_head=False``) run in it (see ``turn_engine``).
    """

    provider: str
    label: str

    def run_turn(self, *, req: Any, history: list[dict], on_event: Any, cancel_event: Any,
                 assistant_msg_id: Optional[str], ordered_blocks_out: Optional[list[dict]],
                 execution_context: Optional[dict]) -> tuple[str, dict, list[dict]]:
        ...


_loaded: dict[str, HarnessEngine] = {}


def harness_providers() -> tuple[str, ...]:
    return tuple(_ENGINES)


def _registered(provider: Optional[str]) -> bool:
    if provider and provider not in _ENGINES and provider.startswith(_CUSTOM_PREFIX):
        from .acp.agents import sync
        sync()  # an agent the person added, in a process that has not read them yet
    return bool(provider) and provider in _ENGINES


def is_removed_agent(provider: Optional[str]) -> bool:
    """Whether ``provider`` is that of an added ACP agent that was removed: a conversation that ran
    in it still names it."""
    return (bool(provider) and provider.startswith(_CUSTOM_PREFIX) and provider.endswith("-harness")
            and not _registered(provider))


def is_harness_provider(provider: Optional[str]) -> bool:
    """Whether an outside agent runs the turns of ``provider``; one that was removed is still not a
    model provider, and its turn says that it is gone (``execution.ExternalTurn``)."""
    return _registered(provider) or is_removed_agent(provider)


def engine_for(provider: Optional[str]) -> Optional[HarnessEngine]:
    """The engine that runs turns for ``provider``, or None for OpenProgram's own loop."""
    if not _registered(provider):
        return None
    engine = _loaded.get(provider)  # type: ignore[arg-type]
    if engine is None:
        import importlib
        definition = _ENGINES[provider]  # type: ignore[index]
        module = importlib.import_module(f"{__name__}.{definition.module}.engine")
        made = getattr(module, definition.class_name)
        engine = made(definition.agent) if definition.agent else made()
        _loaded[provider] = engine  # type: ignore[index]
    return engine


def split_ref(model_ref: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """``provider/model`` split at the first slash (a harness model id may hold more)."""
    if not model_ref or "/" not in model_ref:
        return None, model_ref
    provider, model = model_ref.split("/", 1)
    return provider, model


#: The harness setting's value for each harness provider (``None`` is OpenProgram's own engine).
HARNESS_IDS: dict[str, str] = {"codex-harness": "codex", "deepseek-harness": "deepseek-harness",
                               "claude-code-harness": "claude-code", "gemini-cli-harness": "gemini-cli",
                               "antigravity-harness": "antigravity", "hermes-harness": "hermes",
                               "cursor-harness": "cursor",
                               **{agent.provider: agent.id for agent in _ACP_AGENTS.values()}}


def provider_of(harness: Optional[str]) -> Optional[str]:
    """The provider id of the harness setting ``harness`` (``codex`` → ``codex-harness``)."""
    if harness and harness.startswith(_CUSTOM_PREFIX):
        provider = f"{harness}-harness"
        return provider if _registered(provider) else None
    return next((provider for provider, name in HARNESS_IDS.items() if name == harness), None)


def branch_setting(req: Any, key: str) -> Any:
    """One stored setting of the branch a turn runs on (``harness_agent``, ``provider_override``)."""
    session_id = req.get("session_id") if isinstance(req, Mapping) else getattr(req, "session_id", None)
    branch_id = req.get("branch_id") if isinstance(req, Mapping) else getattr(req, "branch_id", None)
    if not session_id:
        return None
    try:
        from openprogram.runtime.context.session_database import default_db
        row = default_db().get_session(session_id) or {}
        if branch_id:
            from openprogram.state.store.session.branch_config import config_for_branch
            return config_for_branch(row, branch_id).get(key)
        return row.get(key)
    except Exception:  # noqa: BLE001 - an unreadable setting is an unset one
        return None


def turn_provider(req: Any) -> Optional[str]:
    """The provider a turn runs on: its model override, else the conversation's pin."""
    override = getattr(req, "model_override", None)
    if isinstance(req, Mapping):
        override = req.get("model_override")
    provider, _ = split_ref(override) if isinstance(override, str) else (None, None)
    if provider:
        return provider
    return branch_setting(req, "provider_override")


def _field(req: Any, name: str, default: Any = None) -> Any:
    return req.get(name, default) if isinstance(req, Mapping) else getattr(req, name, default)


def _has_explicit_tool_restriction(tools_override: Any) -> bool:
    if tools_override is None:
        return False
    if isinstance(tools_override, Mapping):
        return not bool(tools_override.get("inherit"))
    return True


#: The source of a helper the ``agent`` tool started (synchronous or as a Job).
HELPER_SPAWN_SOURCE = "agent_spawn"
#: The source of an automated background-job completion notice turn.
JOB_FOLLOWUP_SOURCE = "job_followup"


def _keeps_helper_threads_apart(engine: Any) -> bool:
    """Whether ``engine`` keeps a helper's thread under a key of its own, apart from the branch
    its caller is on (``handoff.thread_key`` stores helper threads under ``agent:<root_msg_id>``)."""
    return bool(getattr(engine, "keeps_helper_threads_apart", False))


def _harness_provider(req: Any) -> Optional[str]:
    """The harness provider ``req`` runs in, or None when the turn stays on OpenProgram's loop.

    A turn with an explicit tool restriction (``tools_override``) stays native,
    which enforces the allowlist.

    A turn that does not advance the head (``advance_head=False``) runs beside the
    conversation the person is on: an always-on check-in, a scheduled run, a
    helper the ``agent`` tool started, an async reply notice to a side/helper
    branch (``source="job_followup"``), or a ``send_message`` delivery to an
    existing helper/branch (``message_origin="agent_delivery"``). Only those
    helper/peer turns reach a harness, and only where the engine keeps helper
    threads apart from the caller's branch thread.
    """
    if _has_explicit_tool_restriction(_field(req, "tools_override")):
        return None
    beside = _field(req, "advance_head", True) is False
    if (
        beside
        and _field(req, "source") not in (HELPER_SPAWN_SOURCE, JOB_FOLLOWUP_SOURCE)
        and _field(req, "message_origin") != "agent_delivery"
    ):
        return None
    provider = turn_provider(req)
    if not is_harness_provider(provider):
        return None
    if beside and not _keeps_helper_threads_apart(engine_for(provider)):
        return None
    return provider


def turn_engine(req: Any) -> Optional[HarnessEngine]:
    """The harness engine a turn runs in, or None (see :func:`_harness_provider`)."""
    provider = _harness_provider(req)
    return engine_for(provider) if provider else None


def runs_in_harness(req: Any) -> bool:
    """Whether ``req`` executes inside an outside harness engine."""
    return _harness_provider(req) is not None


__all__ = [
    "HARNESS_IDS", "HarnessEngine", "branch_setting", "engine_for", "harness_providers",
    "is_harness_provider", "is_removed_agent", "provider_of", "runs_in_harness", "split_ref", "turn_engine", "turn_provider",
]
