"""Antigravity CLI's subagents and swarm workers moved onto the model set for its subagents.

After yetone/magpie ``internal/gateway/agy_subagent.go`` and ``agySubagentField``
in ``internal/agent/agy.go`` (MIT License, Copyright (c) yetone). On
OpenProgram's gateway agy's lead runs on a custom model, named by its
OpenProgram id (``provider/model``), but its subagents' tiers and swarm
workers can name only agy's built-in Gemini models, which reach the gateway
by their bare names (``invoke_subagent``'s flash as ``gemini-3.8-flash``, pro
as ``gemini-4-argon``, a swarm worker as ``gemini-4-hydrogen``; agy 1.5.19),
with the level a swarm model carries sent as the request's
``thinkingLevel``. agy has no setting that maps them, so the model is picked
in agy's row (its ``subagent`` field) and read on each request: such a
request goes to it, its thinking level with it, and needs no restart of agy.
A lead the person put on one of agy's own models with ``/model`` goes there
too, since its requests read the same. A model set that OpenProgram does not
serve now leaves the request as asked.
"""
from __future__ import annotations

#: agy's row field that holds the model for its subagents.
FIELD = "subagent"


def own_model(name: str) -> bool:
    """``name`` is one of agy's own models as its requests name them: a bare Gemini name,
    never an OpenProgram model, whose id is ``provider/model`` (magpie ``agyOwnModel``)."""
    name = (name or "").strip().removeprefix("models/")
    return name.lower().startswith("gemini-") and "/" not in name


def subagent_model() -> str:
    """The model picked for agy's subagents while agy is on OpenProgram's gateway, when
    OpenProgram serves it; "" otherwise."""
    from . import stash
    from .agents.engine import strip_ref
    try:
        record = stash.entry("agy")
    except stash.StashUnreadable:
        return ""
    values = (record or {}).get("values") or {}
    target = strip_ref(str(values.get(FIELD) or ""))
    if not target or not values.get("model"):
        return ""
    from .conversion import enabled_model_refs
    try:
        served = {row["id"] for row in enabled_model_refs()}
    except Exception:  # noqa: BLE001 - no catalog: nothing to move to
        return ""
    return target if target in served else ""


def move(name: str) -> str:
    """The model an agy request naming ``name`` goes to: the model set for its subagents
    when ``name`` is one of agy's own Gemini models, else ``name`` (magpie
    ``agySubagentPick``). The cheap check comes first: a request on an OpenProgram model
    reads no settings."""
    if not own_model(name):
        return name
    return subagent_model() or name
