"""manage_session — inspect, create, configure, sync, and switch harnesses on sessions."""
from __future__ import annotations

import contextlib
import logging
import os
import uuid
from collections.abc import Mapping
from typing import Any

from openprogram.programs._authoring.helpers import current_session_id
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.agents.send_message.shared import _db, _last_text
from openprogram.runtime.permissions import tool_profiles
from openprogram.runtime.permissions.delegation import MODE_ORDER, stricter_mode

_log = logging.getLogger(__name__)

_OPENPROGRAM = "openprogram"
_RETURN_FIELDS = ("provider_override", "model_override", "thinking_effort")
_READ_ACTIONS = ("harnesses", "inspect")
#: How long the action ``sync`` waits before it answers with what is done.
_SYNC_WAIT_SECONDS = 5.0
MODE_RANK: dict[str, int] = {mode: idx for idx, mode in enumerate(MODE_ORDER)}

_HARNESS_ALIASES = {
    "openprogram": "openprogram",
    "native": "openprogram",
    "default": "openprogram",
    "codex": "codex",
    "codex cli": "codex",
    "codex-harness": "codex",
    "claude": "claude-code",
    "claude code": "claude-code",
    "claude_code": "claude-code",
    "claude-code": "claude-code",
    "claude-code-harness": "claude-code",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "antigravity cli": "antigravity",
    "antigravity-harness": "antigravity",
    "cursor": "cursor",
    "cursor-agent": "cursor",
    "cursor agent": "cursor",
    "cursor-harness": "cursor",
    "gemini": "gemini-cli",
    "gemini cli": "gemini-cli",
    "gemini_cli": "gemini-cli",
    "gemini-cli": "gemini-cli",
    "gemini-cli-harness": "gemini-cli",
    "deepseek": "deepseek-harness",
    "dsh": "deepseek-harness",
    "deepseek harness": "deepseek-harness",
    "deepseek_harness": "deepseek-harness",
    "deepseek-harness": "deepseek-harness",
    "hermes": "hermes",
    "hermes cli": "hermes",
    "hermes-harness": "hermes",
}

_DESCRIPTION = (
    "Inspect, create, configure, or sync sessions and external harnesses across "
    "OpenProgram and the external agents (Codex, Claude Code, Antigravity, Cursor, "
    "Gemini CLI, DeepSeek Harness, Hermes, Grok Build, OpenCode, Pi, Goose, GitHub "
    "Copilot CLI, and ACP agents the person added). Actions:\n"
    "  * action=\"harnesses\" — list all harnesses installed here, sign-in state, "
    "version, and available models, as last read (refresh=true starts every agent to read it "
    "again: only when the user asks for that);\n"
    "  * action=\"inspect\"   — inspect one session's full state (active harness, "
    "model, permission mode, workdir, queued inbox, running jobs, branches);\n"
    "  * action=\"create\"    — create a new standalone session (idle until "
    "send_message talks to it) with optional title, harness, model, working_dir, "
    "agent_id, permission_mode;\n"
    "  * action=\"update\"    — update an existing session's title, harness, model, "
    "working_dir, agent_id, permission_mode, or archived (true/false);\n"
    "  * action=\"sync\"      — sync conversations from installed external harness "
    "apps (Codex, Claude Code, Antigravity, Cursor, Gemini CLI, DeepSeek, Hermes) "
    "so newly started external sessions appear in list_agents and take messages."
)


def _norm_harness(value: str) -> str:
    folded = " ".join(str(value or "").split()).casefold()
    if folded in _HARNESS_ALIASES:
        return _HARNESS_ALIASES[folded]
    from openprogram.runtime.harnesses.acp.agents import named
    agent = named(folded)
    return agent.id if agent else folded.removesuffix("-harness")


def _broadcast_session(session_id: str, row: dict | None = None, *, created: bool = False) -> None:
    if (row or {}).get("private"):
        return      # no list shows it
    try:
        from openprogram.runtime import interface_link
        interface_link.broadcast({
            "type": "session_updated",
            "data": row or {"id": session_id},
        })
        if created:  # The lists of projects say which conversations each one has.
            interface_link.broadcast({"type": "projects_changed", "data": {}})
    except Exception:  # noqa: BLE001 - UI refresh only
        _log.debug("session_updated broadcast failed for %s", session_id, exc_info=True)


