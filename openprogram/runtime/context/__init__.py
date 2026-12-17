"""What a model call reads: ``Context`` and the engine that prepares a chat turn.

A program works with :class:`Context` (named content, providers, the history
rule, model and work-folder scope; ``model.py``). A chat turn is prepared by
the context engine: system prompt, history rendering, token budget, compaction
(``engine.py``). Engines are registered by name; ``default`` is the one built
in, and ``context.engine`` in the configuration file names another::

    from openprogram.runtime.context import resolve_engine_for
    engine = resolve_engine_for(agent)
    prep = engine.prepare(agent=..., session=..., history=..., model=..., tools=...)
    if engine.should_auto_compact(prep):
        await engine.compact(agent=..., session_id=..., model=..., on_event=...)
    # ... run the model ...
    engine.after_turn(session_id, usage=usage, prep=prep, on_event=on_event)

The names below load when first used: ``Context`` does not load the engine.

Design: docs/reference/design/context/overview.html (what a request holds),
docs/reference/design/context/compaction.html (when history is summarized),
docs/reference/design/runtime/core-boundary.html (what an engine decides and
what it cannot change).
"""
from __future__ import annotations

_EXPORTS = {
    "Context": "model",
    "DELETE": "model",
    "call_path": "prompt_assembly.program_blocks",
    "program_source": "prompt_assembly.program_blocks",
    "CONTEXT_ENGINE_REGISTRY": "engine",
    "ContextEngine": "engine",
    "DefaultContextEngine": "engine",
    "default_engine": "engine",
    "get_engine": "engine",
    "register_engine": "engine",
    "resolve_engine_for": "engine",
    "estimate_history_tokens": "token_accounting.tokens",
    "estimate_message_tokens": "token_accounting.tokens",
    "real_context_window": "token_accounting.tokens",
    "BudgetAllocation": "types",
    "CompactResult": "types",
    "TurnPrep": "types",
    "UsageState": "types",
    "usage_tracker": "token_accounting.usage",
}

__all__ = [
    "BudgetAllocation",
    "CompactResult",
    "CONTEXT_ENGINE_REGISTRY",
    "Context",
    "ContextEngine",
    "DELETE",
    "DefaultContextEngine",
    "TurnPrep",
    "UsageState",
    "call_path",
    "default_engine",
    "estimate_history_tokens",
    "estimate_message_tokens",
    "get_engine",
    "program_source",
    "real_context_window",
    "register_engine",
    "resolve_engine_for",
    "usage_tracker",
]


def __getattr__(name: str):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib
    loaded = importlib.import_module(f"{__name__}.{module}")
    value = loaded.default_tracker if name == "usage_tracker" else getattr(loaded, name)
    globals()[name] = value
    return value
