"""Which credential a request uses.

Every provider request goes through ``with_credential``
(``models/providers/streaming/credential_failover.py``; ``streaming/stream.py``
wraps every registered adapter in it). It asks :func:`choose` here for the
credential and records what a failure says about it with :func:`mark`,
:func:`block_model` and :func:`succeeded`.

**Which credential.** In order:

1. the credential this conversation is pinned to (the model menu's Key
   submenu). A pinned credential that cannot be used is not replaced: the
   request fails and says so;
2. the credential this conversation is bound to, while it can be used.
   Keeping a conversation on one key keeps the vendor's prompt cache warm
   and its bill on one account;
3. otherwise the provider's strategy picks among the usable ones —
   ``in_order`` (the first in the user's order), ``evenly`` (each in turn)
   or ``least_used`` — and the pick becomes the conversation's binding.

The binding and the pin live in the session's metadata
(``credential_binding`` / ``credential_pin``, ``{provider: credential id}``).
A sub-agent's calls and a Goal's turns use their parent conversation's.

Every change of a credential's state is saved and announced as
``provider.credentials.changed``.
"""
from __future__ import annotations

from collections import OrderedDict
import contextlib
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Optional

from .store import UNCHANGED, canonical_provider, get_store
from .types import (
    STRATEGIES,
    AuthConfigError,
    AuthEvent,
    AuthEventType,
    AuthPoolExhaustedError,
    Credential,
    CredentialPool,
)

_log = logging.getLogger(__name__)

QUOTA_HOLD_MS = 24 * 60 * 60_000
MODEL_BLOCK_MS = 24 * 60 * 60_000
COOLDOWN_BASE_MS = 60_000
COOLDOWN_MAX_MS = 15 * 60_000

BINDING_KEY = "credential_binding"
PIN_KEY = "credential_pin"


def _now_ms() -> int:
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# Usability
# ---------------------------------------------------------------------------

def import_file_missing(cred: Credential) -> bool:
    """An imported sign-in whose external file no longer exists on disk."""
    if cred.kind != "import":
        return False
    from pathlib import Path
    path = (cred.payload.data or {}).get("store_path") if cred.payload else None
    if not path:
        return False
    try:
        return not Path(str(path)).expanduser().exists()
    except OSError:
        return False


def back_at(cred: Credential, model: str = "", now_ms: Optional[int] = None) -> Optional[int]:
    """When ``cred`` can be used for ``model``: ``0`` now, a time in ms, or
    ``None`` when only a person can bring it back (off, invalid, signed out)."""
    now = _now_ms() if now_ms is None else now_ms
    if not cred.enabled or cred.status in ("invalid_key", "needs_login") or import_file_missing(cred):
        return None
    until = cred.cooldown_until_ms if cred.status in ("cooling", "quota") else 0
    blocked = int(cred.blocked_models.get(model) or 0) if model else 0
    later = max(until, blocked)
    return later if later > now else 0


def usable(cred: Credential, model: str = "", now_ms: Optional[int] = None) -> bool:
    return back_at(cred, model, now_ms) == 0


def can_answer(provider: str, model: str) -> bool:
    """Whether a request for ``model`` finds a credential now (a provider without any needs none)."""
    credentials = get_store().get(canonical_provider(provider)).credentials
    return not credentials or any(usable(cred, model) for cred in credentials)


def state_of(cred: Credential, now_ms: Optional[int] = None) -> str:
    """The status as it reads now: a missing import file reads ``no_file``,
    and a cooldown that has passed reads ``ready``."""
    if import_file_missing(cred):
        return "no_file"
    now = _now_ms() if now_ms is None else now_ms
    if cred.status in ("cooling", "quota") and cred.cooldown_until_ms <= now:
        return "ready"
    return cred.status


# ---------------------------------------------------------------------------
# Conversation binding and pin
# ---------------------------------------------------------------------------

_MAX_BINDINGS = 2048
_MAX_ROOTS = 2048
_bindings: OrderedDict[tuple[str, str], str] = OrderedDict()
_bindings_lock = threading.Lock()


def _lru_put(mapping: OrderedDict, key, value, limit: int) -> None:
    mapping[key] = value
    mapping.move_to_end(key)
    while len(mapping) > limit:
        mapping.popitem(last=False)


