"""Unified Agent Communication Bus core.

Canonical addressing, caller authentication, cycle/budget guards, permission
narrowing (``MODE_RANK`` / ``stricter_mode``), and message delivery shared by:
  * native OpenProgram tools (``send_message``),
  * dynamic per-turn harness MCP (``openprogram_conversation``),
  * static decoupled harness MCP (``openprogram-sessions``) and headless CLI,
  * multi-agent Rooms (``@role`` / ``<room>:@<role>``) and paired computers
    (``<machine_id>:<target>`` via :mod:`.remote_port`).

Layering contract: lives inside ``openprogram.runtime.conversation.peer_agents``
and never imports ``openprogram.interfaces``, ``openprogram.programs``,
``openprogram.operations``, ``openprogram.extensions``, or
``openprogram.runtime.harnesses`` (external harness checks go through
``openprogram.runtime.harness_link``).
"""
from __future__ import annotations

from collections.abc import Mapping
import contextlib
from dataclasses import dataclass, field
import logging
import os
import re
import secrets
import threading
import time
import uuid
from typing import Any

from openprogram.runtime.permissions.delegation import MODE_ORDER, stricter_mode
from openprogram.state.authority import AuthorityTier, normalize_authority, sanitize_speaker_display

from . import remote_port
from .addressing import (
    HARNESS_SESSION_SOURCES,
    AddressRefused,
    _normalize_existing_target,
    _parse_to,
    _session_meta,
    addressable_conversation,
    agents_named,
    parse_machine_target,
    parse_role_target,
    resolve_conversation,
    resolve_existing_target,
)
from .delivery import (
    bind_recipient_session,
    normalize_harness_name,
    resolve_session_harness,
    target_label,
)

_log = logging.getLogger(__name__)

MODE_RANK: dict[str, int] = {mode: idx for idx, mode in enumerate(MODE_ORDER)}

_KNOWN_EXTERNAL_HARNESSES = frozenset({
    "codex",
    "claude-code",
    "antigravity",
    "cursor",
    "gemini-cli",
    "deepseek-harness",
    "hermes",
})

_RETURN_FIELDS = ("provider_override", "model_override", "thinking_effort")


@dataclass(frozen=True)
class CallerContext:
    """Verified identity, chain state, and permission ceiling of a bus caller."""

    session_id: str = ""
    branch_id: str = ""
    turn_id: str = ""
    job_id: str = ""
    agent_id: str = "main"
    harness: str = "openprogram"
    permission_mode: str | None = None
    chain_messages: int = 0
    chain_generations: int = 0
    chain_ancestors: tuple[str, ...] = ()
    authority: dict[str, Any] = field(default_factory=dict)
    local: bool = True
    source: str = "unbound"

    @property
    def authority_tier(self) -> AuthorityTier:
        if self.authority.get("authority_tier") == "owner":
            return "owner"
        return "paired"


# ---------------------------------------------------------------------------
# Ephemeral per-turn / subprocess bus token registry
# ---------------------------------------------------------------------------

_token_lock = threading.RLock()
_bus_tokens: dict[str, dict[str, Any]] = {}


def _prune_expired_tokens_locked(now: float) -> None:
    expired = [tok for tok, rec in _bus_tokens.items() if float(rec.get("expires_at") or 0.0) <= now]
    for tok in expired:
        _bus_tokens.pop(tok, None)


def mint_bus_token(
    session_id: str,
    branch_id: str = "",
    turn_id: str = "",
    job_id: str = "",
    ttl_s: float = 7200,
) -> str:
    """Mint an ephemeral token binding an out-of-process harness turn to ``session_id``."""
    sid = (session_id or "").strip()
    if not sid:
        raise ValueError("session_id is required to mint a bus token")
    ttl = max(0.0, float(ttl_s))
    now = time.monotonic()

    from openprogram.runtime.jobs.chain_budgets import (
        current_chain_ancestors,
        current_chain_generations,
        current_chain_messages,
    )

    cur_job = (job_id or "").strip()
    if not cur_job:
        with contextlib.suppress(Exception):
            from openprogram.runtime.jobs.runner import _current_job_id
            cur_job = str(_current_job_id.get() or "")

    cur_turn = (turn_id or "").strip()
    if not cur_turn:
        with contextlib.suppress(Exception):
            from openprogram.state.store import _current_turn_id
            cur_turn = str(_current_turn_id.get() or "")

    token = f"opbus_{secrets.token_urlsafe(24)}"
    record: dict[str, Any] = {
        "session_id": sid,
        "branch_id": (branch_id or "").strip(),
        "turn_id": cur_turn,
        "job_id": cur_job,
        "issued_at": time.time(),
        "expires_at": now + ttl,
        "chain_messages": int(current_chain_messages() or 0),
        "chain_generations": int(current_chain_generations() or 0),
        "chain_ancestors": tuple(current_chain_ancestors() or ()),
    }
    with _token_lock:
        _prune_expired_tokens_locked(now)
        _bus_tokens[token] = record
    return token


def verify_bus_token(token: str) -> dict[str, Any] | None:
    """Verify ``token`` and return its bound metadata dict, or ``None`` if invalid/expired."""
    raw = (token or "").strip()
    if not raw:
        return None
    now = time.monotonic()
    with _token_lock:
        _prune_expired_tokens_locked(now)
        rec = _bus_tokens.get(raw)
        if rec is None:
            return None
        if float(rec.get("expires_at") or 0.0) <= now:
            _bus_tokens.pop(raw, None)
            return None
        return dict(rec)


def revoke_bus_token(token: str) -> bool:
    """Revoke ``token`` immediately; returns True if an active token was removed."""
    raw = (token or "").strip()
    if not raw:
        return False
    with _token_lock:
        return _bus_tokens.pop(raw, None) is not None


# ---------------------------------------------------------------------------
# Caller identity & authority resolution
# ---------------------------------------------------------------------------


def _safe_principal_id() -> str:
    """Return the profile owner principal when initialized, else the process principal."""
    from openprogram.runtime.permissions.authority import (
        _owner_path,
        owner_principal_id,
        process_owner_principal_id,
    )

    with contextlib.suppress(Exception):
        if _owner_path().exists():
            return owner_principal_id()
    return process_owner_principal_id()


def _build_peer_authority(
    *,
    tier: AuthorityTier,
    speaker_kind: str,
    speaker_id: str,
    speaker_display: str,
    principal_id: str | None = None,
) -> dict[str, Any]:
    return {
        "speaker_kind": str(speaker_kind or "runtime"),
        "speaker_id": str(speaker_id or "bus/peer"),
        "speaker_display": sanitize_speaker_display(str(speaker_display or speaker_id or "peer")),
        "principal_id": str(principal_id or _safe_principal_id()),
        "authority_tier": "owner" if tier == "owner" else "paired",
        "interaction": "non-interactive",
    }


def _session_permission_mode(db: Any, sid: str, row: dict[str, Any] | None = None, branch_id: str = "") -> str | None:
    """Read a session branch's configured permission_mode from O(1) metadata without opening DAG nodes."""
    from openprogram.runtime.permissions.modes import normalize_permission

    meta = row if isinstance(row, dict) else (_session_meta(db, sid) or {})
    bid = branch_id or str(meta.get("active_branch_id") or "")
    with contextlib.suppress(Exception):
        from openprogram.state.store.session.branch_config import config_for_branch

        cfg = config_for_branch(meta, bid or None)
        mode = normalize_permission(cfg.get("permission_mode"))
        if mode:
            return mode
    return normalize_permission(meta.get("permission_mode"))


def _active_delivery_job_on_session(
    sid: str,
    explicit_job_id: str = "",
    *,
    infer_without_explicit: bool = True,
) -> Any:
    """Return a live non-terminal delivery Job for ``sid`` when an out-of-process turn is active."""
    if not sid:
        return None
    try:
        from openprogram.runtime.jobs import get_runner
        from openprogram.runtime.jobs.store import stored_jobs
        from openprogram.runtime.jobs.types import JobStatus, is_terminal

        runner = get_runner()
        if explicit_job_id:
            found = runner.get_job(explicit_job_id)
            if found is not None:
                return found
        if not infer_without_explicit:
            return None
        deliveries: list[Any] = []
        for job in stored_jobs(sid).jobs:
            live = runner.get_job(job.id) or job
            if is_terminal(live.status):
                continue
            if (
                live.parent_session_id == sid
                and live.status == JobStatus.RUNNING
                and not live.creates_agent
                and live.message_origin == "agent_delivery"
                and live.advance_head
            ):
                deliveries.append(live)
        if len(deliveries) == 1:
            return deliveries[0]
    except Exception:  # noqa: BLE001
        _log.debug("failed probing active delivery job for %s", sid, exc_info=True)
    return None


def _normalize_session_ref(db: Any, ident: str) -> str:
    """Strip ``<harness>:`` prefix formatted by ``search_sessions`` when ``rest`` is a local session."""
    text = (ident or "").strip()
    if ":" not in text:
        return text
    prefix, _, rest = text.partition(":")
    if not prefix or not rest:
        return text
    if _session_meta(db, prefix) is not None:
        return text
    low = prefix.casefold()
    if low in {"openprogram", "native"} or low in HARNESS_SESSION_SOURCES:
        return rest.strip()
    return text


