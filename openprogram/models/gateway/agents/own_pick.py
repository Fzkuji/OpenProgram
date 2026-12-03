"""A pick of one of an agent's own models in OpenProgram's picker: OpenProgram
steps out of the agent, as Disconnect does, and the agent's own config is set
to that model.

After yetone/magpie's model fields whose ``Set`` takes a value that isn't
magpie's (``internal/agent/craftagents.go``, ``kun.go``, ``hanako.go``,
``grok.go``; MIT License, Copyright (c) yetone): Craft Agents' own
connection, Kun's default provider, OpenHanako's providers and Grok's own
models are offered beside OpenProgram's (``Field(options=…,
with_catalog=True)``), and picking one turns the gateway off for the agent
and selects it there. :func:`attach` gives an agent that hook as
``Agent.pick_own``, which ``engine.connect`` calls with the model picked
before wiring anything: ``True`` means the pick was the agent's own and is
done.
"""
from __future__ import annotations

from typing import Callable, Optional

from .base import Agent


def catalog_ref(value: str) -> bool:
    """Whether ``value`` names one of OpenProgram's enabled models."""
    from ..conversion import enabled_model_refs
    from .model_rows import unprefixed
    ref = unprefixed(value or "")
    try:
        return any(row["id"] == ref for row in enabled_model_refs())
    except Exception:  # noqa: BLE001 - a catalog that can't load names no model
        return False


def attach(agent: Agent, set_own: Callable[[str], None],
           is_own: Optional[Callable[[str], bool]] = None) -> Agent:
    """``agent`` with ``pick_own`` set: a pick ``is_own`` says is the agent's
    own (by default one of its model field's options that isn't one of
    OpenProgram's models) disconnects the agent from the gateway and is then
    set by ``set_own``."""

    def own(value: str) -> bool:
        if is_own is not None:
            return is_own(value)
        field = agent.field("model")
        if field is None or field.options is None or catalog_ref(value):
            return False
        try:
            return any(option[0] == value for option in field.options())
        except Exception:  # noqa: BLE001 - an agent that can't list its models has none to pick
            return False

    def pick(value: str) -> bool:
        if not value or not own(value):
            return False
        from .engine import disconnect
        disconnect(agent.id)
        set_own(value)
        return True

    agent.pick_own = pick  # type: ignore[attr-defined]
    return agent