def conversation_of(session_id: Optional[str]) -> str:
    """The conversation whose pin and binding a call uses.

    The call's own context names it before ``session_id`` does: a call made
    through a ``Runtime`` (a program, an agent method, a sub-agent) carries
    a provider cache key such as ``op-<hash>`` as its ``session_id``, which
    names no conversation. In order: the context's parent conversation, its
    Goal conversation, its session, then ``session_id``; whichever it is,
    a session whose metadata names a parent (a sub-agent's child session)
    is followed up to the conversation at the root."""
    found = ""
    with contextlib.suppress(Exception):
        from .context import call_conversation
        found = call_conversation()
    found = found or session_id or ""
    if not found:
        from .context import get_affinity_key
        found = get_affinity_key() or ""
    return _root_conversation(found)


_roots: OrderedDict[str, str] = OrderedDict()


def _root_conversation(session_id: str) -> str:
    """``session_id``'s top conversation, through the sessions' ``parent_session_id``."""
    if not session_id:
        return ""
    with _bindings_lock:
        held = _roots.get(session_id)
        if held is not None:
            _roots.move_to_end(session_id)
    if held is not None:
        return held
    current, seen = session_id, {session_id}
    for _ in range(16):
        parent = str((_session_meta(current) or {}).get("parent_session_id") or "")
        if not parent or parent in seen:
            break
        seen.add(parent)
        current = parent
    with _bindings_lock:
        _lru_put(_roots, session_id, current, _MAX_ROOTS)
    return current


def _session_meta(session_id: str) -> Optional[dict]:
    if not session_id:
        return None
    try:
        from openprogram.state.store.session import default_store
        return default_store().read_disk_meta(session_id)
    except Exception:
        _log.debug("session %s metadata not read", session_id, exc_info=True)
        return None


def _write_session_map(session_id: str, key: str, provider: str, value: Optional[str]) -> bool:
    """Set (or with ``None`` drop) ``provider`` in the session's ``key`` map,
    under the session's write lock. ``False`` when there is no such session."""
    if _session_meta(session_id) is None:
        return False

    def _set(current: dict) -> dict:
        out = dict(current or {})
        if value:
            out[provider] = value
        else:
            out.pop(provider, None)
        return out

    try:
        from openprogram.state.store.session import default_store
        default_store().update_session_dict(session_id, key, _set)
    except Exception:
        _log.warning("session %s: %s not saved", session_id, key, exc_info=True)
        return False
    return True


def pinned(session_id: str, provider: str) -> str:
    meta = _session_meta(session_id) or {}
    return str((meta.get(PIN_KEY) or {}).get(canonical_provider(provider)) or "")


def bound(session_id: str, provider: str) -> str:
    provider = canonical_provider(provider)
    with _bindings_lock:
        held = _bindings.get((session_id, provider))
        if held is not None:
            _bindings.move_to_end((session_id, provider))
    if held is not None:
        return held
    meta = _session_meta(session_id) or {}
    found = str((meta.get(BINDING_KEY) or {}).get(provider) or "")
    with _bindings_lock:
        _lru_put(_bindings, (session_id, provider), found, _MAX_BINDINGS)
    return found


def bind(session_id: str, provider: str, credential_id: str) -> None:
    if not session_id:
        return
    provider = canonical_provider(provider)
    with _bindings_lock:
        if _bindings.get((session_id, provider)) == credential_id:
            _bindings.move_to_end((session_id, provider))
            return
        _lru_put(_bindings, (session_id, provider), credential_id, _MAX_BINDINGS)
    _write_session_map(session_id, BINDING_KEY, provider, credential_id)