def _effective_session_cwd(sid: str, row: dict[str, Any]) -> str:
    raw = row.get("work_dir")
    if not raw and isinstance(row.get("imported_from"), dict):
        raw = row["imported_from"].get("cwd")
    if not raw and sid:
        with contextlib.suppress(Exception):
            from openprogram.runtime.conversation.session_settings.workdir import project_workdir_for
            from openprogram.state.store.project import project_store

            proj = project_store.project_for_session(sid)
            if proj is None and row.get("project_id"):
                proj = project_store.get_project(str(row["project_id"]))
            if proj is not None and not proj.is_default:
                pw = project_workdir_for(sid)
                raw = str(pw) if pw is not None else proj.path
    if not raw:
        return ""
    with contextlib.suppress(Exception):
        return os.path.normcase(os.path.realpath(os.path.expanduser(str(raw))))
    return ""


def _metadata_session_harness(row: dict[str, Any]) -> tuple[str, str]:
    """Resolve ``(harness_id, model_id)`` purely from session metadata (never touches DAG messages)."""
    from openprogram.runtime.harness_link import is_harness_provider
    from openprogram.state.store.session.branch_config import (
        BranchConfigConflict,
        config_for_branch,
    )

    try:
        cfg = config_for_branch(row, row.get("active_branch_id"))
    except (BranchConfigConflict, Exception):
        cfg = row
    model = str(cfg.get("model_override") or row.get("model_override") or "")
    raw_harness = cfg.get("harness") or row.get("harness")
    norm_harness = normalize_harness_name(str(raw_harness or ""))
    if norm_harness and norm_harness != "openprogram":
        return norm_harness, model
    raw_provider = str(cfg.get("provider_override") or row.get("provider_override") or "").strip()
    if raw_provider:
        if raw_provider.endswith("-harness") or is_harness_provider(raw_provider):
            return normalize_harness_name(raw_provider), model
        return "openprogram", model
    if "/" in model:
        model_prov = model.partition("/")[0]
        if model_prov.endswith("-harness") or is_harness_provider(model_prov):
            return normalize_harness_name(model_prov), model
        return "openprogram", model
    if isinstance(row.get("imported_from"), dict):
        return "openprogram", model
    if addressable_conversation(row):
        src_norm = normalize_harness_name(str(row.get("source") or ""))
        if src_norm in _KNOWN_EXTERNAL_HARNESSES:
            return src_norm, model
    return "openprogram", model


def _session_matches_external_agent(row: dict[str, Any], want_agent: str) -> bool:
    if not want_agent:
        return True
    harness, _ = _metadata_session_harness(row)
    if harness == want_agent:
        return True
    imported = row.get("imported_from")
    if isinstance(imported, dict):
        imp_agent = normalize_harness_name(str(imported.get("agent") or ""))
        if imp_agent == want_agent:
            return True
    src = normalize_harness_name(str(row.get("source") or ""))
    return src == want_agent


def _auto_bind_external_session(
    db: Any,
    *,
    external_agent: str,
    external_thread_id: str,
    cwd: str,
) -> dict[str, Any] | None:
    """Find the most recent active addressable session matching ``(agent, thread_id)`` or ``(agent, cwd)``."""
    want_agent = normalize_harness_name(external_agent) if (external_agent or "").strip() else ""
    want_thread = (external_thread_id or "").strip()
    want_cwd = ""
    if (cwd or "").strip():
        with contextlib.suppress(Exception):
            want_cwd = os.path.normcase(os.path.realpath(os.path.expanduser(cwd.strip())))
    if not want_thread and not (want_agent or want_cwd):
        return None
    if not want_thread and not want_cwd:
        return None

    try:
        rows = list(db.list_sessions(limit=300, include_archived=False, with_record=True) or [])
    except Exception:  # noqa: BLE001
        return None

    rows.sort(key=lambda r: float(r.get("updated_at") or 0.0), reverse=True)

    candidates: list[dict[str, Any]] = []
    for row in rows:
        sid = str(row.get("id") or "")
        if not sid:
            continue
        meta = _session_meta(db, sid) or row
        if meta.get("archived") or not addressable_conversation(meta):
            continue
        if not _session_matches_external_agent(meta, want_agent):
            continue
        candidates.append(meta)

    if want_thread:
        for meta in candidates:
            imported = meta.get("imported_from")
            if isinstance(imported, dict) and str(imported.get("source_id") or "").strip() == want_thread:
                return meta
            for key in ("external_thread_id", "harness_thread_id", "source_id"):
                if str(meta.get(key) or "").strip() == want_thread:
                    return meta

    if want_cwd:
        for meta in candidates:
            sid = str(meta.get("id") or "")
            if _effective_session_cwd(sid, meta) == want_cwd:
                return meta

    return None


def _build_bound_caller(
    db: Any,
    row: dict[str, Any],
    *,
    source: str,
    local: bool,
    branch_id: str = "",
    turn_id: str = "",
    job_id: str = "",
    chain_messages: int | None = None,
    chain_generations: int | None = None,
    chain_ancestors: tuple[str, ...] | None = None,
    explicit_authority: Mapping[str, Any] | None = None,
) -> CallerContext:
    from openprogram.runtime.permissions.authority import authority_from_message
    from openprogram.runtime.permissions.modes import global_default_permission, normalize_permission

    sid = str(row.get("id") or "")
    bid = branch_id or str(row.get("active_branch_id") or "")
    tid = turn_id or str(row.get("head_id") or "")
    agent_id = str(row.get("agent_id") or "main")
    harness, _ = resolve_session_harness(row, bid or None)

    active_job = _active_delivery_job_on_session(
        sid,
        explicit_job_id=job_id,
        infer_without_explicit=(source not in {"contextvar", "bus_token"}),
    )
    effective_job_id = job_id or (str(active_job.id) if active_job is not None else "")

    msgs = int(chain_messages) if chain_messages is not None else (
        int(getattr(active_job, "chain_messages", 0) or 0) if active_job is not None else 0
    )
    gens = int(chain_generations) if chain_generations is not None else (
        int(getattr(active_job, "chain_generations", 0) or 0) if active_job is not None else 0
    )
    if chain_ancestors is not None:
        ancs = tuple(str(a) for a in chain_ancestors if a)
    elif active_job is not None and getattr(active_job, "chain_ancestors", None):
        ancs = tuple(str(a) for a in (active_job.chain_ancestors or ()) if a)
    else:
        ancs = ()

    caller_mode: str | None = None
    live_auth: dict[str, Any] = {}
    if source == "contextvar":
        with contextlib.suppress(Exception):
            from openprogram.runtime.agent.turns.request import get_turn_request
            from openprogram.runtime.permissions.approvals.lifecycle import current_permission_request

            req = get_turn_request()
            if req is not None and getattr(req, "session_id", None) == sid:
                live_req = current_permission_request(req)
                caller_mode = normalize_permission(getattr(live_req, "permission_mode", None))
                live_auth = normalize_authority(live_req)

    sess_mode = _session_permission_mode(db, sid, row=row, branch_id=bid)
    caller_mode = stricter_mode(caller_mode, sess_mode) or caller_mode or sess_mode

    if effective_job_id:
        with contextlib.suppress(Exception):
            from openprogram.runtime.jobs import get_runner

            exec_store = getattr(get_runner(), "_execution_store", None)
            if exec_store is not None:
                stored = exec_store.get_job_agent_input(effective_job_id) or {}
                job_mode = normalize_permission((stored.get("turn_request") or {}).get("permission_mode"))
                if job_mode:
                    caller_mode = stricter_mode(caller_mode, job_mode) or job_mode

    msg_auth = live_auth or (authority_from_message(sid, tid) if tid else {})
    if not msg_auth and active_job is not None:
        msg_auth = normalize_authority(active_job)
    explicit_norm = normalize_authority(explicit_authority) if explicit_authority else {}

    forced_paired = (
        not local
        or (explicit_authority is not None and explicit_authority.get("authority_tier") == "paired")
        or (msg_auth.get("authority_tier") == "paired")
    )

    if source == "contextvar" and not forced_paired and not explicit_norm:
        # Preserve exact message authority (including empty dict on legacy/unit-test turns)
        # while ensuring non-interactive cross-session semantics downstream.
        resolved_auth = dict(msg_auth)
        if resolved_auth:
            resolved_auth["interaction"] = "non-interactive"
    elif forced_paired:
        resolved_auth = _build_peer_authority(
            tier="paired",
            speaker_kind=str(explicit_norm.get("speaker_kind") or msg_auth.get("speaker_kind") or "client"),
            speaker_id=str(explicit_norm.get("speaker_id") or msg_auth.get("speaker_id") or f"bus/paired/{sid}"),
            speaker_display=str(row.get("title") or sid),
            principal_id=explicit_norm.get("principal_id") or msg_auth.get("principal_id"),
        )
        caller_mode = stricter_mode(caller_mode, "ask") or "ask"
    else:
        resolved_auth = _build_peer_authority(
            tier="owner",
            speaker_kind="runtime",
            speaker_id=f"bus/session/{sid}",
            speaker_display=str(row.get("title") or sid),
            principal_id=explicit_norm.get("principal_id") or msg_auth.get("principal_id"),
        )
        if caller_mode is None:
            caller_mode = global_default_permission()

    return CallerContext(
        session_id=sid,
        branch_id=bid,
        turn_id=tid,
        job_id=effective_job_id,
        agent_id=agent_id,
        harness=harness,
        permission_mode=caller_mode,
        chain_messages=msgs,
        chain_generations=gens,
        chain_ancestors=ancs,
        authority=resolved_auth,
        local=bool(local),
        source=source,
    )


