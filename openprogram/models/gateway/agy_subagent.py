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
too, since its requests read the same. A model set that is turned off in
OpenProgram, that OpenProgram does not serve now, or that the request's key
may not use leaves the request on the model asked, and the pick says why
(:func:`pick`, through ``key_scope.key_allows``), as Claude Desktop's
subagent pick does.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

#: agy's row field that holds the model for its subagents.
FIELD = "subagent"

#: Why a request stays on the model asked: the model set isn't served (magpie ``Unserved``).
from .key_scope import DISABLED, UNSERVED  # noqa: E402,F401 - the reasons a pick is kept

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubagentPick:
    """What is done with an agy request on one of its own models (magpie
    ``SubagentPick``): it goes on ``to``, unless ``kept`` says why it stays
    on ``asked``."""

    asked: str
    to: str
    kept: str = ""

    @property
    def moved(self) -> bool:
        return not self.kept


def own_model(name: str) -> bool:
    """``name`` is one of agy's own models as its requests name them: a bare Gemini name,
    never an OpenProgram model, whose id is ``provider/model`` (magpie ``agyOwnModel``)."""
    name = (name or "").strip().removeprefix("models/")
    return name.lower().startswith("gemini-") and "/" not in name


def picked_model() -> str:
    """The model set for agy's subagents while agy is on OpenProgram's gateway,
    served or not; "" for none."""
    from . import stash
    from .agents.engine import strip_ref
    try:
        record = stash.entry("agy")
    except stash.StashUnreadable:
        return ""
    values = (record or {}).get("values") or {}
    if not values.get("model"):
        return ""
    return strip_ref(str(values.get(FIELD) or ""))


def _served(model: str) -> bool:
    from .conversion import enabled_model_refs
    try:
        return any(row["id"] == model for row in enabled_model_refs())
    except Exception:  # noqa: BLE001 - no catalog: nothing to move to
        return False


def subagent_model() -> str:
    """The model picked for agy's subagents while agy is on OpenProgram's gateway, when
    OpenProgram serves it; "" otherwise."""
    target = picked_model()
    return target if target and _served(target) else ""


def pick(name: str, headers: Optional[Any] = None) -> SubagentPick | None:
    """What is done with an agy request naming ``name`` (magpie
    ``agySubagentPick``): ``None`` unless ``name`` is one of agy's own Gemini
    models and a model other than it is set for agy's subagents. ``headers``
    are the request's, which name its key: a model set that is turned off,
    not served, or not the key's keeps the request as asked, with the
    reason. The cheap check comes first: a request on an OpenProgram model
    reads no settings."""
    if not own_model(name):
        return None
    to = picked_model()
    if not to or to == name:
        return None
    from .key_scope import key_allows
    why = key_allows(headers, to)
    if why:
        return SubagentPick(name, to, why)
    return SubagentPick(name, to)


def move(name: str, headers: Optional[Any] = None) -> str:
    """The model an agy request naming ``name`` goes to: the model set for its subagents
    when ``name`` is one of agy's own Gemini models and it may be served on
    the request's key (``headers``), else ``name``; a pick that stays says
    why in the log."""
    found = pick(name, headers)
    if found is None:
        return name
    if not found.moved:
        _log.info("agy request on %s stays: the subagent model %s is set, but %s", name, found.to, found.kept)
        return name
    return found.to