def set_pin(session_id: str, provider: str, credential_id: Optional[str]) -> bool:
    """Pin the conversation to ``credential_id`` (``None``: back to automatic).
    A pin also becomes the binding, so unpinning stays on the same key.

    A composite key ``"<remote_provider>/<orig_provider>"`` pins a specific key
    on a paired remote OpenProgram computer (forwarded via
    ``X-OpenProgram-Credential``); its credential id lives on that computer.
    """
    if "/" in provider:
        remote_pid, _, orig_provider = provider.partition("/")
        remote_key = f"{canonical_provider(remote_pid)}/{canonical_provider(orig_provider)}"
        if not _write_session_map(session_id, PIN_KEY, remote_key, credential_id):
            return False
        return True
    provider = canonical_provider(provider)
    if credential_id and get_store().find(provider, credential_id) is None:
        raise AuthConfigError(
            f"{provider} has no key {credential_id}; set this conversation back to Auto "
            "(credential_id: null) or pick another key", provider_id=provider,
            zh=f"{provider} 没有密钥 {credential_id}；请把这个对话的密钥改回自动（credential_id: null），或选择其他密钥")
    if not _write_session_map(session_id, PIN_KEY, provider, credential_id):
        return False
    if credential_id:
        bind(session_id, provider, credential_id)
    return True


def session_credentials(session_id: str) -> dict:
    """``{"binding": {provider: id}, "pin": {provider: id}}`` of a session."""
    meta = _session_meta(session_id) or {}
    return {"binding": dict(meta.get(BINDING_KEY) or {}), "pin": dict(meta.get(PIN_KEY) or {})}


def forget_bindings() -> None:
    """Drop the in-process binding cache (tests, a provider's list cleared)."""
    with _bindings_lock:
        _bindings.clear()
        _roots.clear()


# ---------------------------------------------------------------------------
# Choosing
# ---------------------------------------------------------------------------

class NoUsableCredential(AuthPoolExhaustedError):
    """No credential of the provider can be used for this request now."""

    def __init__(self, message: str, *, provider_id: str, rows: list[dict],
                 pinned_id: str = "", wait_ms: Optional[int] = None, wait_label: str = "", zh: str = "") -> None:
        super().__init__(message, provider_id=provider_id, zh=zh)
        self.rows = rows
        self.pinned_id = pinned_id
        self.wait_ms = wait_ms
        self.wait_label = wait_label


def _row_state(cred: Credential, model: str, now: int) -> dict:
    when = back_at(cred, model, now)
    state = "off" if not cred.enabled else state_of(cred, now)
    if when and state == "ready":
        # Held for this model only: why, when it is the last thing said about the key.
        why = cred.last_error or {}
        state = _MODEL_STATES.get(why.get("code"), "model_held") if why.get("model") == model else "model_held"
    if state == "quota" and _is_out_of_credit(cred):
        # The key is only tried again after a day: paid credit does not come back by itself.
        state, when = "no_credit", None
    return {"id": cred.id, "label": cred.display_label(), "state": state,
            "back_at": (when / 1000) if when else None,
            "error": (cred.last_error or {}).get("message")}


def _is_out_of_credit(cred: Credential) -> bool:
    from .provider_port import is_billing_exhausted
    return is_billing_exhausted(str((cred.last_error or {}).get("message") or ""))


#: What a hold on one model reads as, by the code of the error that set it.
_MODEL_STATES = {"rate_limit": "cooling", "quota": "quota", "model_not_allowed": "model_blocked"}

_SAID = {
    "cooling": "rate limited",
    "quota": "out of quota",
    "no_credit": "no credit left, top up the account",
    "invalid_key": "key refused",
    "needs_login": "sign in again",
    "no_file": "sign-in file not found",
    "model_blocked": "cannot use this model",
    "model_held": "paused for this model",
    "off": "turned off",
    "failed": "failed just now",
}
_SAID_ZH = {
    "cooling": "达到速率限制",
    "quota": "额度已用尽",
    "no_credit": "余额已用完，需要充值",
    "invalid_key": "密钥被拒绝",
    "needs_login": "需要重新登录",
    "no_file": "找不到登录文件",
    "model_blocked": "不能使用这个模型",
    "model_held": "这个模型暂停使用",
    "off": "已停用",
    "failed": "刚才失败",
}


def _said(state: str) -> str:
    return _SAID.get(state, state)


def _clock(at: float, now_ms: int) -> str:
    """A time as ``14:05``, with its date when that is not today."""
    then = time.localtime(at)
    same_day = then[:3] == time.localtime(now_ms / 1000)[:3]
    return time.strftime("%H:%M" if same_day else "%Y-%m-%d %H:%M", then)