def resolve_caller(
    *,
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
    authority: Mapping[str, Any] | None = None,
) -> CallerContext:
    """Resolve bus caller identity in strict precedence order:

    1. In-process ContextVars (``get_current_session_id``, ``_current_turn_id``, ``_current_job_id``);
    2. Verified ephemeral ``bus_token``;
    3. Explicit ``from_session`` resolved via ``addressing`` against ``default_db()``;
    4. External thread auto-binding matching ``(external_agent, external_thread_id)``
       or ``(external_agent, cwd)`` to the most recent active addressable session;
    5. Unbound peer fallback (``authority_tier="paired"``, ``interaction="non-interactive"``;
       never grants blind ``local_owner_authority()``).
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.jobs.chain_budgets import (
        current_chain_ancestors,
        current_chain_generations,
        current_chain_messages,
    )

    db = default_db()

    # (1) In-process execution ContextVars
    cur_sid: str | None = None
    with contextlib.suppress(Exception):
        from openprogram.runtime.execution.run_control.binding import get_current_session_id
        cur_sid = get_current_session_id()
    if cur_sid:
        cur_turn = ""
        with contextlib.suppress(Exception):
            from openprogram.state.store import _current_turn_id
            cur_turn = str(_current_turn_id.get() or "")
        cur_job = ""
        with contextlib.suppress(Exception):
            from openprogram.runtime.jobs.runner import _current_job_id
            cur_job = str(_current_job_id.get() or "")
        row = _session_meta(db, cur_sid) or {"id": cur_sid}
        return _build_bound_caller(
            db,
            row,
            source="contextvar",
            local=local,
            turn_id=cur_turn,
            job_id=cur_job,
            chain_messages=current_chain_messages(),
            chain_generations=current_chain_generations(),
            chain_ancestors=tuple(current_chain_ancestors()),
            explicit_authority=authority,
        )

    # (2) Verified ephemeral bus token
    verified = verify_bus_token(bus_token)
    if verified is not None:
        tok_sid = str(verified.get("session_id") or "")
        row = _session_meta(db, tok_sid) or {"id": tok_sid}
        return _build_bound_caller(
            db,
            row,
            source="bus_token",
            local=local,
            branch_id=str(verified.get("branch_id") or ""),
            turn_id=str(verified.get("turn_id") or ""),
            job_id=str(verified.get("job_id") or ""),
            chain_messages=int(verified.get("chain_messages") or 0),
            chain_generations=int(verified.get("chain_generations") or 0),
            chain_ancestors=tuple(verified.get("chain_ancestors") or ()),
            explicit_authority=authority,
        )

    # (3) Explicit from_session resolved against default_db()
    clean_from = _normalize_session_ref(db, from_session)
    if clean_from:
        from_row = _session_meta(db, clean_from)
        if from_row is None and ":" in clean_from:
            cand_sid, _, _cand_head = clean_from.partition(":")
            from_row = _session_meta(db, cand_sid)
        if from_row is None:
            with contextlib.suppress(AddressRefused, Exception):
                resolved = resolve_conversation("", clean_from)
                from_row = _session_meta(db, str(resolved["id"])) or resolved
        if from_row is not None and addressable_conversation(from_row):
            return _build_bound_caller(
                db,
                from_row,
                source="from_session",
                local=local,
                explicit_authority=authority,
            )

    # (4) External thread auto-binding by (external_agent, external_thread_id) or (external_agent, cwd)
    bound_row = _auto_bind_external_session(
        db,
        external_agent=external_agent,
        external_thread_id=external_thread_id,
        cwd=cwd,
    )
    if bound_row is not None:
        return _build_bound_caller(
            db,
            bound_row,
            source="auto_bind",
            local=local,
            explicit_authority=authority,
        )

    # (5) Unbound peer fallback — strictly paired & non-interactive (never local_owner_authority)
    norm_agent = normalize_harness_name(external_agent) if (external_agent or "").strip() else "external-agent"
    explicit_norm = normalize_authority(authority) if authority else {}
    unbound_mode = "plan" if not local else "ask"
    return CallerContext(
        session_id="",
        branch_id="",
        turn_id="",
        job_id="",
        agent_id="main",
        harness=norm_agent if norm_agent != "external-agent" else "openprogram",
        permission_mode=unbound_mode,
        chain_messages=0,
        chain_generations=0,
        chain_ancestors=(),
        authority=_build_peer_authority(
            tier="paired",
            speaker_kind=str(explicit_norm.get("speaker_kind") or "client"),
            speaker_id=str(explicit_norm.get("speaker_id") or f"bus/unbound/{norm_agent}"),
            speaker_display=str(explicit_norm.get("speaker_display") or norm_agent),
            principal_id=explicit_norm.get("principal_id"),
        ),
        local=bool(local),
        source="unbound",
    )


def session_in_any_room(session_id: str) -> bool:
    """Return True if ``session_id`` belongs to any active collaboration Room."""
    return remote_port.session_in_any_room(session_id)


def narrow_permission_mode(caller_mode: str | None, requested_mode: str | None) -> str | None:
    """Return the ``MODE_RANK`` intersection of ``caller_mode`` and ``requested_mode``."""
    return stricter_mode(caller_mode, requested_mode)


# ---------------------------------------------------------------------------
# Internal helpers for target resolution, cycle checks, watching, and replies
# ---------------------------------------------------------------------------


def _resolve_local_target(to: str, sender_sid: str) -> tuple[str, Any]:
    """Resolve ``to`` onto ``("ok", (run_session, branch_from))`` or ``("error", reason)``."""
    from openprogram.runtime.context.session_database import default_db

    clean_to = (to or "").strip()
    db = default_db()
    clean_to = _normalize_session_ref(db, clean_to)

    if clean_to and ":" not in clean_to:
        direct_meta = _session_meta(db, clean_to)
        if direct_meta is not None:
            if clean_to != sender_sid and not addressable_conversation(direct_meta):
                return "error", (
                    "That conversation cannot take messages: it is archived, "
                    "a static import without a harness, a sub-agent's or a Try chat."
                )
            head = direct_meta.get("head_id")
            if not head:
                return "ok", (str(direct_meta["id"]), "")
            return resolve_existing_target(f"{direct_meta['id']}:{head}", sender_sid)

    status, payload = resolve_existing_target(clean_to, sender_sid)
    if status == "ok":
        return status, payload
    cand_sid, colon, _cand_head = clean_to.partition(":")
    if colon and cand_sid and _session_meta(db, cand_sid) is not None:
        return "error", payload
    try:
        target = resolve_conversation(sender_sid, clean_to)
    except AddressRefused as exc:
        return "error", (
            f"{payload} As a conversation or Agent: {exc} To start a "
            "saved Agent that has no conversation, use agent(agent=…)."
        )
    except Exception:  # noqa: BLE001
        _log.debug("conversation addressing failed for %r", clean_to, exc_info=True)
        return "error", payload
    head = target.get("head_id")
    if not head:
        with contextlib.suppress(Exception):
            head = (_session_meta(db, target.get("id")) or {}).get("head_id")
    if not head:
        return "ok", (str(target["id"]), "")
    return resolve_existing_target(f"{target['id']}:{head}", sender_sid)


def _closes_cycle_for_caller(
    run_session: str,
    branch_from: str,
    caller_ancestors: tuple[str, ...],
) -> bool:
    from openprogram.runtime.jobs.chain_budgets import closes_cycle, current_chain_ancestors

    if closes_cycle(run_session, branch_from):
        return True
    waiting = list(current_chain_ancestors())
    for anc in caller_ancestors:
        if anc and anc not in waiting:
            waiting.append(anc)
    if not waiting:
        return False
    if run_session in waiting:
        return True
    if not branch_from:
        return False
    exact = f"{run_session}:{branch_from}"
    if exact in waiting:
        return True
    prefix = f"{run_session}:"
    for entry in waiting:
        if entry.startswith(prefix):
            anc_node = entry[len(prefix):]
            if anc_node:
                st, snapped = _normalize_existing_target(run_session, anc_node)
                if st == "ok" and snapped == branch_from:
                    return True
    return False


def _is_own_running_foreground_branch(
    sid: str,
    branch_from: str,
    *,
    caller_job_id: str = "",
) -> bool:
    if not sid:
        return False
    if not branch_from:
        return True
    try:
        from openprogram.runtime.conversation.run_control import is_turn_running

        if not is_turn_running(sid):
            return False
        cur_job_id = caller_job_id
        if not cur_job_id:
            from openprogram.runtime.jobs.runner import _current_job_id
            cur_job_id = str(_current_job_id.get() or "")
        if cur_job_id:
            from openprogram.runtime.jobs import get_runner
            from openprogram.runtime.jobs.types import branch_nodes

            cur_job = get_runner().get_job(cur_job_id)
            if cur_job is not None and not cur_job.advance_head:
                return branch_from in branch_nodes(cur_job)
        from openprogram.runtime.context.session_database import default_db

        current_head = (_session_meta(default_db(), sid) or {}).get("head_id")
        return bool(current_head and branch_from == current_head)
    except Exception:  # noqa: BLE001
        return False


def _extract_execution_id(text: str) -> str | None:
    match = re.search(r"\bexecution_id=([^\s\n]+)", text or "")
    return match.group(1) if match else None


def _watch_until_idle(
    *,
    sid: str,
    agent_id: str,
    run_session: str,
    branch_from: str,
    messages: int,
    generations: int,
    authority: dict[str, Any],
) -> str:
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.runtime.jobs import notices

    address = f"{run_session}:{branch_from}" if branch_from else run_session
    tip = branch_from or None
    if not inbox.target_busy(run_session, tip, sid):
        reply = notices.tip_reply(run_session, tip) or "(no text)"
        if sid and tip:
            notices.consume_reply(sid, run_session, tip)
        return f"[idle] {address} is not running anything. Its latest reply:\n{reply}"
    if not sid:
        return (
            "[send_message error] notify_when_idle requires a bound caller session "
            "(pass from_session or a valid bus_token) so the idle notice has a destination."
        )
    if not notices.watch(
        sender_session_id=sid,
        target_session_id=run_session,
        target_head_id=branch_from or "",
        label=target_label(run_session, branch_from, sid),
        agent_id=agent_id,
        chain_messages=messages,
        chain_generations=generations,
        authority=authority,
    ):
        return "[send_message error] this session cannot hold a watch"
    return (
        f"[watching] {address} is busy. You will get one notice with its "
        "latest reply when it goes idle. You are not blocked — continue."
    )


def _await_inline_reply(
    execution_id: str,
    run_session: str,
    target_tip: str,
    *,
    sender_session_id: str,
    timeout_seconds: int | float,
    initial_output: str,
) -> str:
    from openprogram.runtime.jobs import agent_result, get_runner, notices
    from openprogram.runtime.jobs.types import is_terminal

    timeout = max(5, min(int(timeout_seconds or 300), 1800))
    runner = get_runner()
    known_job = runner.get_job(execution_id)
    if known_job is not None:
        job = runner.await_job(execution_id, timeout=float(timeout))
        if job is None or not is_terminal(job.status):
            return (
                f"{initial_output}\n[timed out waiting {timeout}s — still running in the "
                "background; the reply will still arrive automatically when finished.]"
            )
        if sender_session_id and (job.caller_session_id or job.parent_session_id) == sender_session_id:
            with contextlib.suppress(Exception):
                notices.consume(job)
        rendered = agent_result.render(job)
        head = job.head_id or target_tip or ""
        addr = f"{run_session}:{head}" if head else run_session
        return f"[reply] execution_id={job.id} target={addr}\n{rendered}"

    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.run_control import is_turn_running
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.model import TERMINAL_EXECUTION_STATUSES

    deadline = time.monotonic() + float(timeout)
    exec_store = default_store()
    while True:
        ex = exec_store.get_execution(execution_id)
        done = (ex is None or ex.status in TERMINAL_EXECUTION_STATUSES) and not is_turn_running(run_session)
        if done:
            break
        if time.monotonic() >= deadline:
            return f"{initial_output}\n[timed out waiting {timeout}s — target turn is still running.]"
        try:
            from openprogram.host.cancellation import check_cancelled
            check_cancelled()
        except Exception:  # noqa: BLE001
            break
        time.sleep(0.1)

    head = target_tip or ""
    if head:
        st, snapped = _normalize_existing_target(run_session, head)
        if st == "ok" and isinstance(snapped, str):
            head = snapped
    if not head:
        head = str((_session_meta(default_db(), run_session) or {}).get("head_id") or "")
    reply_text = notices.tip_reply(run_session, head or None) or "(no text)"
    addr = f"{run_session}:{head}" if head else run_session
    return f"[reply] execution_id={execution_id} target={addr}\n{reply_text}"


@contextlib.contextmanager
def _bind_caller_execution_context(caller: CallerContext):
    """Bind ContextVars for out-of-process callers so ``dispatch.deliver`` and ``hold_for_relay`` see exact parent IDs."""
    tokens: list[tuple[Any, Any]] = []
    try:
        if caller.session_id:
            from openprogram.runtime.execution.run_control import binding as run_binding
            if not run_binding.get_current_session_id():
                tokens.append((run_binding._current_session_id, run_binding._current_session_id.set(caller.session_id)))
        if caller.turn_id:
            from openprogram.state import store as store_mod
            if not store_mod._current_turn_id.get():
                tokens.append((store_mod._current_turn_id, store_mod._current_turn_id.set(caller.turn_id)))
        if caller.job_id:
            from openprogram.runtime.jobs.runner import _current_job_id
            if not _current_job_id.get():
                tokens.append((_current_job_id, _current_job_id.set(caller.job_id)))
        yield
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)


# ---------------------------------------------------------------------------
# Canonical Bus Operations: bus_send, bus_list, bus_read, bus_spawn, bus_control
# ---------------------------------------------------------------------------


def bus_send(
    ctx: CallerContext | str | None = None,
    message: str = "",
    *,
    caller: CallerContext | None = None,
    to: str = "",
    session: str = "",
    agent_id: str = "",
    permission_mode: str = "",
    notify_when_idle: bool = False,
    steer: bool = False,
    wait_for_reply: bool = False,
    wait: bool | None = None,
    timeout_seconds: int | float = 300,
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
    require_parent_turn: bool = False,
    _allow_role_target: bool = True,
) -> str:
    """Deliver a message or idle-watch across native, external harness, Room, or remote sessions."""
    if isinstance(ctx, str):
        if not message:
            message = ctx
        ctx = None
    caller = caller or ctx
    from openprogram.runtime.jobs.chain_budgets import (
        budget_left,
        claim_send,
        current_chain_ancestors,
        max_hops,
        max_messages,
        max_sends_per_hour,
        release_send,
    )
    from openprogram.runtime.permissions import refusal
    from openprogram.runtime.permissions.modes import VALID_PERMISSION, normalize_permission

    resolved_caller = caller or resolve_caller(
        bus_token=bus_token,
        from_session=from_session,
        external_agent=external_agent,
        external_thread_id=external_thread_id,
        cwd=cwd,
        local=local,
    )

    if require_parent_turn and (not resolved_caller.session_id or not resolved_caller.turn_id):
        return (
            "[send_message error] no active parent turn — must be called "
            "from inside an assistant turn (the dispatcher sets the session "
            "+ turn ContextVars on entry)."
        )

    effective_wait = bool(wait_for_reply if wait is None else (wait_for_reply or wait))
    raw_target = to if (to or "").strip() else session
    parent_agent = resolved_caller.agent_id or "main"

    if (permission_mode or "").strip():
        norm_req_perm = normalize_permission(permission_mode.strip())
        if norm_req_perm is None:
            return (
                f"[send_message error] unknown permission_mode {permission_mode!r} — "
                f"use one of {sorted(VALID_PERMISSION)}."
            )
        if resolved_caller.permission_mode and MODE_RANK[norm_req_perm] > MODE_RANK[resolved_caller.permission_mode]:
            return (
                f"[send_message error] cannot escalate permission_mode to {norm_req_perm!r} "
                f"(looser than caller's permission_mode {resolved_caller.permission_mode!r})."
            )

    messages = max(int(resolved_caller.chain_messages or 0), 0)
    generations = max(int(resolved_caller.chain_generations or 0), 0)
    msg_limit = max_messages()
    if msg_limit and messages >= msg_limit:
        raise refusal.agent_budget(
            "send_message",
            "messages",
            msg_limit,
            "finish the work here instead of delegating further",
        )
    hop_limit = max_hops(agent_id=parent_agent)
    if not budget_left(messages, hop_limit):
        raise refusal.agent_budget(
            "send_message",
            "hops",
            hop_limit,
            "finish the work here and answer with what you have",
        )

    kind, _, _ = _parse_to(raw_target)
    if kind == "spawn_syntax":
        return (
            f"[send_message error] to={raw_target!r} is not a valid target — "
            "send_message only talks to EXISTING agents. To create a "
            "new agent, use the `agent` tool."
        )
    clean_to = (raw_target or "").strip()
    if not clean_to:
        return (
            "[send_message error] `to` is required — an agent's name, a "
            "conversation's title or id, or a SID:HEAD address (see list_agents)."
        )

    # 1) Room @role / <room>:@<role> target resolution
    if _allow_role_target:
        role_target = parse_role_target(clean_to)
        if role_target is not None:
            resolved_room = remote_port.resolve_room_target(
                clean_to,
                caller_session_id=resolved_caller.session_id,
            )
            if resolved_room is None:
                return (
                    f"[send_message error] room role target {clean_to!r} could not be resolved "
                    "(no active room or matching member role)."
                )
            if isinstance(resolved_room, Mapping) and resolved_room.get("error"):
                return f"[send_message error] {resolved_room['error']}"
            targets_list = list(resolved_room) if isinstance(resolved_room, (list, tuple)) else [resolved_room]
            outputs: list[str] = []
            for item in targets_list:
                if isinstance(item, Mapping):
                    m_id = str(item.get("machine_id") or "").strip()
                    t_sid = str(item.get("target") or item.get("session_id") or "").strip()
                    t_head = str(item.get("head_id") or "").strip()
                    if not t_sid:
                        continue
                    if resolved_caller.session_id and t_sid == resolved_caller.session_id and len(targets_list) > 1:
                        continue
                    sub_to = f"{t_sid}:{t_head}" if (t_head and ":" not in t_sid) else t_sid
                    if m_id and m_id != "local":
                        sub_to = f"{m_id}:{sub_to}"
                else:
                    sub_to = str(item or "").strip()
                    if not sub_to:
                        continue
                    if resolved_caller.session_id and sub_to == resolved_caller.session_id and len(targets_list) > 1:
                        continue
                outputs.append(
                    bus_send(
                        message=message,
                        to=sub_to,
                        caller=resolved_caller,
                        agent_id=agent_id,
                        notify_when_idle=notify_when_idle,
                        steer=steer,
                        wait_for_reply=effective_wait,
                        timeout_seconds=timeout_seconds,
                        _allow_role_target=False,
                    )
                )
            if not outputs:
                return f"[send_message error] room role target {clean_to!r} matched no other session."
            return "\n".join(outputs)

    # 2) Remote paired-computer target (<machine_id>:<target>)
    machine_target = parse_machine_target(clean_to)
    if machine_target is not None:
        machine_id, remote_ref = machine_target
        canonical_remote = f"{machine_id}:{remote_ref}"
        if canonical_remote in resolved_caller.chain_ancestors or f"{machine_id}:{remote_ref.partition(':')[0]}" in resolved_caller.chain_ancestors:
            return (
                f"[send_message refused] {clean_to!r} is already waiting on this chain of "
                "messages; your final reply goes back to it on its own. Answer "
                "there instead of sending it a new message."
            )
        if not notify_when_idle and not (message or "").strip():
            return (
                "[send_message error] `message` is required — provide text to send, "
                "or pass notify_when_idle=true with an empty message to watch until idle."
            )
        port = remote_port.current()
        if port is None:
            return (
                f"[send_message error] remote machine target {clean_to!r} is unavailable "
                "(remote bus port is not registered)."
            )
        claimed_sid = resolved_caller.session_id
        if claimed_sid and not claim_send(claimed_sid, agent_id=parent_agent):
            raise refusal.agent_budget(
                "send_message",
                "sends this hour",
                max_sends_per_hour(agent_id=parent_agent),
                "wait, or finish the work here",
            )
        try:
            out = port.deliver(
                machine_id,
                remote_ref,
                message=message,
                caller=resolved_caller,
                notify_when_idle=bool(notify_when_idle),
                steer=bool(steer),
                wait_for_reply=effective_wait,
                timeout_seconds=int(timeout_seconds or 300),
            )
        except Exception as exc:  # noqa: BLE001
            if claimed_sid:
                release_send(claimed_sid)
            return f"[send_message error] {type(exc).__name__}: {exc}"
        if claimed_sid and out.startswith("[send_message error]"):
            release_send(claimed_sid)
        return out

    # 3) Local session / branch / title / saved Agent
    sid = resolved_caller.session_id
    aid = resolved_caller.turn_id
    status, payload = _resolve_local_target(clean_to, sid)
    if status != "ok":
        return f"[send_message error] {payload}"
    run_session, branch_from = payload  # type: ignore[misc]

    if sid and run_session == sid and (
        (aid and branch_from == aid)
        or _is_own_running_foreground_branch(sid, branch_from, caller_job_id=resolved_caller.job_id)
        or (not aid and not branch_from)
    ):
        return (
            "[send_message refused] target is your own current turn — "
            "that's a direct loop. Pick a different agent, or use the "
            "`agent` tool to start a new one."
        )

    if _closes_cycle_for_caller(run_session, branch_from, resolved_caller.chain_ancestors):
        return (
            f"[send_message refused] {clean_to!r} is already waiting on this chain of "
            "messages; your final reply goes back to it on its own. Answer "
            "there instead of sending it a new message."
        )

    chosen_agent = (agent_id or "").strip() or parent_agent or "main"
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    if run_session != sid and not (agent_id or "").strip():
        with contextlib.suppress(Exception):
            chosen_agent = str((_session_meta(db, run_session) or {}).get("agent_id") or chosen_agent)

    # MODE_RANK narrowing: compute effective ceiling and ensure cross-session
    # authority is always non-interactive (enforcing HELPER_CANNOT_ASK).
    target_mode = _session_permission_mode(db, run_session)
    _narrowed_mode = narrow_permission_mode(resolved_caller.permission_mode, target_mode)
    caller_authority = dict(resolved_caller.authority) if resolved_caller.authority else {}
    if caller_authority:
        caller_authority["interaction"] = "non-interactive"

    if notify_when_idle and not (message or "").strip():
        return _watch_until_idle(
            sid=sid,
            agent_id=parent_agent or chosen_agent,
            run_session=run_session,
            branch_from=branch_from,
            messages=messages,
            generations=generations,
            authority=caller_authority,
        )
    if not (message or "").strip():
        return (
            "[send_message error] `message` is required — provide text to send, "
            "or pass notify_when_idle=true with an empty message to watch until idle."
        )

    if sid and not claim_send(sid, agent_id=parent_agent):
        raise refusal.agent_budget(
            "send_message",
            "sends this hour",
            max_sends_per_hour(agent_id=parent_agent),
            "wait, or finish the work here",
        )

    ancestors: list[str] = []
    for anc in (*current_chain_ancestors(), *resolved_caller.chain_ancestors):
        if anc and anc not in ancestors:
            ancestors.append(anc)
    if sid and aid:
        branch_anc = f"{sid}:{aid}"
        if branch_anc not in ancestors:
            ancestors.append(branch_anc)
    if sid and run_session != sid and sid not in ancestors:
        ancestors.append(sid)

    sender_sid = sid or f"bus:{resolved_caller.harness or 'external'}"
    sender_aid = aid or "external"

    from .dispatch import deliver as dispatch_deliver, hold_for_relay

    with bind_recipient_session(run_session), _bind_caller_execution_context(resolved_caller):
        out = dispatch_deliver(
            message=message,
            sid=sender_sid,
            aid=sender_aid,
            parent_agent=parent_agent,
            chosen_agent=chosen_agent,
            run_session=run_session,
            target_tip=branch_from,
            caller_authority=caller_authority,
            messages=messages,
            generations=generations,
            ancestors=ancestors,
            steer=bool(steer),
        )
        if (
            not effective_wait
            and resolved_caller.job_id
            and (out.startswith("[delivered]") or out.startswith("[queued]"))
        ):
            exec_id_for_hold = _extract_execution_id(out)
            if exec_id_for_hold:
                hold_for_relay(exec_id_for_hold)

    if out.startswith("[send_message error]") or out.startswith("[send_message] duplicate"):
        if sid:
            release_send(sid)
        return out

    if effective_wait and (
        out.startswith("[delivered]")
        or out.startswith("[queued]")
        or out.startswith("[steering]")
    ):
        exec_id = _extract_execution_id(out)
        if exec_id:
            return _await_inline_reply(
                exec_id,
                run_session,
                branch_from,
                sender_session_id=sid,
                timeout_seconds=timeout_seconds,
                initial_output=out,
            )
    return out


def bus_list(
    ctx: CallerContext | None = None,
    *,
    caller: CallerContext | None = None,
    scope: str = "all",
    agent: str = "",
    harness: str = "",
    status: str = "",
    query: str = "",
    limit: int = 20,
    include_preview: bool = False,
    sync: bool = False,
    machine_id: str = "",
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
) -> str:
    """List addressable local (and optional remote) sessions across all harnesses."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.runtime.conversation.run_control import is_turn_running

    caller = caller or ctx

    resolved_caller = caller or resolve_caller(
        bus_token=bus_token,
        from_session=from_session,
        external_agent=external_agent,
        external_thread_id=external_thread_id,
        cwd=cwd,
        local=local,
    )
    capped_limit = max(1, min(int(limit or 20), 100))
    want_harness = normalize_harness_name(harness or agent) if (harness or agent or "").strip() else ""
    want_status = (status or "").strip().lower()
    want_query = (query or "").strip().casefold()

    if sync and resolved_caller.authority_tier == "owner":
        with contextlib.suppress(Exception):
            from openprogram.state.store.session import external_import
            external_import.import_transcripts(list(external_import.AGENTS))

    if machine_id and machine_id != "local":
        port = remote_port.current()
        if port is None:
            return f"[bus_list error] remote machine {machine_id!r} unavailable (remote bus port is not registered)."
        remote_rows = port.list_sessions(
            machine_id=machine_id,
            harness=want_harness,
            status=want_status,
            query=query,
            limit=capped_limit,
        )
        if not remote_rows:
            return f"No sessions found on machine {machine_id!r}."
        lines = [f"Sessions on {machine_id} ({len(remote_rows)}):"]
        for r in remote_rows[:capped_limit]:
            rsid = r.get("id") or r.get("session_id") or "?"
            rtitle = r.get("title") or "(untitled)"
            rharness = r.get("harness") or "openprogram"
            rstatus = r.get("status") or "idle"
            lines.append(f"{machine_id}:{rsid}  [{rharness}]  {rtitle} [{rstatus}]")
        return "\n".join(lines)

    db = default_db()
    include_archived = scope == "archived"
    rows = list(db.list_sessions(limit=max(capped_limit * 5, 100), include_archived=include_archived, with_record=True) or [])
    matched_entries: list[tuple[str, dict[str, Any], str]] = []
    cur_sid = resolved_caller.session_id

    for row in rows:
        sid = str(row.get("id") or "")
        if not sid:
            continue
        if scope == "session" and cur_sid and sid != cur_sid:
            continue
        meta = _session_meta(db, sid) or row
        if not include_archived and not addressable_conversation(meta):
            continue
        if resolved_caller.authority_tier != "owner" and meta.get("private") and sid != cur_sid:
            continue
        sess_harness, model = _metadata_session_harness(meta)
        if want_harness and sess_harness != want_harness:
            continue
        busy = False
        with contextlib.suppress(Exception):
            busy = bool(is_turn_running(sid))
        state_word = "busy" if busy else "idle"
        if want_status in {"busy", "idle"} and state_word != want_status:
            continue
        title = str(meta.get("title") or "(untitled)")
        workdir = str(meta.get("work_dir") or "")
        if want_query and want_query not in f"{sid} {title} {workdir} {sess_harness}".casefold():
            continue
        engine_label = f"{sess_harness}/{model}" if (model and model not in ("default", "auto")) else sess_harness
        queued = 0
        with contextlib.suppress(Exception):
            queued = int(inbox.pending_count(sid))
        flags = [state_word]
        if meta.get("archived"):
            flags.append("archived")
        if queued:
            flags.append(f"queued={queued}")
        mark = "  ← current session" if (cur_sid and sid == cur_sid) else ""
        dir_part = f"  dir={workdir}" if workdir else ""
        line = f"{sid}  [{meta.get('agent_id') or 'main'} | {engine_label}]  {title} [{' | '.join(flags)}]{dir_part}{mark}"
        matched_entries.append((sid, meta, line))
        if len(matched_entries) >= capped_limit:
            break

    facts_by_sid: dict[str, dict[str, Any] | None] = {}
    if include_preview and matched_entries and hasattr(db, "facts_for"):
        with contextlib.suppress(Exception):
            facts_by_sid = dict(db.facts_for([sid for sid, _m, _l in matched_entries], wait=0) or {})

    matched: list[str] = []
    for sid, meta, line in matched_entries:
        if include_preview:
            preview = str(meta.get("preview") or "").strip()
            if not preview:
                fact = facts_by_sid.get(sid) or {}
                branches = fact.get("branches") or []
                if branches and isinstance(branches[0], dict):
                    preview = str(branches[0].get("last_text") or "").strip()
            if preview:
                line += f"\n  “{preview}”"
        matched.append(line)

    port = remote_port.current()
    if port is not None and not machine_id and len(matched) < capped_limit:
        with contextlib.suppress(Exception):
            for r in port.list_sessions(
                harness=want_harness,
                status=want_status,
                query=query,
                limit=capped_limit - len(matched),
            ) or []:
                m_id = r.get("machine_id") or "remote"
                rsid = r.get("id") or r.get("session_id") or "?"
                rtitle = r.get("title") or "(untitled)"
                rharness = r.get("harness") or "openprogram"
                rstatus = r.get("status") or "idle"
                matched.append(f"{m_id}:{rsid}  [{rharness}]  {rtitle} [{rstatus}]")

    if not matched:
        return "No matching sessions found."
    return "\n".join(matched)


