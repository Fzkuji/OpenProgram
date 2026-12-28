"""The credential an outside agent's requests are held to, and the reasoning levels a sign-in turned away.

After yetone/magpie ``internal/gateway/agent_accounts.go`` and
``effort_accounts.go`` (MIT License, Copyright (c) yetone).

**An agent held to one credential.** The gateway names the agent a request
is of (``models/gateway/agent_accounts.py`` keeps which credential of which
provider each agent is set to use) and holds the request to those while it
runs (:func:`holding`). :func:`selection.choose` then sends that provider's
requests on that credential alone: while it rests or is off the request
fails over to the model's fallbacks, never to the provider's other keys,
as magpie's ``HeldToAgent``. A credential the provider no longer has holds
nothing. Every other provider is chosen as before.

**OpenProgram's own requests** (magpie ``OwnAgent``, its "magpie"): every
request not made for an outside agent through the gateway (OpenProgram's
chats and programs, memory, the gateway's own MCP servers' asks and its
own web search for an agent) is held as :data:`OWN_AGENT`, the agent the
usage ledger counts them as, to the credentials picked for it the same way.
A conversation's own pin of a key is the user's choice for that
conversation and is kept over it.

**A level a sign-in turned away.** A plan may not take every reasoning
level its model has (magpie #520: a Free ChatGPT account turns high away
with a 400 that a Plus one beside it answers). The refusal is no fault of
the request: the credential is not cooled down, the next one is asked, and
for an hour (:data:`EFFORT_REMEMBER`) the credential is asked after the
provider's others that may take the level (:func:`takes_effort`). When none
left takes it the caller is told so (:func:`effort_error`), never the level
lowered behind its back. Only a sign-in is held to this, as magpie holds
only an account: a key's refusal is the model's.
"""
from __future__ import annotations

import json
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional

#: How long a refusal of a level is kept: a plan upgraded is asked again after it (magpie ``effortRemember``).
EFFORT_REMEMBER = 3600.0
#: Canonical reasoning effort ladder from weakest to strongest (SSOT shared
#: by auth cooldowns, provider normalization, gateway adapters, and harnesses).
EFFORT_RANK = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
#: The credential kinds that are a key, not a sign-in.
KEY_KINDS = ("api_key", "credential_process")
#: The agent OpenProgram's own requests are held as (magpie ``OwnAgent``), as the usage ledger names them.
OWN_AGENT = "openprogram"
#: Where a provider keeps which of its credentials each agent uses: ``{agent: credential id}`` in its config.
PICKS_KEY = "agent_accounts"

# The agent a request is held as, and its credential of each provider.
_hold: ContextVar[Optional[tuple[str, dict[str, str]]]] = ContextVar("held_accounts", default=None)


@contextmanager
def holding(agent: str, refs: dict[str, str]) -> Iterator[None]:
    """Hold the requests made in this context (and the tasks started from it)
    to ``refs``, ``{provider: credential id}``, as ``agent``'s: an outside
    agent's, even with none picked, so they are never held as OpenProgram's."""
    token = _hold.set((agent, dict(refs)) if agent else None)
    try:
        yield
    finally:
        _hold.reset(token)


def hold_rest(agent: str, refs: dict[str, str]) -> None:
    """Hold the rest of this context as ``agent``'s (magpie ``agentHeld``):
    for a gateway request, whose task's context ends with it, so its
    streamed reply and the tasks it starts are held too."""
    if agent:
        _hold.set((agent, dict(refs)))


def holder() -> str:
    """The outside agent this context's requests are made for; ``""`` for OpenProgram's own."""
    hold = _hold.get()
    return hold[0] if hold else ""


def held(provider: str) -> tuple[str, str]:
    """``(agent, credential id)`` this context holds ``provider``'s requests
    to; ``("", "")`` for none. Outside an agent's request it is
    OpenProgram's own pick of ``provider``, when there is one."""
    hold = _hold.get()
    if hold is None:
        ref = pick_of(provider, OWN_AGENT)
        return (OWN_AGENT, ref) if ref else ("", "")
    agent, refs = hold
    ref = refs.get(provider, "")
    return (agent, ref) if ref else ("", "")


def picks(provider: str) -> dict[str, str]:
    """``{agent: credential ref}`` of ``provider``, as kept in its config
    (read through ``provider_port``: the providers' settings sit above)."""
    from .provider_port import provider_settings
    raw = provider_settings(provider).get(PICKS_KEY)
    if not isinstance(raw, dict):
        return {}
    return {str(k).strip().lower(): str(v).strip() for k, v in raw.items()
            if str(k).strip() and isinstance(v, str) and v.strip()}


def credential_ref(provider: str, ref: str) -> str:
    """``ref``, a credential's id, label or email, as ``provider``'s credential
    id; ``""`` for none it has."""
    if not ref:
        return ""
    from .store import canonical_provider, get_store
    creds = list(get_store().get(canonical_provider(provider)).credentials)
    for cred in creds:
        if cred.id.lower() == ref.lower():
            return cred.id
    for cred in creds:
        names = {str(cred.label or ""), str(cred.identity.get("email") or ""), cred.display_label()}
        if ref.lower() in {n.lower() for n in names if n}:
            return cred.id
    return ""