def _unavailable(provider: str, pool: CredentialPool, model: str, *, pinned_id: str = "",
                 exclude: frozenset = frozenset(), agent: str = "") -> NoUsableCredential:
    now = _now_ms()
    rows = [_row_state(c, model, now) for c in pool.credentials]
    for row in rows:
        if row["id"] in exclude and row["state"] == "ready":
            row["state"] = "failed"
    # Every credential back at a known time counts, the one that just
    # failed and was cooled included: with one key, a 429 waits out its
    # cooldown instead of failing the turn. One that failed without a
    # state has no time (``back_at`` 0) and is not waited for.
    waits = [(back_at(c, model, now), c) for c in pool.credentials if back_at(c, model, now) and not (
        c.status == "quota" and _is_out_of_credit(c))]
    wait_ms, wait_label = None, ""
    if waits and not pinned_id:
        soonest, cred = min(waits, key=lambda w: w[0])
        wait_ms, wait_label = soonest - now, cred.display_label()
    from .held_accounts import OWN_AGENT
    pin = next((row for row in rows if row["id"] == pinned_id), None)
    name = pin["label"] if pin else pinned_id
    why, why_zh = (_said(pin["state"]), _SAID_ZH.get(pin["state"], pin["state"])) if pin else ("removed", "已移除")
    if pinned_id and agent == OWN_AGENT:
        head = f"The {provider} key OpenProgram's own requests are set to use " \
               f"({name}) cannot be used now ({why}); they use no other of its keys (the gateway's " \
               "settings, Accounts by agent)."
        head_zh = f"OpenProgram 自己的请求指定使用的 {provider} 密钥（{name}）现在不能使用（{why_zh}）；" \
                  "它们不使用该服务商的其他密钥（见网关设置中的“各 Agent 的账号”）。"
    elif pinned_id and agent:
        head = f"The {provider} key {agent} is set to use ({name}) cannot be " \
               f"used now ({why}); {agent}'s requests use no other " \
               "of its keys (its gateway settings, Accounts by agent)."
        head_zh = f"{agent} 指定使用的 {provider} 密钥（{name}）现在不能使用（{why_zh}）；" \
                  f"{agent} 的请求不使用该服务商的其他密钥（见它的网关设置中的“各 Agent 的账号”）。"
    elif pinned_id:
        head = f"The {provider} key this conversation is pinned to ({name}) " \
               f"cannot be used now ({why}). Set the key back to Auto, or pick another."
        head_zh = f"这个对话固定使用的 {provider} 密钥（{name}）现在不能使用（{why_zh}）。请把密钥改回自动，或选择其他密钥。"
    else:
        # Held for this model alone, another model still answers on the key.
        one_model = model and any(back_at(c, model, now) and not back_at(c, "", now) for c in pool.credentials)
        head = f"No {provider} key can be used for {model} now." if one_model else f"No {provider} key can be used now."
        head_zh = f"现在没有可用于 {model} 的 {provider} 密钥。" if one_model else f"现在没有可用的 {provider} 密钥。"
    states = "; ".join(f"{r['label']}: {_said(r['state'])}" + (f" until {_clock(r['back_at'], now)}"
                       if r["back_at"] else "") for r in rows)
    states_zh = "；".join(f"{r['label']}：{_SAID_ZH.get(r['state'], r['state'])}"
                         + (f"，{_clock(r['back_at'], now)} 恢复" if r["back_at"] else "") for r in rows)
    message = f"{head} {states}." if states else f"{head} Add a key in Settings → Model Services."
    return NoUsableCredential(message, provider_id=provider, rows=rows, pinned_id=pinned_id,
                              wait_ms=wait_ms, wait_label=wait_label,
                              zh=f"{head_zh}{states_zh}。" if states else f"{head_zh}请在“设置 → 模型服务”中添加密钥。")