_JUMP_LEAD_TURNS = 3
_JUMP_TRAIL_TURNS = 4
_FOLDED_RESULT_CHARS = 220


def _bus_read_msg_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text") or "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _fold_bus_read_tool_output(rendered: str) -> str:
    """Fold long multi-line tool result blocks when jumping via ``find`` / ``around_message_id``."""
    out: list[str] = []
    lines = rendered.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line == "    result:":
            j = i + 1
            body: list[str] = []
            while j < len(lines) and lines[j].startswith("      "):
                body.append(lines[j][6:])
                j += 1
            joined = " ".join(" ".join(body).split())
            if len(joined) > _FOLDED_RESULT_CHARS or len(body) > 3:
                clipped = (
                    joined[:_FOLDED_RESULT_CHARS].rstrip() + "…"
                    if len(joined) > _FOLDED_RESULT_CHARS
                    else joined
                )
                out.append(
                    f"    result: {clipped} (folded; re-read with start_turn/end_turn for full tool output)"
                )
            else:
                out.append(line)
                out.extend(lines[i + 1 : j])
            i = j
            continue
        out.append(line)
        i += 1
    return "\n".join(out) + ("\n" if rendered.endswith("\n") else "")


def _locate_bus_read_jump_turn(
    store: Any,
    sid: str,
    head: str,
    *,
    around_message_id: str,
    find: str,
    include_function_calls: bool,
) -> tuple[int | None, int, str | None]:
    """Return ``(1-based match_idx, total_turns, non_match_notice)`` for ``bus_read`` jump queries."""
    branch = store.get_branch(sid, head or None) or []
    total = len(branch)
    if not total:
        return None, 0, f"[transcript] session {sid} has no messages on this branch."

    if around_message_id:
        wanted = around_message_id.strip()
        for idx, msg in enumerate(branch, 1):
            if str(msg.get("id") or "") == wanted:
                return idx, total, None
        for msg in store.get_messages(sid) or []:
            if str(msg.get("id") or "") == wanted and msg.get("caller"):
                caller_id = str(msg["caller"])
                for idx, turn in enumerate(branch, 1):
                    if str(turn.get("id") or "") == caller_id:
                        return idx, total, None
        return None, total, (
            f"[read_conversation] message {wanted!r} was not found on the active branch "
            f"of session {sid} ({total} turns)."
        )

    needle = " ".join(find.split()).casefold()
    for idx, msg in enumerate(branch, 1):
        if needle in " ".join(_bus_read_msg_text(msg).split()).casefold():
            return idx, total, None

    if include_function_calls:
        from openprogram.state.store.session.reading import parts as reply_parts

        calls_by_caller: dict[str, list[dict[str, Any]]] = {}
        for msg in store.get_messages(sid) or []:
            if msg.get("role") == "tool" and msg.get("caller"):
                calls_by_caller.setdefault(str(msg["caller"]), []).append(msg)
        for idx, msg in enumerate(branch, 1):
            for cv in reply_parts.calls_of(msg):
                blob = " ".join((
                    str(cv.name or ""),
                    reply_parts.input_text(cv.seen_input),
                    str(cv.seen_output or ""),
                )).casefold()
                if needle in blob:
                    return idx, total, None
            for call in calls_by_caller.get(str(msg.get("id") or ""), []):
                cv = reply_parts.call_of(call)
                blob = " ".join((
                    str(cv.name or call.get("function") or ""),
                    reply_parts.input_text(cv.seen_input),
                    str(cv.seen_output or ""),
                    _bus_read_msg_text(call),
                )).casefold()
                if needle in blob:
                    return idx, total, None

    return None, total, (
        f"[read_conversation] no turn in session {sid} matched {find!r} ({total} turns)."
    )