def _harness_values(current: dict, harness: str, entry: dict | None, explicit_model: str = "") -> dict:
    """Compute branch settings for switching a session's engine to ``harness``."""
    from openprogram.runtime.harnesses import provider_of

    was = current.get("harness") or _OPENPROGRAM
    kept = (
        current.get("harness_return")
        if was != _OPENPROGRAM
        else {key: current.get(key) for key in _RETURN_FIELDS}
    )
    kept = kept if isinstance(kept, dict) else {}
    if harness == _OPENPROGRAM:
        out = {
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
    picked_model = explicit_model.strip()
    if not picked_model:
        models = (entry or {}).get("models") or []
        first = next((m for m in models if m.get("default")), models[0] if models else None)
        picked_model = str((first or {}).get("id") or "default")
    return {
        "harness": harness,
        "harness_agent": None,
        "harness_return": kept,
        "provider_override": provider_of(harness),
        "model_override": picked_model,
        "thinking_effort": None,
    }


def _lookup_session_meta(db, session_id: str | None) -> dict | None:
    if not session_id:
        return None
    getter = getattr(db, "get_session_meta", None)
    if callable(getter):
        meta = getter(session_id)
        if meta is not None:
            return meta
    lister = getattr(db, "listed_session", None)
    if callable(lister):
        listed = lister(session_id)
        if listed is not None:
            return listed
    return db.get_session(session_id)


def _resolve_target_session(db, ident: str, *, include_archived: bool = True) -> tuple[dict | None, str | None]:
    needle = (ident or "").strip()
    if not needle:
        return None, "[manage_session error] `session_id` is required."
    if ":" in needle:
        prefix = needle.partition(":")[0].strip()
        # Only split `:` as `SID:HEAD` when the prefix is an actual existing
        # session; otherwise `needle` may be a session title containing `:`.
        if prefix and _lookup_session_meta(db, prefix) is not None:
            needle = prefix
    row = _lookup_session_meta(db, needle)
    if row is not None:
        return row, None
    rows = db.list_sessions(limit=500, include_archived=include_archived) or []
    matches = [r for r in rows if str(r.get("title") or "").strip().casefold() == needle.casefold()]
    if len(matches) == 1:
        full = _lookup_session_meta(db, str(matches[0]["id"])) or matches[0]
        return full, None
    if len(matches) > 1:
        ids = ", ".join(str(m["id"]) for m in matches[:8])
        return None, f"[manage_session error] multiple sessions match title {ident!r}: {ids}; pass the session_id."
    return None, f"[manage_session error] session {ident!r} not found (see list_agents scope='all')."


def _validate_agent_id(agent_id: str) -> str | None:
    """Return an error string if ``agent_id`` is neither built-in nor saved/imported."""
    aid = (agent_id or "").strip()
    if not aid:
        return None
    builtin_ids = {"main"}
    try:
        from openprogram.runtime.agent_registry.builtin_agents import BUILTINS
        builtin_ids.update(str(entry.get("id")) for entry in BUILTINS if entry.get("id"))
    except Exception:
        _log.debug("failed loading BUILTINS for agent check", exc_info=True)
    if aid in builtin_ids:
        return None
    try:
        from openprogram.runtime.agent_registry import manager
        if manager.get(aid) is not None:
            return None
    except Exception:
        _log.debug("failed checking agent_registry for %s", aid, exc_info=True)
    norm_h = _norm_harness(aid)
    if norm_h in _HARNESS_ALIASES.values() and norm_h != _OPENPROGRAM:
        return (
            f"[manage_session error] unknown agent_id {aid!r} — to run on an "
            f"external harness, pass harness={norm_h!r} instead."
        )
    return f"[manage_session error] unknown agent_id {aid!r} — pass a built-in or saved Agent id."


def _caller_security_context(db) -> tuple[bool, str | None]:
    """Return ``(is_owner, caller_active_permission_mode)`` for privilege checks."""
    from openprogram.runtime.permissions.modes import normalize_permission
    from openprogram.state.authority import normalize_authority

    is_owner = True
    caller_mode: str | None = None

    try:
        from openprogram.runtime.agent.turns.request import get_turn_request
        from openprogram.runtime.permissions.approvals.lifecycle import (
            current_permission_request,
        )
        req = get_turn_request()
        if req is not None:
            live_req = current_permission_request(req)
            auth = normalize_authority(live_req)
            if auth and auth.get("authority_tier") != "owner":
                is_owner = False
            caller_mode = normalize_permission(getattr(live_req, "permission_mode", None))
    except Exception:
        _log.debug("failed reading live turn_request authority", exc_info=True)

    cur = current_session_id()
    if cur:
        try:
            from openprogram.state.store import _current_turn_id
            turn_id = _current_turn_id.get()
            if turn_id:
                from openprogram.runtime.permissions.authority import authority_from_message
                auth = authority_from_message(cur, str(turn_id))
                if auth and auth.get("authority_tier") != "owner":
                    is_owner = False
        except Exception:
            _log.debug("failed checking turn authority", exc_info=True)
        if caller_mode is None:
            try:
                from openprogram.runtime.conversation.session_settings.session_config import (
                    resolve_branch_settings,
                )
                parent_row = _lookup_session_meta(db, cur)
                if parent_row:
                    resolved_settings = resolve_branch_settings(
                        cur, parent_row.get("active_branch_id"), row=parent_row,
                    )
                    caller_mode = normalize_permission(resolved_settings.values.get("permission_mode"))
            except Exception:
                parent_row = _lookup_session_meta(db, cur) or {}
                caller_mode = normalize_permission(parent_row.get("permission_mode"))

    # Also clamp by active background job's stored turn_request permission_mode
    # when called inside a delegated sub-agent job.
    try:
        from openprogram.runtime.jobs import get_runner
        from openprogram.runtime.jobs.runner import _current_job_id
        cur_job_id = _current_job_id.get()
        if cur_job_id:
            runner = get_runner()
            exec_store = getattr(runner, "_execution_store", None)
            if exec_store is not None:
                stored = exec_store.get_job_agent_input(cur_job_id) or {}
                job_mode = normalize_permission((stored.get("turn_request") or {}).get("permission_mode"))
                if job_mode:
                    caller_mode = stricter_mode(caller_mode, job_mode) or job_mode
    except Exception:
        _log.debug("failed checking job permission_mode", exc_info=True)

    return is_owner, caller_mode


def _check_mutation_security(db, requested_perm: str = "") -> tuple[str | None, str | None, str | None]:
    """Validate authority and ``MODE_RANK`` before any session mutation.

    Returns ``(normalized_requested_perm, caller_mode, error_or_None)``.
    """
    from openprogram.runtime.permissions.modes import VALID_PERMISSION, normalize_permission

    is_owner, caller_mode = _caller_security_context(db)
    if not is_owner:
        return None, caller_mode, "[manage_session error] only owner turns may create, update, or sync sessions."
    if caller_mode == "plan":
        return None, caller_mode, (
            "[manage_session error] cannot create, update, or sync sessions "
            "while running in 'plan' permission_mode."
        )
    raw = (requested_perm or "").strip()
    if not raw:
        return None, caller_mode, None
    norm_perm = normalize_permission(raw)
    if norm_perm is None:
        return None, caller_mode, (
            f"[manage_session error] unknown permission_mode {raw!r} — "
            f"use one of {sorted(VALID_PERMISSION)}."
        )
    if caller_mode and MODE_RANK[norm_perm] > MODE_RANK[caller_mode]:
        return None, caller_mode, (
            f"[manage_session error] cannot escalate permission_mode to {norm_perm!r} "
            f"(looser than caller's active permission_mode {caller_mode!r})."
        )
    return norm_perm, caller_mode, None


def _bind_session_workdir(db, sid: str, resolved_workdir: str) -> None:
    """Resolve the project for ``resolved_workdir`` and bind ``sid`` to it so
    ``project_workdir_for(sid)`` updates immediately."""
    from openprogram.state.store.project import project_store
    from openprogram.state.store.project.relocate_node import record_move

    proj = project_store.resolve_project(resolved_workdir)
    left = project_store.project_for_session(sid) or project_store.get_default_project()
    db.update_session(sid, project_id=proj.id, work_dir=resolved_workdir)
    if left is not None and left.id != proj.id and db.has_nodes(sid):
        # The memory finds there which projects have its earlier turns already.
        record_move(db, sid, old_project_id=left.id, new_project_id=proj.id, old_name=left.name, new_name=proj.name)


def _effective_inspect_workdir(sid: str, row: dict) -> str:
    """Prefer ``project_workdir_for(sid)`` so displayed workdir matches execution."""
    try:
        from openprogram.runtime.conversation.session_settings.workdir import (
            project_workdir_for,
        )
        from openprogram.state.store.project import project_store
        proj = project_store.project_for_session(sid)
        if proj is None and row.get("project_id"):
            proj = project_store.get_project(str(row["project_id"]))
        if proj is not None and not proj.is_default:
            pw = project_workdir_for(sid)
            if pw is not None:
                return str(pw)
            if proj.path:
                return str(proj.path)
    except Exception:
        _log.debug("failed reading bound project path", exc_info=True)
    if row.get("work_dir"):
        return str(row["work_dir"])
    if isinstance(row.get("imported_from"), dict) and row["imported_from"].get("cwd"):
        return str(row["imported_from"]["cwd"])
    try:
        from openprogram.runtime.conversation.session_settings.workdir import (
            project_workdir_for,
        )
        pw = project_workdir_for(sid)
        if pw is not None:
            return str(pw)
    except Exception:
        _log.debug("failed reading project_workdir_for", exc_info=True)
    return "(default)"


def _action_harnesses(refresh: bool) -> str:
    from openprogram.runtime.harnesses.machine import MachineAgentError, of_session
    from openprogram.runtime.harnesses.models import kept_harnesses, list_harnesses

    try:
        machine = of_session(current_session_id() or "")
    except MachineAgentError as exc:
        return f"[manage_session error] {exc}"
    # Reading an agent starts it, which may renew its sign-in or ask the person for the keychain.
    entries = list_harnesses(refresh=True, machine=machine) if refresh else kept_harnesses(machine)
    where = f" on {machine.name}, where this conversation's project is" if machine is not None else ""
    lines = [f"Available execution engines{where} (1 native + {len(entries)} external harnesses):",
             "- openprogram (native OpenProgram loop) [ready]"]
    for entry in entries:
        hid = entry.get("id") or "?"
        label = entry.get("label") or hid
        installed = bool(entry.get("installed"))
        signed_in = bool(entry.get("signedIn"))
        ver = str(entry.get("version") or "").strip()
        flags = ["installed" if installed else "not installed"]
        if installed:
            flags.append("signed_in" if signed_in else "not_signed_in")
        if ver:
            flags.append(f"v{ver}")
        if entry.get("error") in ("this_computer_only", "unreachable"):
            flags = [str(entry["error"])]
        if entry.get("unread"):
            flags = ["not read yet"]
        models = [str(m.get("id")) for m in (entry.get("models") or []) if m.get("id")]
        default_m = next((str(m.get("id")) for m in (entry.get("models") or []) if m.get("default") and m.get("id")), None)
        model_info = ""
        if models:
            shown = ", ".join(models[:10]) + (" ..." if len(models) > 10 else "")
            model_info = f" | default={default_m or models[0]} | models=[{shown}]"
        lines.append(f"- {hid} ({label}) [{' | '.join(flags)}]{model_info}")
    return "\n".join(lines)


def _action_inspect(db, session_id: str) -> str:
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.runtime.conversation.peer_agents.delivery import (
        resolve_session_harness,
    )
    from openprogram.runtime.conversation.run_control import is_turn_running
    from openprogram.runtime.execution import default_store
    from openprogram.state.store.session.branch_config import (
        BranchConfigConflict,
        config_for_branch,
    )

    target = session_id or (current_session_id() or "")
    row, err = _resolve_target_session(db, target)
    if err or row is None:
        return err or "[manage_session error] session not found."
    sid = str(row["id"])
    try:
        cfg = config_for_branch(row, row.get("active_branch_id"))
    except (BranchConfigConflict, Exception):
        cfg = row
    harness, resolved_model = resolve_session_harness(row, row.get("active_branch_id"))
    provider = cfg.get("provider_override") or row.get("provider_override") or "(default)"
    model = resolved_model or cfg.get("model_override") or row.get("model_override") or "(default)"
    perm = cfg.get("permission_mode") or row.get("permission_mode") or "(default)"
    workdir = _effective_inspect_workdir(sid, row)
    busy = bool(is_turn_running(sid))
    queued = inbox.pending_count(sid)
    running = [ex.execution_id for ex in default_store().list_nonterminal(session_id=sid)]
    branches = db.list_branches(sid) or []
    lines = [
        f"Session {sid}:",
        f"  title: {row.get('title') or '(untitled)'}",
        f"  agent_id: {cfg.get('agent_id') or row.get('agent_id') or 'main'}",
        f"  harness: {harness}  |  provider={provider}  |  model={model}",
        f"  permission_mode: {perm}  |  work_dir: {workdir}",
        f"  status: {'busy' if busy else 'idle'}  |  archived: {bool(row.get('archived'))}  |  queued_inbox: {queued}",
        f"  head_id: {row.get('head_id') or '(none)'}  |  active_branch_id: {row.get('active_branch_id') or '(default)'}",
        f"  source: {row.get('source') or '(web)'}",
    ]
    if running:
        lines.append(f"  active_executions: {', '.join(running)}")
    if isinstance(row.get("imported_from"), dict):
        imp = row["imported_from"]
        lines.append(f"  imported_from: agent={imp.get('agent')} source_id={imp.get('source_id')}")
    if branches:
        lines.append(f"  branches ({len(branches)}):")
        for b in branches[:12]:
            head = b.get("head_msg_id") or "?"
            bname = f" «{b['name']}»" if b.get("name") else ""
            lines.append(f"    - {sid}:{head}{bname}")
    preview = _last_text(sid, head_id=row.get("head_id"))
    if preview:
        lines.append(f"  latest_message: “{preview}”")
    return "\n".join(lines)


def _validate_harness_choice(harness_norm: str, session_id: str = "") -> tuple[dict | None, str | None]:
    """The harness as it is where ``session_id``'s project is, and why it cannot run there. "" is this computer."""
    from openprogram.runtime.harnesses import HARNESS_IDS, provider_of
    from openprogram.runtime.harnesses.machine import MachineAgentError, of_session
    from openprogram.runtime.harnesses.models import read_harness

    if harness_norm == _OPENPROGRAM:
        return None, None
    if provider_of(harness_norm) is None:
        known = ", ".join((_OPENPROGRAM, *sorted(set(HARNESS_IDS.values()))))
        return None, f"[manage_session error] unknown harness {harness_norm!r} — choose from: {known}."
    try:
        machine = of_session(session_id) if session_id else None
    except MachineAgentError as exc:
        return None, f"[manage_session error] {exc}"
    entry = read_harness(harness_norm, machine=machine) if machine is not None else read_harness(harness_norm)
    where = machine.name if machine is not None else "this computer"
    if entry.get("error") == "this_computer_only":
        return entry, f"[manage_session error] harness {harness_norm!r} runs on this computer only, and the project is on {where}."
    if entry.get("error") == "unreachable":
        return entry, f"[manage_session error] {where} does not answer: {entry.get('detail') or 'connection error'}"
    if not entry.get("installed"):
        return entry, f"[manage_session error] harness {harness_norm!r} is not installed on {where}."
    return entry, None


def _action_create(
    db, *, title: str, harness: str, model: str, working_dir: str, agent_id: str, permission_mode: str,
) -> str:
    from openprogram.runtime.permissions.modes import global_default_permission
    from openprogram.state.store.session.branch_config import (
        BranchConfigConflict,
        config_for_branch,
    )

    norm_perm, caller_mode, sec_err = _check_mutation_security(db, permission_mode)
    if sec_err:
        return sec_err

    resolved_workdir: str | None = None
    if (working_dir or "").strip():
        resolved_workdir = os.path.abspath(os.path.expanduser(working_dir.strip()))
        if not os.path.isdir(resolved_workdir):
            return f"[manage_session error] working_dir {working_dir!r} does not exist or is not a directory."

    chosen_harness = _norm_harness(harness) if (harness or "").strip() else _OPENPROGRAM
    # Without a folder of its own the new conversation is in the caller's project.
    entry, h_err = _validate_harness_choice(chosen_harness, "" if resolved_workdir else current_session_id() or "")
    if h_err:
        return h_err

    if (agent_id or "").strip():
        a_err = _validate_agent_id(agent_id.strip())
        if a_err:
            return a_err

    cur = current_session_id()
    parent_row = (_lookup_session_meta(db, cur) or {}) if cur else {}
    extra: dict[str, Any] = {}
    inherited_project_id: str | None = None
    if resolved_workdir is not None:
        extra["work_dir"] = resolved_workdir
    else:
        if parent_row.get("project_id"):
            inherited_project_id = str(parent_row["project_id"])
            extra["project_id"] = inherited_project_id
        elif cur:
            with contextlib.suppress(Exception):
                from openprogram.state.store.project import project_store
                p_proj = project_store.project_for_session(cur)
                if p_proj is not None and not p_proj.is_default:
                    inherited_project_id = p_proj.id
                    extra["project_id"] = inherited_project_id
        if parent_row.get("work_dir"):
            extra["work_dir"] = parent_row["work_dir"]

    fallback_agent = str(parent_row.get("agent_id") or "main")
    if fallback_agent == "session-manager" or chosen_harness != _OPENPROGRAM:
        fallback_agent = "main"
    chosen_agent = (agent_id or "").strip() or fallback_agent
    if not (agent_id or "").strip():
        if _validate_agent_id(chosen_agent) is not None:
            chosen_agent = "main"

    if parent_row.get("private"):
        # It is private as the conversation it comes from, and ends with it.
        extra.update(private=True, private_of=cur, _user_titled=True)

    new_sid = f"local_{uuid.uuid4()}"
    db.create_session(
        new_sid,
        chosen_agent,
        title=(title or "").strip() or "New managed session",
        source="web",
        **extra,
    )
    if resolved_workdir is not None:
        with contextlib.suppress(Exception):
            _bind_session_workdir(db, new_sid, resolved_workdir)
    elif inherited_project_id and hasattr(db, "assign_project"):
        with contextlib.suppress(Exception):
            db.assign_project(new_sid, inherited_project_id)

    branch_patch: dict[str, Any] = {}
    row = _lookup_session_meta(db, new_sid) or {}
    active_bid = row.get("active_branch_id")
    if chosen_harness != _OPENPROGRAM or (model or "").strip():
        try:
            cur_cfg = config_for_branch(row, active_bid)
        except (BranchConfigConflict, Exception):
            cur_cfg = row
        branch_patch.update(_harness_values(cur_cfg, chosen_harness, entry, (model or "").strip()))
    effective_perm = norm_perm
    if not effective_perm and caller_mode:
        default_perm = global_default_permission()
        if MODE_RANK.get(caller_mode, 0) < MODE_RANK.get(default_perm, 3):
            effective_perm = caller_mode
    if effective_perm:
        branch_patch["permission_mode"] = effective_perm
    if branch_patch:
        db.update_branch_config(new_sid, active_bid, branch_patch)
    _broadcast_session(new_sid, _lookup_session_meta(db, new_sid), created=True)
    return (
        f"[manage_session] created session_id={new_sid} "
        f"[agent={chosen_agent} | harness={chosen_harness}] "
        f"title={(title or '').strip() or 'New managed session'!r}. "
        f"Start chatting with send_message(to={new_sid!r}, message=…)."
    )


def _action_update(
    db, *, session_id: str, title: str, harness: str, model: str,
    working_dir: str, agent_id: str, permission_mode: str, archived: bool | None,
) -> str:
    from openprogram.runtime.events import emit_ws_frame
    from openprogram.state.store.session.branch_config import (
        BranchConfigConflict,
        config_for_branch,
    )

    # 1. Validate caller authority & permission_mode escalation BEFORE any mutation.
    norm_perm, _caller_mode, sec_err = _check_mutation_security(db, permission_mode)
    if sec_err:
        return sec_err

    # 2. Resolve target session and validate ALL parameters BEFORE mutating db.
    row, err = _resolve_target_session(db, session_id)
    if err or row is None:
        return err or "[manage_session error] session not found."
    sid = str(row["id"])

    resolved_workdir: str | None = None
    if (working_dir or "").strip():
        resolved_workdir = os.path.abspath(os.path.expanduser(working_dir.strip()))
        if not os.path.isdir(resolved_workdir):
            return f"[manage_session error] working_dir {working_dir!r} does not exist or is not a directory."

    clean_agent = (agent_id or "").strip()
    if clean_agent:
        a_err = _validate_agent_id(clean_agent)
        if a_err:
            return a_err

    h_raw = (harness or "").strip()
    m_raw = (model or "").strip()
    target_harness: str | None = None
    entry: dict | None = None
    if h_raw:
        target_harness = _norm_harness(h_raw)
        entry, h_err = _validate_harness_choice(target_harness, "" if resolved_workdir else sid)
        if h_err:
            return h_err

    # 3. Apply validated mutations.
    changes: list[str] = []
    if (title or "").strip():
        db.update_session(sid, title=title.strip())
        changes.append(f"title={title.strip()!r}")

    if resolved_workdir is not None:
        try:
            _bind_session_workdir(db, sid, resolved_workdir)
        except Exception as exc:  # noqa: BLE001
            return f"[manage_session error] failed binding working_dir {working_dir!r}: {exc}"
        changes.append(f"work_dir={resolved_workdir}")

    branch_patch: dict[str, Any] = {}
    if clean_agent:
        db.update_session(sid, agent_id=clean_agent)
        branch_patch["agent_id"] = clean_agent
        changes.append(f"agent_id={clean_agent}")

    if norm_perm:
        branch_patch["permission_mode"] = norm_perm
        changes.append(f"permission_mode={norm_perm}")

    fresh_row = _lookup_session_meta(db, sid) or row
    active_bid = fresh_row.get("active_branch_id")
    if target_harness is not None:
        try:
            cur_cfg = config_for_branch(fresh_row, active_bid)
        except (BranchConfigConflict, Exception):
            cur_cfg = fresh_row
        branch_patch.update(_harness_values(cur_cfg, target_harness, entry, m_raw))
        changes.append(f"harness={target_harness}")
        if branch_patch.get("model_override"):
            changes.append(f"model={branch_patch['model_override']}")
    elif m_raw:
        if "/" in m_raw:
            prov, _, mod = m_raw.partition("/")
            if prov:
                branch_patch["provider_override"] = prov
            branch_patch["model_override"] = mod or "default"
        else:
            branch_patch["model_override"] = m_raw
        changes.append(f"model={m_raw}")

    if branch_patch:
        db.update_branch_config(sid, active_bid, branch_patch)
        emit_ws_frame({"type": "agent_settings_changed", "data": {"session_id": sid}})

    if archived is not None:
        db.set_archived(sid, bool(archived))
        changes.append(f"archived={bool(archived)}")

    if not changes:
        return f"[manage_session] no changes requested for {sid}."
    _broadcast_session(sid, _lookup_session_meta(db, sid))
    return f"[manage_session] updated {sid}: {', '.join(changes)}."


def _action_sync(db, harness: str) -> str:
    _, _, sec_err = _check_mutation_security(db)
    if sec_err:
        return sec_err
    from openprogram.state.store.session.external_import import live

    want = _norm_harness(harness) if (harness or "").strip() else ""
    if want and want != _OPENPROGRAM:
        from openprogram.runtime.harnesses import HARNESS_IDS
        if want not in set(HARNESS_IDS.values()):
            known = ", ".join(sorted(set(HARNESS_IDS.values())))
            return f"[manage_session error] unknown harness {harness!r} — choose from: {known}."
    done = live.sync_now({want} if want else None, _SYNC_WAIT_SECONDS, store=db)
    combined = done.results
    changed = [r for r in combined if r.get("status") not in ("unchanged", "deferred")]
    for r in changed:
        if r.get("session_id"):
            _broadcast_session(str(r["session_id"]), _lookup_session_meta(db, str(r["session_id"])))
    unfinished = "" if done.finished else (
        f"\n[manage_session sync] the sync goes on after {_SYNC_WAIT_SECONDS:g} s: this is what it did until now.")
    if not combined:
        return f"[manage_session sync] {'no external harness sessions found to sync' if done.finished else 'nothing changed yet'}.{unfinished}"
    summary = [
        f"  - session={r.get('session_id') or '?'} ({r.get('status') or 'synced'}, +{r.get('turns_added', 0)} turns)"
        for r in changed[:20]
    ]
    head = f"[manage_session sync] scanned {len(combined)} external conversation(s); {len(changed)} created/updated."
    return "\n".join([head, *summary]) + unfinished


def _manage_session_impl(
    action: str,
    session_id: str = "",
    title: str = "",
    harness: str = "",
    model: str = "",
    working_dir: str = "",
    agent_id: str = "",
    permission_mode: str = "",
    archived: bool | None = None,
    refresh: bool = False,
) -> str:
    act = (action or "").strip().lower()
    if act not in ("harnesses", "inspect", "create", "update", "sync"):
        return (
            f"[manage_session error] unknown action {action!r} — use one of "
            "'harnesses', 'inspect', 'create', 'update', or 'sync'."
        )
    db = _db()
    if act == "harnesses":
        return _action_harnesses(refresh=bool(refresh))
    if act == "inspect":
        return _action_inspect(db, session_id)
    if act == "create":
        return _action_create(
            db, title=title, harness=harness, model=model,
            working_dir=working_dir, agent_id=agent_id, permission_mode=permission_mode,
        )
    if act == "update":
        return _action_update(
            db, session_id=session_id, title=title, harness=harness, model=model,
            working_dir=working_dir, agent_id=agent_id,
            permission_mode=permission_mode, archived=archived,
        )
    return _action_sync(db, harness=harness)


def _action_of(args: Mapping[str, Any] | None) -> str:
    return str((args or {}).get("action") or "").strip().lower()


def _reads_only(args: Mapping[str, Any] | None) -> bool:
    return _action_of(args) in _READ_ACTIONS


def _capability(args: Mapping[str, Any] | None) -> str:
    return "fs.read" if _reads_only(args) else "runtime.control"


tool_profiles.register(
    "manage_session",
    tool_profiles.ToolProfile(
        capability=_capability,
        reads_only=_reads_only,
    ),
)


@function(name="manage_session", description=_DESCRIPTION, toolset=["core"])
def manage_session(
    action: str,
    session_id: str = "",
    title: str = "",
    harness: str = "",
    model: str = "",
    working_dir: str = "",
    agent_id: str = "",
    permission_mode: str = "",
    archived: bool | None = None,
    refresh: bool = False,
) -> str:
    """Inspect, create, configure, or sync sessions and external harnesses.

    Args:
        action: One of ``"harnesses"``, ``"inspect"``, ``"create"``,
            ``"update"``, or ``"sync"``.
        session_id: Target session id or exact title (for inspect/update).
        title: Title to set on create or update.
        harness: Execution engine (``openprogram``, ``codex``, ``claude-code``,
            ``antigravity``, ``cursor``, ``gemini-cli``, ``deepseek-harness``,
            ``hermes``); also filters ``action="sync"``.
        model: Optional model id (or ``provider/model``) for create/update.
        working_dir: Working folder path for create/update.
        agent_id: Built-in or saved Agent id to bind on create/update.
        permission_mode: Permission mode (``ask``, ``plan``, ``acceptEdits``,
            ``auto``, ``bypass``) on create/update.
        archived: Archive (true) or restore (false) on update.
        refresh: Start every installed harness to read it again (with ``action="harnesses"``).
    """
    return _manage_session_impl(
        action=action,
        session_id=session_id,
        title=title,
        harness=harness,
        model=model,
        working_dir=working_dir,
        agent_id=agent_id,
        permission_mode=permission_mode,
        archived=archived,
        refresh=refresh,
    )