def choose(provider: str, model: str = "", *, session_id: str = "", record: bool = True,
           exclude: frozenset = frozenset(), effort: str = "") -> Credential:
    """The credential the next request of ``provider`` uses (module docstring).

    ``record`` counts the use, advances ``evenly`` and binds the conversation.
    ``effort``, the reasoning level asked for, puts a sign-in that turned it
    away within the hour after the others (``held_accounts``). An outside
    agent held to one credential of the provider (``held_accounts.holding``)
    is sent on it alone, as a pin. Raises :class:`AuthConfigError` when the
    provider has no credential and :class:`NoUsableCredential` when none can
    be used."""
    from .held_accounts import OWN_AGENT, held as held_to, is_account, takes_effort
    store = get_store()
    provider = canonical_provider(provider)
    pool = store.get(provider)
    if not pool.credentials:
        raise AuthConfigError(f"no credentials for {provider}", provider_id=provider, zh=f"{provider} 没有凭据")
    now = _now_ms()

    def takes(cred: Credential) -> bool:
        return not is_account(cred.kind) or takes_effort(provider, cred.id, model, effort)

    agent, hold = held_to(provider)
    if agent == OWN_AGENT and session_id and pinned(session_id, provider):
        # a conversation's own pin is the user's pick for it, over the one
        # for OpenProgram's requests at large
        hold = ""
    if hold and pool.find(hold) is not None:
        # an outside agent set to this credential: it alone, as a pin
        # (magpie HeldToAgent); one the provider no longer has holds nothing
        cred = pool.find(hold)
        if not usable(cred, model, now) or hold in exclude:
            raise _unavailable(provider, pool, model, pinned_id=hold, exclude=exclude, agent=agent)
        return _record(store, pool, cred, session_id, now) if record else cred
    if session_id:
        pin = pinned(session_id, provider)
        if pin:
            cred = pool.find(pin)
            if cred is None or not usable(cred, model, now) or pin in exclude:
                raise _unavailable(provider, pool, model, pinned_id=pin, exclude=exclude)
            return _record(store, pool, cred, session_id, now) if record else cred
        held = bound(session_id, provider)
        cred = pool.find(held) if held else None
        if cred is not None and held not in exclude and usable(cred, model, now) and takes(cred):
            return _record(store, pool, cred, session_id, now) if record else cred
    candidates = [c for c in pool.credentials if c.id not in exclude and usable(c, model, now)]
    cursor: Optional[int] = None
    if not candidates:
        raise _unavailable(provider, pool, model, exclude=exclude)
    # a sign-in that turned the level away is asked after the others (magpie effortMate)
    candidates = [c for c in candidates if takes(c)] or candidates
    if pool.strategy == "evenly":
        order = [c.id for c in pool.credentials]
        start = pool.cursor % len(order)
        rotated = order[start:] + order[:start]
        cred = next(c for cid in rotated for c in candidates if c.id == cid)
        cursor = (order.index(cred.id) + 1) % len(order)
    elif pool.strategy == "least_used":
        # Today's calls, so a key added later does not take every new
        # conversation until its lifetime count catches up.
        cred = min(candidates, key=lambda c: (c.uses_today, c.last_used_at_ms))
    else:
        cred = candidates[0]
    return _record(store, pool, cred, session_id, now, cursor) if record else cred


def _record(store, pool: CredentialPool, cred: Credential, session_id: str, now: int,
            cursor: Optional[int] = None) -> Credential:
    """Count the use in the provider's usage file (never the secrets file),
    move ``evenly``'s turn and bind the conversation."""
    try:
        store.record_use(pool.provider_id, cred.id, now, cursor=cursor)
    except Exception:
        _log.debug("use of %s not recorded", cred.id, exc_info=True)
    cred.use_count += 1
    cred.uses_today += 1
    cred.last_used_at_ms = now
    bind(session_id, pool.provider_id, cred.id)
    return cred


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------

def _changed(provider: str, credential_id: str, **detail) -> None:
    store = get_store()
    store.emit(AuthEvent(type=AuthEventType.POOL_MEMBER_COOLDOWN, provider_id=provider,
                         credential_id=credential_id, detail=detail))
    store.changed(provider, credential=credential_id)


_URL_SECRET = re.compile(r"(?i)([?&](?:key|api_key|apikey|access_token|token|sig)=)[^&\s\"'<>]+")