def bus_read(
    ctx: CallerContext | str | None = None,
    target: str = "",
    *,
    caller: CallerContext | None = None,
    session: str = "",
    session_id: str = "",
    head_id: str = "",
    start_turn: int = 0,
    end_turn: int = 0,
    include_function_calls: bool = True,
    max_chars: int = 60000,
    find: str = "",
    around_message_id: str = "",
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
) -> str:
    """Read a session transcript, branch, or ``execution_id`` result through the bus."""
    if isinstance(ctx, str):
        if not target:
            target = ctx
        ctx = None
    caller = caller or ctx
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.jobs import agent_result, get_runner
    from openprogram.state.memory.policy import consume_sources
    from openprogram.state.store.session.reading.transcript import (
        render_session_transcript,
        session_read_violation,
    )

    resolved_caller = caller or resolve_caller(
        bus_token=bus_token,
        from_session=from_session,
        external_agent=external_agent,
        external_thread_id=external_thread_id,
        cwd=cwd,
        local=local,
    )
    raw = (target or session or session_id or resolved_caller.session_id or "").strip()
    if not raw:
        return "[read_conversation error] no session_id given — pass a session_id (see list_agents)."

    machine_target = parse_machine_target(raw)
    if machine_target is not None:
        m_id, remote_sid = machine_target
        port = remote_port.current()
        if port is None:
            return f"[read_conversation error] remote machine {m_id!r} unavailable (remote bus port is not registered)."
        return port.read_session(
            m_id,
            remote_sid,
            head_id=head_id,
            start_turn=start_turn,
            end_turn=end_turn,
            include_function_calls=include_function_calls,
            max_chars=max_chars,
            find=find,
            around_message_id=around_message_id,
        )

    store = default_db()
    ident = _normalize_session_ref(store, raw)
    explicit_head = (head_id or "").strip()
    sid = ident
    head = explicit_head

    if _session_meta(store, sid) is None:
        cand_sid, colon, cand_head = sid.partition(":")
        if colon and cand_sid.strip() and cand_head.strip() and _session_meta(store, cand_sid.strip()) is not None:
            sid = cand_sid.strip()
            if not head:
                st, snapped = _normalize_existing_target(sid, cand_head.strip())
                head = str(snapped) if (st == "ok" and isinstance(snapped, str)) else cand_head.strip()
        else:
            job = get_runner().get_job(sid)
            if job is not None:
                if (
                    resolved_caller.authority_tier != "owner"
                    and (not resolved_caller.local or resolved_caller.source != "unbound")
                    and job.parent_session_id != resolved_caller.session_id
                ):
                    return "[read_conversation error] paired callers cannot read other sessions' executions."
                return f"[{job.status.value}] execution_id={job.id} session={job.parent_session_id}\n{agent_result.render(job)}"
            b_status, b_payload = resolve_existing_target(sid, resolved_caller.session_id, allow_archived=True)
            if b_status == "ok":
                sid, resolved_head = b_payload  # type: ignore[misc]
                sid = str(sid)
                head = head or str(resolved_head or "")
            else:
                with contextlib.suppress(AddressRefused, Exception):
                    conv = resolve_conversation(resolved_caller.session_id, sid)
                    sid = str(conv["id"])

    meta = _session_meta(store, sid)
    if meta is None:
        return f"[read_conversation error] session {raw!r} not found."
    if (
        resolved_caller.authority_tier != "owner"
        and sid != resolved_caller.session_id
        and (not resolved_caller.local or resolved_caller.source != "unbound" or bool(meta.get("private")))
    ):
        return "[read_conversation error] paired callers may only read their own session."

    violation = session_read_violation(store, sid)
    if violation:
        return "[read_conversation error] " + violation

    try:
        jump_prefix = ""
        resolved_start = int(start_turn or 0)
        resolved_end = int(end_turn or 0)
        want_around = (around_message_id or "").strip()
        want_find = (find or "").strip()
        jumped = False
        if (want_around or want_find) and resolved_start == 0 and resolved_end == 0:
            match_idx, total, notice = _locate_bus_read_jump_turn(
                store,
                sid,
                head,
                around_message_id=want_around,
                find=want_find,
                include_function_calls=bool(include_function_calls),
            )
            if notice is not None or match_idx is None:
                return notice or f"[read_conversation] no match in session {sid}."
            resolved_start = max(1, match_idx - _JUMP_LEAD_TURNS)
            resolved_end = min(total, match_idx + _JUMP_TRAIL_TURNS)
            jumped = True
            label = f"message {want_around}" if want_around else f"phrase {want_find!r}"
            jump_prefix = (
                f"[matched {label} at turn {match_idx} of {total}; "
                f"showing turns {resolved_start}-{resolved_end}]\n"
            )
        rendered = render_session_transcript(
            sid,
            head_id=head or None,
            start_turn=resolved_start,
            end_turn=resolved_end,
            include_function_calls=bool(include_function_calls),
            max_chars=max(1_000, int(max_chars or 60_000)),
            on_consumed=consume_sources,
            store=store,
        )
        if jumped and include_function_calls:
            rendered = _fold_bus_read_tool_output(rendered)
        return jump_prefix + rendered
    except Exception as exc:  # noqa: BLE001
        return f"[read_conversation error] {type(exc).__name__}: {exc}"


