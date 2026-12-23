"""The outside agents a conversation's turn can run in, as the conversation
runtime reaches them.

A conversation whose model belongs to a harness provider (Codex, Claude
Code, DeepSeek Harness) hands each turn to that agent's engine
(``openprogram.runtime.harnesses``). The engines sit above the conversation
runtime: they run a turn with its event parsing, working directory and
steering. So the conversation runtime never imports them; this module is the
link between them and imports no part. The runtime's
assembly (``openprogram.runtime.lower_layers``) registers the two questions
it asks when the runtime loads, and each provider imports the harnesses when
it is called.

Without a registered provider no turn runs in an outside agent.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

LINKS = frozenset({
    "turn_engine", "runs_in_harness", "is_harness_provider",
    "compact_thread", "harness_label", "reset_branch",
})

_providers: dict[str, Callable[..., Any]] = {}


def register(**providers: Callable[..., Any]) -> None:
    """Install the harnesses' provider for each named link."""
    unknown = set(providers) - LINKS
    if unknown:
        raise ValueError(f"unknown harness links: {sorted(unknown)}")
    _providers.update(providers)


def turn_engine(req: Any) -> Any:
    """The selected external turn with its capabilities and governed dispatch,
    or None for OpenProgram's own agent loop."""
    provider = _providers.get("turn_engine")
    return provider(req) if provider is not None else None


def runs_in_harness(request: Any) -> bool:
    """Whether the turn this request (a stored turn request) starts runs in an
    outside agent."""
    provider = _providers.get("runs_in_harness")
    return bool(provider(request)) if provider is not None else False


def is_harness_provider(provider: Any) -> bool:
    """Whether ``provider`` names one of the registered external harnesses."""
    fn = _providers.get("is_harness_provider")
    return bool(fn(provider)) if fn is not None else False


def compact_thread(provider: Any, *, session_id: str, branch_id: str,
                   history: list[dict], model_id: Any, on_event: Any,
                   cancel_event: Any) -> Any:
    """Compact an existing external harness thread if its engine supports native compaction."""
    fn = _providers.get("compact_thread")
    if fn is None:
        return None
    return fn(
        provider,
        session_id=session_id,
        branch_id=branch_id,
        history=history,
        model_id=model_id,
        on_event=on_event,
        cancel_event=cancel_event,
    )


def harness_label(provider: Any) -> str:
    """Human-readable label for a registered harness provider."""
    fn = _providers.get("harness_label")
    return str(fn(provider)) if fn is not None else str(provider or "")


def reset_branch(db: Any, session_id: str, provider: str, branch_id: str) -> None:
    """Clear a branch's external thread binding after DAG compaction."""
    fn = _providers.get("reset_branch")
    if fn is not None:
        fn(db, session_id, provider, branch_id)


__all__ = [
    "LINKS",
    "compact_thread",
    "harness_label",
    "is_harness_provider",
    "register",
    "reset_branch",
    "runs_in_harness",
    "turn_engine",
]