def without_secrets(row: Credential, message: str) -> str:
    """``message`` as it may be stored and shown: a provider or proxy that
    echoes the key (in the body, a ``Bearer`` header or a ``?key=`` URL)
    must not put it in a listing, an error card or the transcript."""
    from openprogram.state.secrets.removal import remove_secrets
    text = str(message or "")
    # A refused renewal may echo the refresh token as a refused request does the key.
    for value in (row.payload.auth_value, (row.payload.data or {}).get("refresh_token")):
        value = str(value or "").strip()
        if len(value) >= 8:
            text = text.replace(value, "····" + value[-4:])
    text = _URL_SECRET.sub(lambda m: m.group(1) + "[secret removed]", text)
    return remove_secrets(text)[:300]


def mark(provider: str, credential_id: str, status: str, *, until_ms: int = 0,
         code: str = "", message: str = "", message_zh: str = "") -> Optional[Credential]:
    """Set a credential's status (and how long it lasts) and announce it.
    ``message`` is stored with every secret in it removed, and beside it the
    same in Chinese where there is one. Repeated calls with the same effective
    ``(status, cooldown_until_ms, error code)`` do not emit duplicate events."""
    now = _now_ms()
    effective_until = until_ms if status in ("cooling", "quota") else 0
    effective_code = code or status
    changed_state = False
    existing: Optional[Credential] = None

    def _set(pool: CredentialPool):
        nonlocal changed_state, existing
        row = pool.find(credential_id)
        if row is None:
            return UNCHANGED
        existing = row
        clean_msg = without_secrets(row, message)
        clean_msg_zh = without_secrets(row, message_zh) if message_zh else ""
        prev = row.last_error if isinstance(row.last_error, dict) else {}
        prev_code = prev.get("code")
        prev_msg = prev.get("message")
        prev_msg_zh = prev.get("message_zh") or ""
        changed_state = (
            row.status != status
            or row.cooldown_until_ms != effective_until
            or prev_code != effective_code
        )
        if not changed_state and prev_msg == clean_msg and prev_msg_zh == clean_msg_zh:
            return UNCHANGED
        row.status = status
        row.cooldown_until_ms = effective_until
        row.last_error = {"code": effective_code, "message": clean_msg,
                          **({"message_zh": clean_msg_zh} if clean_msg_zh else {}), "at": now}
        row.updated_at_ms = now
        return row

    cred = get_store().mutate(provider, _set)
    if cred is not None and changed_state:
        _changed(canonical_provider(provider), credential_id, status=status, until_ms=effective_until)
    return cred if cred is not None else existing


def rate_limited(provider: str, credential_id: str, *, sent_at_ms: int,
                 hold_ms: Optional[int] = None, message: str = "", model: str = "") -> None:
    """A 429 for a request sent at ``sent_at_ms``: hold ``model`` on the
    credential, or without one cool the whole credential down.

    ``hold_ms`` is the wait the provider asked for; without one the hold
    doubles with every limit in a row. Requests in flight together are all
    refused by one limit, so only the first report of it counts a strike;
    a later one moves the end only when the provider asks for longer. The
    whole decision is made on the stored row under its lock. A row held for
    a spent quota or a refused key keeps that state. Strikes are counted on
    the credential, whichever model was limited."""
    until = 0

    def _set(pool: CredentialPool):
        nonlocal until
        row, now = pool.find(credential_id), _now_ms()
        if row is None or row.status in ("invalid_key", "needs_login"):
            return UNCHANGED
        ends = row.cooldown_until_ms if row.status in ("cooling", "quota") else 0
        if ends > now and row.status == "quota":
            return UNCHANGED
        if model:
            ends = max(ends, row.blocked_models.get(model) or 0)
        held = ends > now
        if held or sent_at_ms <= row.cooldown_since_ms:
            until = now + hold_ms if hold_ms else 0 if held else now + COOLDOWN_BASE_MS
            if held and until <= ends:
                return UNCHANGED
        else:
            until = now + (hold_ms or min(COOLDOWN_MAX_MS, COOLDOWN_BASE_MS * 2 ** min(row.strikes, 8)))
            row.strikes += 1
            row.cooldown_since_ms = now
        if model:
            _hold_model(row, model, until, "rate_limit", message, now)
            return row
        row.status = "cooling"
        row.cooldown_until_ms = until
        row.last_error = {"code": "rate_limit", "message": without_secrets(row, message), "at": now}
        row.updated_at_ms = now
        return row

    if get_store().mutate(provider, _set) is not None:
        _changed(canonical_provider(provider), credential_id,
                 **({"blocked_model": model} if model else {"status": "cooling", "until_ms": until}))