def _provider_for_harness(harness_norm: str) -> str | None:
    """Resolve ``provider_override`` for ``harness_norm`` without importing ``runtime.harnesses``."""
    if not harness_norm or harness_norm == "openprogram":
        return None
    candidate = harness_norm if harness_norm.endswith("-harness") else f"{harness_norm}-harness"
    from openprogram.runtime import harness_link

    if harness_link.is_harness_provider(candidate):
        return candidate
    if harness_norm in _KNOWN_EXTERNAL_HARNESSES:
        return candidate
    return None


def _harness_branch_values(current: dict[str, Any], harness_norm: str, explicit_model: str = "") -> dict[str, Any]:
    was = current.get("harness") or "openprogram"
    kept = (
        current.get("harness_return")
        if was != "openprogram"
        else {key: current.get(key) for key in _RETURN_FIELDS}
    )
    kept = kept if isinstance(kept, dict) else {}
    if harness_norm == "openprogram":
        out: dict[str, Any] = {
            "harness": None,
            "harness_agent": None,
            "harness_return": None,
            **{key: kept.get(key) for key in _RETURN_FIELDS},
        }
        if explicit_model:
            if "/" in explicit_model:
                prov, _, mod = explicit_model.partition("/")
                out["provider_override"] = prov or None
                out["model_override"] = mod or None
            else:
                out["model_override"] = explicit_model
        return out
    return {
        "harness": harness_norm,
        "harness_agent": None,
        "harness_return": kept,
        "provider_override": _provider_for_harness(harness_norm),
        "model_override": explicit_model.strip() or "default",
        "thinking_effort": None,
    }