def pick_of(provider: str, agent: str) -> str:
    """The credential id of ``provider`` that ``agent`` is set to use; ``""``
    for none, or one the provider no longer has."""
    ref = picks(provider).get((agent or "").strip().lower(), "")
    return credential_ref(provider, ref) if ref else ""


# Levels turned away (magpie effort_accounts.go)

_refusals: dict[tuple[str, str, str], tuple[list[str], list[str], float]] = {}
_lock = threading.Lock()


def is_account(kind: str) -> bool:
    """A sign-in, whose plan may hold its models to some levels."""
    return kind not in KEY_KINDS


def note_effort_refused(provider: str, credential: str, model: str, effort: str, takes: list[str],
                        now: Optional[float] = None) -> None:
    """Remember ``credential`` turning ``effort`` away on ``model``, with the
    levels it said it takes (magpie ``noteEffortRefused``)."""
    now = time.time() if now is None else now
    key = (provider, credential, model)
    with _lock:
        refused, said, at = _refusals.get(key, ([], [], 0.0))
        if now - at > EFFORT_REMEMBER:
            refused, said = [], []
        refused = refused if effort in refused else [*refused, effort]
        _refusals[key] = (refused, list(takes) or said, now)


def takes_effort(provider: str, credential: str, model: str, effort: str, now: Optional[float] = None) -> bool:
    """Whether ``credential`` may be asked for ``effort`` on ``model``, as far
    as is known (magpie ``takesEffort``): not when it turned the level away
    within the hour, or said which it takes and that is not one."""
    if not effort:
        return True
    now = time.time() if now is None else now
    with _lock:
        found = _refusals.get((provider, credential, model))
    if found is None or now - found[2] > EFFORT_REMEMBER:
        return True
    refused, said, _ = found
    return effort not in refused and (not said or effort in said)


def refused_efforts(provider: str, credential: str, now: Optional[float] = None) -> dict[str, list[str]]:
    """The levels ``credential`` turned away within the hour, by model."""
    now = time.time() if now is None else now
    with _lock:
        return {model: list(refused) for (pid, cid, model), (refused, _, at) in _refusals.items()
                if pid == provider and cid == credential and now - at <= EFFORT_REMEMBER}


def forget_effort_refusals() -> None:
    """Forget every refusal (tests)."""
    with _lock:
        _refusals.clear()


# OpenAI's "Unsupported value: 'high' is not supported with the 'gpt-6-luna'
# model. Supported values are: …"
_UNSUPPORTED = re.compile(r"(?i)unsupported value:?\s*['\"`]?([a-z]+)['\"`]?\s+is not supported")
_NAMED = re.compile(r"(?i)reasoning[._ ]?effort")
_DENIED = re.compile(r"(?i)not supported|unsupported|not available|isn'?t available|not allowed|invalid value"
                     r"|upgrade|your plan")
_SUPPORTED = re.compile(r"(?i)supported values are:?\s*([^.]*)")
_QUOTED = re.compile(r"['\"`]([a-z]+)['\"`]")


def effort_refused(text: str, sent: str) -> tuple[list[str], bool]:
    """A vendor's 400 read as the level sent turned away, and the levels it
    says it takes (magpie ``effortRefused``). A refusal of another field's
    value (text.verbosity's 'high') is not one. ``sent`` is the level the
    request asked for; the vendor names the level as its API spells it."""
    if not sent or not text:
        return [], False
    start = text.find("{")
    if start >= 0:
        try:
            doc = json.loads(text[start:text.rfind("}") + 1])
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            error = doc.get("error") if isinstance(doc.get("error"), dict) else {}
            param = str(error.get("param") or doc.get("param") or "")
            if param and not _NAMED.search(param):
                return [], False
    match = _UNSUPPORTED.search(text)
    if match is not None:
        level = match.group(1).lower()
        # the level as the API spells it may differ from the one asked
        # (xhigh sent as high): the text then names the reasoning effort
        if level not in EFFORT_RANK or (level != sent.lower() and not _NAMED.search(text)):
            return [], False
    elif not (_NAMED.search(text) and _DENIED.search(text)):
        return [], False
    takes: list[str] = []
    supported = _SUPPORTED.search(text)
    if supported is not None:
        for level in _QUOTED.findall(supported.group(1)):
            level = level.lower()
            if level in EFFORT_RANK and level not in takes:
                takes.append(level)
    return takes, True


def effort_error(label: str, effort: str, model: str, takes: list[str], vendor: str = "") -> tuple[str, str]:
    """What the caller is told when the credentials left turned the level away
    and none that takes it could answer (magpie ``effortError``), in English and in Chinese."""
    return (f"{label} doesn't take reasoning effort {effort!r} on {model}"
            + (f" (it takes {', '.join(takes)})" if takes else "")
            + ", and no other account that does could answer; pick a lower effort or another account"
            + (f": {vendor}" if vendor else ""),
            f"{label} 在 {model} 上不支持思考强度 {effort!r}"
            + (f"（支持 {'、'.join(takes)}）" if takes else "")
            + "，并且支持它的其他账号都无法回答；请选择较低的思考强度或其他账号"
            + (f"：{vendor}" if vendor else ""))


__all__ = ["EFFORT_RANK", "EFFORT_REMEMBER", "effort_error", "effort_refused", "forget_effort_refusals", "held",
           "holding", "is_account", "note_effort_refused", "refused_efforts", "takes_effort"]
