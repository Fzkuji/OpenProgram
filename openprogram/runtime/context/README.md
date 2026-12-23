# `openprogram/runtime/context/`

> What a model call reads: ``Context`` and the engine that prepares a chat turn.

## Overview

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

## Files in this directory

- **`content.py`** — What the runtime does with a Context on a model request
- **`engine.py`** — ContextEngine
- **`model.py`** — Task-local context content and DAG history selection
- **`past_requests.py`** — What the model was sent for each round of a conversation, read from its record
- **`request_history.py`** — What a request's history costs, kept between the requests of a branch
- **`scope.py`** — Task-local scope that context construction reads
- **`session_database.py`** — session_db
- **`types.py`** — Shared dataclasses for the context-management pipeline

## Sub-packages

- **`compaction/`** — Compaction: fitting a conversation into the model's context window
- **`git/`** — ContextGit
- **`prompt_assembly/`** — What the model is told besides the history: system-prompt components
- **`session_dag/`** — What becomes of the nodes a call can see: rendering them into model
- **`token_accounting/`** — Estimating, budgeting and reporting tokens: token estimates, the

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