def _validate_mutation_permission(
    caller: CallerContext,
    requested_perm: str = "",
) -> tuple[str | None, str | None]:
    """Enforce owner tier and ``MODE_RANK`` non-escalation on ``bus_spawn`` / ``bus_control``.

    Returns ``(effective_permission_mode, error_or_None)``.
    """
    from openprogram.runtime.permissions.modes import (
        VALID_PERMISSION,
        global_default_permission,
        normalize_permission,
    )

    if caller.authority_tier != "owner":
        return None, "[manage_session error] only owner-authorized sessions may create or modify sessions."
    if caller.permission_mode == "plan":
        return None, (
            "[manage_session error] cannot create or modify sessions "
            "while running in 'plan' permission_mode."
        )
    raw = (requested_perm or "").strip()
    if raw:
        norm_perm = normalize_permission(raw)
        if norm_perm is None:
            return None, (
                f"[manage_session error] unknown permission_mode {raw!r} — "
                f"use one of {sorted(VALID_PERMISSION)}."
            )
        if caller.permission_mode and MODE_RANK[norm_perm] > MODE_RANK[caller.permission_mode]:
            return None, (
                f"[manage_session error] cannot escalate permission_mode to {norm_perm!r} "
                f"(looser than caller's active permission_mode {caller.permission_mode!r})."
            )
        return stricter_mode(caller.permission_mode, norm_perm) or norm_perm, None

    if caller.permission_mode:
        default_perm = global_default_permission()
        return stricter_mode(caller.permission_mode, default_perm) or caller.permission_mode, None
    return None, None