def _hold_model(row: Credential, model: str, until_ms: int, code: str, message: str, now: int) -> None:
    row.blocked_models = {m: end for m, end in row.blocked_models.items() if end > now} | {model: until_ms}
    row.last_error = {"code": code, "message": without_secrets(row, message), "at": now, "model": model}
    row.updated_at_ms = now


def block_model(provider: str, credential_id: str, model: str, *, until_ms: int = 0,
                code: str = "model_not_allowed", message: str = "") -> None:
    """Hold one model on a credential: refused to it (24 h), or its own quota spent (``until_ms``)."""
    now = _now_ms()

    def _set(row: Credential) -> None:
        _hold_model(row, model, until_ms or now + MODEL_BLOCK_MS, code, message, now)

    if get_store().update(provider, credential_id, _set) is not None:
        _changed(canonical_provider(provider), credential_id, blocked_model=model)


def succeeded(provider: str, credential_id: str) -> None:
    """A reply arrived: a cleared state is saved; repeat strikes start over.
    The error of a model still held on the credential stays: this reply came
    from another one."""
    cred = get_store().find(provider, credential_id)

    def _still_held(row: Credential) -> bool:
        return row.blocked_models.get((row.last_error or {}).get("model") or "", 0) > _now_ms()

    if cred is None or (cred.strikes == 0 and cred.status == "ready"
                        and (not cred.last_error or _still_held(cred))):
        return

    def _clear(row: Credential) -> None:
        row.strikes = 0
        if not _still_held(row):
            row.last_error = None
        if state_of(row) == "ready":
            row.status = "ready"
            row.cooldown_until_ms = 0

    get_store().update(provider, credential_id, _clear)
    get_store().changed(provider, credential=credential_id)


def clear(provider: str, credential_id: str) -> Optional[Credential]:
    """Make a credential usable again (a passing check, a replaced key)."""

    def _clear(row: Credential) -> None:
        row.status = "ready"
        row.cooldown_until_ms = row.cooldown_since_ms = 0
        row.blocked_models = {}
        row.last_error = None
        row.strikes = 0
        row.updated_at_ms = _now_ms()

    cred = get_store().update(provider, credential_id, _clear)
    if cred is not None:
        get_store().changed(provider, credential=credential_id)
    return cred


# ---------------------------------------------------------------------------
# The credential a request is sent with
# ---------------------------------------------------------------------------

@dataclass
class Lease:
    """The credential one request is sent with, as the adapter reads it from
    ``opts.credential``."""

    provider_id: str
    credential_id: str
    label: str
    kind: str
    auth_value: str
    base_url: Optional[str]
    headers: dict


def lease(cred: Credential) -> Lease:
    """``cred`` as one request sends it."""
    from .resolver import resolve_connection
    conn = resolve_connection(cred)
    if conn is None:
        raise AuthConfigError(f"the {cred.provider_id} credential {cred.display_label()} has no usable "
                              "secret", provider_id=cred.provider_id,
                              zh=f"{cred.provider_id} 的凭据 {cred.display_label()} 没有可用的密钥")
    return Lease(
        cred.provider_id,
        cred.id,
        cred.display_label(),
        conn.kind,
        conn.auth_value,
        conn.base_url,
        dict(conn.headers or {}),
    )


__all__ = [
    "BINDING_KEY", "COOLDOWN_BASE_MS", "COOLDOWN_MAX_MS", "Lease", "NoUsableCredential", "PIN_KEY", "STRATEGIES",
    "back_at", "bind", "block_model", "bound", "can_answer", "choose", "clear",
    "conversation_of", "forget_bindings", "import_file_missing", "lease", "mark",
    "pinned", "rate_limited", "session_credentials", "set_pin", "state_of", "succeeded", "usable",
    "without_secrets",
]