def bus_spawn(
    ctx: CallerContext | None = None,
    *,
    caller: CallerContext | None = None,
    title: str = "",
    harness: str = "",
    model: str = "",
    working_dir: str = "",
    work_dir: str = "",
    agent_id: str = "",
    permission_mode: str = "",
    prompt: str = "",
    wait_for_reply: bool = False,
    wait: bool | None = None,
    timeout_seconds: int | float = 300,
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
) -> str:
    """Create a new session bound to any harness, enforcing ``MODE_RANK`` non-escalation."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.branch_config import (
        BranchConfigConflict,
        config_for_branch,
    )

    caller = caller or ctx

    resolved_caller = caller or resolve_caller(
        bus_token=bus_token,
        from_session=from_session,
        external_agent=external_agent,
        external_thread_id=external_thread_id,
        cwd=cwd,
        local=local,
    )
    effective_perm, sec_err = _validate_mutation_permission(resolved_caller, permission_mode)
    if sec_err:
        return sec_err

    folder_arg = (working_dir or work_dir or "").strip()
    resolved_workdir: str | None = None
    if folder_arg:
        resolved_workdir = os.path.abspath(os.path.expanduser(folder_arg))
        if not os.path.isdir(resolved_workdir):
            return f"[manage_session error] working_dir {folder_arg!r} does not exist or is not a directory."

    chosen_harness = normalize_harness_name(harness) if (harness or "").strip() else "openprogram"
    if chosen_harness != "openprogram" and _provider_for_harness(chosen_harness) is None:
        return f"[manage_session error] unknown harness {harness!r}."

    db = default_db()
    cur = resolved_caller.session_id
    parent_row = (_session_meta(db, cur) or {}) if cur else {}
    extra: dict[str, Any] = {"spawned_from_session": cur} if cur else {}
    if resolved_workdir is not None:
        extra["work_dir"] = resolved_workdir
    elif parent_row.get("work_dir"):
        extra["work_dir"] = parent_row["work_dir"]
    if resolved_workdir is None and parent_row.get("project_id"):
        extra["project_id"] = str(parent_row["project_id"])
    if parent_row.get("private"):
        extra.update(private=True, private_of=cur, _user_titled=True)

    chosen_agent = (agent_id or "").strip() or str(parent_row.get("agent_id") or "main")
    if chosen_harness != "openprogram" and not (agent_id or "").strip():
        chosen_agent = "main"

    new_sid = f"local_{uuid.uuid4()}"
    clean_title = (title or "").strip() or "New managed session"
    db.create_session(
        new_sid,
        chosen_agent,
        title=clean_title,
        source="web",
        **extra,
    )
    if resolved_workdir is not None:
        with contextlib.suppress(Exception):
            from openprogram.state.store.project import project_store
            proj = project_store.resolve_project(resolved_workdir)
            db.update_session(new_sid, project_id=proj.id, work_dir=resolved_workdir)

    row = _session_meta(db, new_sid) or {}
    active_bid = row.get("active_branch_id")
    branch_patch: dict[str, Any] = {}
    if chosen_harness != "openprogram" or (model or "").strip():
        try:
            cur_cfg = config_for_branch(row, active_bid)
        except (BranchConfigConflict, Exception):
            cur_cfg = row
        branch_patch.update(_harness_branch_values(cur_cfg, chosen_harness, (model or "").strip()))
    if effective_perm:
        branch_patch["permission_mode"] = effective_perm
    if branch_patch:
        db.update_branch_config(new_sid, active_bid, branch_patch)

    created_msg = (
        f"[manage_session] created session_id={new_sid} "
        f"[agent={chosen_agent} | harness={chosen_harness}] "
        f"title={clean_title!r}. "
        f"Start chatting with send_message(to={new_sid!r}, message=…)."
    )
    if not (prompt or "").strip():
        return created_msg
    effective_wait = bool(wait_for_reply if wait is None else (wait_for_reply or wait))
    reply = bus_send(
        message=prompt,
        to=new_sid,
        caller=resolved_caller,
        wait_for_reply=effective_wait,
        timeout_seconds=timeout_seconds,
    )
    return f"{created_msg}\n\n{reply}"


def bus_control(
    ctx: CallerContext | str | None = None,
    action: str = "",
    *,
    caller: CallerContext | None = None,
    target: str = "",
    session: str = "",
    session_id: str = "",
    title: str = "",
    harness: str = "",
    model: str = "",
    working_dir: str = "",
    agent_id: str = "",
    permission_mode: str = "",
    archived: bool | None = None,
    archive: bool = False,
    stop_only: bool | None = None,
    reason: str = "",
    refresh: bool = False,
    bus_token: str = "",
    from_session: str = "",
    external_agent: str = "",
    external_thread_id: str = "",
    cwd: str = "",
    local: bool = True,
) -> str:
    """Inspect, update, sync, or stop/archive sessions under ``MODE_RANK`` bounds."""
    if isinstance(ctx, str):
        if not action:
            action = ctx
        ctx = None
    caller = caller or ctx
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.branch_config import (
        BranchConfigConflict,
        config_for_branch,
    )

    resolved_caller = caller or resolve_caller(
        bus_token=bus_token,
        from_session=from_session,
        external_agent=external_agent,
        external_thread_id=external_thread_id,
        cwd=cwd,
        local=local,
    )
    verb = (action or "").strip().lower()
    db = default_db()
    ident = _normalize_session_ref(
        db,
        target or session or session_id or resolved_caller.session_id,
    )

    if verb == "create":
        return bus_spawn(
            caller=resolved_caller,
            title=title,
            harness=harness,
            model=model,
            working_dir=working_dir,
            agent_id=agent_id,
            permission_mode=permission_mode,
        )

    if verb == "harnesses":
        known = ", ".join(("openprogram", *sorted(_KNOWN_EXTERNAL_HARNESSES)))
        return f"Available harnesses: {known}"

    if verb == "sync":
        _, sec_err = _validate_mutation_permission(resolved_caller)
        if sec_err:
            return sec_err
        try:
            from openprogram.state.store.session import external_import
            results = external_import.import_transcripts(list(external_import.AGENTS))
            added = sum(1 for r in (results or []) if r.get("status") in ("created", "appended"))
            return f"[manage_session] synced external harness transcripts ({added} updated)."
        except Exception as exc:  # noqa: BLE001
            return f"[manage_session error] sync failed: {exc}"

    if verb == "inspect":
        if not ident:
            return "[manage_session error] `session` is required."
        row = _session_meta(db, ident)
        if row is None:
            with contextlib.suppress(AddressRefused, Exception):
                resolved = resolve_conversation(resolved_caller.session_id, ident)
                row = _session_meta(db, str(resolved["id"])) or resolved
        if row is None:
            return f"[manage_session error] session {ident!r} not found."
        sid = str(row["id"])
        if resolved_caller.authority_tier != "owner" and sid != resolved_caller.session_id:
            return "[manage_session error] paired callers may only inspect their own session."
        sess_harness, sess_model = resolve_session_harness(row, row.get("active_branch_id"))
        perm = _session_permission_mode(db, sid, row=row) or "(default)"
        return (
            f"Session {sid}:\n"
            f"  title: {row.get('title') or '(untitled)'}\n"
            f"  agent_id: {row.get('agent_id') or 'main'}\n"
            f"  harness: {sess_harness}  |  model={sess_model or '(default)'}\n"
            f"  permission_mode: {perm}  |  work_dir: {row.get('work_dir') or '(default)'}\n"
            f"  archived: {bool(row.get('archived'))}"
        )

    if verb in {"stop", "close"}:
        if resolved_caller.authority_tier != "owner":
            return "[close_agent error] only owner-authorized sessions may stop or archive sessions."
        if resolved_caller.permission_mode == "plan":
            return "[close_agent error] cannot stop or archive sessions while running in 'plan' permission_mode."
        if not ident:
            return "[close_agent error] `target` is required."
        from openprogram.runtime.execution.run_control.cancellation import cancel_session_executions
        from openprogram.runtime.jobs import get_runner

        runner = get_runner()
        job = runner.get_job(ident) if ":" not in ident else None
        if job is not None:
            runner._cancel_cascade(  # noqa: SLF001
                job.id,
                reason=reason or "stopped via bus_control",
                root_reason_code="cancel.parent",
            )
            return f"[close_agent] stopped execution_id={job.id}."

        row = _session_meta(db, ident)
        if row is None:
            with contextlib.suppress(AddressRefused, Exception):
                resolved = resolve_conversation(resolved_caller.session_id, ident)
                row = _session_meta(db, str(resolved["id"])) or resolved
        if row is None:
            return f"[close_agent error] session {ident!r} not found."
        sid = str(row["id"])
        if resolved_caller.session_id and sid == resolved_caller.session_id:
            return "[close_agent error] cannot close your own session."
        stopped = len(cancel_session_executions(sid) or [])
        should_archive = bool(archive) if stop_only is None else (not bool(stop_only))
        if archived is not None:
            should_archive = bool(archived)
        if should_archive and not row.get("archived"):
            db.set_archived(sid, True)
            return f"[close_agent] {row.get('title') or sid} ({sid}): stopped {stopped} execution(s) and archived session."
        return f"[close_agent] {row.get('title') or sid} ({sid}): stopped {stopped} execution(s) (session kept open)."

    if verb == "update":
        effective_perm, sec_err = _validate_mutation_permission(resolved_caller, permission_mode)
        if sec_err:
            return sec_err
        if not ident:
            return "[manage_session error] `session` is required."
        row = _session_meta(db, ident)
        if row is None:
            with contextlib.suppress(AddressRefused, Exception):
                resolved = resolve_conversation(resolved_caller.session_id, ident)
                row = _session_meta(db, str(resolved["id"])) or resolved
        if row is None:
            return f"[manage_session error] session {ident!r} not found."
        sid = str(row["id"])

        resolved_workdir: str | None = None
        if (working_dir or "").strip():
            resolved_workdir = os.path.abspath(os.path.expanduser(working_dir.strip()))
            if not os.path.isdir(resolved_workdir):
                return f"[manage_session error] working_dir {working_dir!r} does not exist or is not a directory."

        target_harness: str | None = None
        if (harness or "").strip():
            target_harness = normalize_harness_name(harness)
            if target_harness != "openprogram" and _provider_for_harness(target_harness) is None:
                return f"[manage_session error] unknown harness {harness!r}."

        changes: list[str] = []
        if (title or "").strip():
            db.update_session(sid, title=title.strip())
            changes.append(f"title={title.strip()!r}")
        if resolved_workdir is not None:
            db.update_session(sid, work_dir=resolved_workdir)
            with contextlib.suppress(Exception):
                from openprogram.state.store.project import project_store
                proj = project_store.resolve_project(resolved_workdir)
                db.update_session(sid, project_id=proj.id, work_dir=resolved_workdir)
            changes.append(f"work_dir={resolved_workdir}")

        branch_patch: dict[str, Any] = {}
        if (agent_id or "").strip():
            db.update_session(sid, agent_id=agent_id.strip())
            branch_patch["agent_id"] = agent_id.strip()
            changes.append(f"agent_id={agent_id.strip()}")
        if (permission_mode or "").strip() and effective_perm:
            branch_patch["permission_mode"] = effective_perm
            changes.append(f"permission_mode={effective_perm}")

        fresh_row = _session_meta(db, sid) or row
        active_bid = fresh_row.get("active_branch_id")
        if target_harness is not None:
            try:
                cur_cfg = config_for_branch(fresh_row, active_bid)
            except (BranchConfigConflict, Exception):
                cur_cfg = fresh_row
            branch_patch.update(_harness_branch_values(cur_cfg, target_harness, (model or "").strip()))
            changes.append(f"harness={target_harness}")
        elif (model or "").strip():
            m_raw = model.strip()
            if "/" in m_raw:
                prov, _, mod = m_raw.partition("/")
                branch_patch["provider_override"] = prov or None
                branch_patch["model_override"] = mod or None
            else:
                branch_patch["model_override"] = m_raw
            changes.append(f"model={m_raw}")

        if branch_patch:
            db.update_branch_config(sid, active_bid, branch_patch)
        if archived is not None:
            db.set_archived(sid, bool(archived))
            changes.append(f"archived={bool(archived)}")
        summary = ", ".join(changes) if changes else "no changes"
        return f"[manage_session] updated session_id={sid} ({summary})."

    return f"[manage_session error] unknown action {action!r}."


__all__ = [
    "CallerContext",
    "MODE_RANK",
    "bus_control",
    "bus_list",
    "bus_read",
    "bus_send",
    "bus_spawn",
    "mint_bus_token",
    "narrow_permission_mode",
    "resolve_caller",
    "revoke_bus_token",
    "session_in_any_room",
    "verify_bus_token",
]
