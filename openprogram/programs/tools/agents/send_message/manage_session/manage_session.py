"""manage_session — inspect, create, configure, sync, and switch harnesses on sessions."""
from __future__ import annotations

import logging
import os
import uuid
from typing import Any

from openprogram.programs._authoring.helpers import current_session_id
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.agents.send_message.shared import _db, _last_text

_log = logging.getLogger(__name__)

_OPENPROGRAM = "openprogram"
_RETURN_FIELDS = ("provider_override", "model_override", "thinking_effort")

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
    "OpenProgram and all 7 external frameworks (Codex, Claude Code, Antigravity, "
    "Cursor, Gemini CLI, DeepSeek Harness, Hermes). Actions:\n"
    "  * action=\"harnesses\" — list all harnesses installed here, sign-in state, "
    "version, and available models (pass refresh=true to re-probe);\n"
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
    return _HARNESS_ALIASES.get(folded, folded)


def _broadcast_session(session_id: str, row: dict | None = None) -> None:
    try:
        from openprogram.runtime import interface_link
        interface_link.broadcast({
            "type": "session_updated",
            "data": row or {"id": session_id},
        })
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


def _resolve_target_session(db, ident: str, *, include_archived: bool = True) -> tuple[dict | None, str | None]:
    needle = (ident or "").strip()
    if not needle:
        return None, "[manage_session error] `session_id` is required."
    if ":" in needle:
        needle = needle.partition(":")[0].strip()
    row = db.get_session(needle)
    if row is not None:
        return row, None
    rows = db.list_sessions(limit=500, include_archived=include_archived) or []
    matches = [r for r in rows if str(r.get("title") or "").strip().casefold() == needle.casefold()]
    if len(matches) == 1:
        full = db.get_session(matches[0]["id"]) or matches[0]
        return full, None
    if len(matches) > 1:
        ids = ", ".join(str(m["id"]) for m in matches[:8])
        return None, f"[manage_session error] multiple sessions match title {ident!r}: {ids}; pass the session_id."
    return None, f"[manage_session error] session {ident!r} not found (see list_agents scope='all')."


def _action_harnesses(refresh: bool) -> str:
    from openprogram.runtime.harnesses.models import list_harnesses

    entries = list_harnesses(refresh=bool(refresh))
    lines = ["Available execution engines (1 native + 7 external harnesses):", "- openprogram (native OpenProgram loop) [ready]"]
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
    from openprogram.runtime.conversation.run_control import is_turn_running
    from openprogram.runtime.execution import default_store
    from openprogram.state.store.session.branch_config import config_for_branch

    target = session_id or (current_session_id() or "")
    row, err = _resolve_target_session(db, target)
    if err or row is None:
        return err or "[manage_session error] session not found."
    sid = str(row["id"])
    cfg = config_for_branch(row, row.get("active_branch_id"))
    harness = cfg.get("harness") or row.get("harness") or (
        row["imported_from"].get("agent") if isinstance(row.get("imported_from"), dict) else None
    ) or _OPENPROGRAM
    provider = cfg.get("provider_override") or row.get("provider_override") or "(default)"
    model = cfg.get("model_override") or row.get("model_override") or "(default)"
    perm = cfg.get("permission_mode") or row.get("permission_mode") or "(default)"
    workdir = row.get("work_dir") or (
        row["imported_from"].get("cwd") if isinstance(row.get("imported_from"), dict) else ""
    ) or "(default)"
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


def _validate_harness_choice(harness_norm: str) -> tuple[dict | None, str | None]:
    from openprogram.runtime.harnesses import HARNESS_IDS
    from openprogram.runtime.harnesses.models import read_harness

    if harness_norm == _OPENPROGRAM:
        return None, None
    if harness_norm not in set(HARNESS_IDS.values()):
        known = ", ".join((_OPENPROGRAM, *sorted(set(HARNESS_IDS.values()))))
        return None, f"[manage_session error] unknown harness {harness_norm!r} — choose from: {known}."
    entry = read_harness(harness_norm)
    if not entry.get("installed"):
        return entry, f"[manage_session error] harness {harness_norm!r} is not installed on this computer."
    return entry, None


def _action_create(
    db, *, title: str, harness: str, model: str, working_dir: str, agent_id: str, permission_mode: str,
) -> str:
    from openprogram.runtime.permissions.modes import VALID_PERMISSION
    from openprogram.state.store.session.branch_config import config_for_branch

    extra: dict[str, Any] = {}
    if working_dir:
        resolved = os.path.abspath(os.path.expanduser(working_dir))
        if not os.path.isdir(resolved):
            return f"[manage_session error] working_dir {working_dir!r} does not exist or is not a directory."
        extra["work_dir"] = resolved
    perm = (permission_mode or "").strip()
    if perm and perm not in VALID_PERMISSION:
        return f"[manage_session error] unknown permission_mode {perm!r} — use one of {sorted(VALID_PERMISSION)}."

    chosen_harness = _norm_harness(harness) if (harness or "").strip() else _OPENPROGRAM
    entry, h_err = _validate_harness_choice(chosen_harness)
    if h_err:
        return h_err

    cur = current_session_id()
    parent_row = (db.get_session(cur) or {}) if cur else {}
    if not extra and parent_row.get("project_id"):
        extra["project_id"] = parent_row["project_id"]
    if not extra and parent_row.get("work_dir"):
        extra["work_dir"] = parent_row["work_dir"]

    fallback_agent = str(parent_row.get("agent_id") or "main")
    if fallback_agent == "session-manager" or chosen_harness != _OPENPROGRAM:
        fallback_agent = "main"
    chosen_agent = (agent_id or "").strip() or fallback_agent
    new_sid = f"local_{uuid.uuid4()}"
    db.create_session(
        new_sid,
        chosen_agent,
        title=(title or "").strip() or "New managed session",
        source="web",
        **extra,
    )
    branch_patch: dict[str, Any] = {}
    if chosen_harness != _OPENPROGRAM or (model or "").strip():
        row = db.get_session(new_sid) or {}
        branch_patch.update(_harness_values(config_for_branch(row, None), chosen_harness, entry, (model or "").strip()))
    if perm:
        branch_patch["permission_mode"] = perm
    if branch_patch:
        db.update_branch_config(new_sid, None, branch_patch)
    _broadcast_session(new_sid, db.get_session(new_sid))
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
    from openprogram.runtime.permissions.modes import VALID_PERMISSION
    from openprogram.state.store.session.branch_config import config_for_branch

    row, err = _resolve_target_session(db, session_id)
    if err or row is None:
        return err or "[manage_session error] session not found."
    sid = str(row["id"])
    changes: list[str] = []

    if (title or "").strip():
        db.update_session(sid, title=title.strip())
        changes.append(f"title={title.strip()!r}")

    if (working_dir or "").strip():
        resolved = os.path.abspath(os.path.expanduser(working_dir.strip()))
        if not os.path.isdir(resolved):
            return f"[manage_session error] working_dir {working_dir!r} does not exist or is not a directory."
        db.update_session(sid, work_dir=resolved)
        changes.append(f"work_dir={resolved}")

    branch_patch: dict[str, Any] = {}
    if (agent_id or "").strip():
        aid = agent_id.strip()
        db.update_session(sid, agent_id=aid)
        branch_patch["agent_id"] = aid
        changes.append(f"agent_id={aid}")

    if (permission_mode or "").strip():
        perm = permission_mode.strip()
        if perm not in VALID_PERMISSION:
            return f"[manage_session error] unknown permission_mode {perm!r} — use one of {sorted(VALID_PERMISSION)}."
        branch_patch["permission_mode"] = perm
        changes.append(f"permission_mode={perm}")

    h_raw = (harness or "").strip()
    m_raw = (model or "").strip()
    if h_raw:
        target_harness = _norm_harness(h_raw)
        entry, h_err = _validate_harness_choice(target_harness)
        if h_err:
            return h_err
        cur_cfg = config_for_branch(row, row.get("active_branch_id"))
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
        db.update_branch_config(sid, None, branch_patch)
        emit_ws_frame({"type": "agent_settings_changed", "data": {"session_id": sid}})

    if archived is not None:
        db.set_archived(sid, bool(archived))
        changes.append(f"archived={bool(archived)}")

    if not changes:
        return f"[manage_session] no changes requested for {sid}."
    _broadcast_session(sid, db.get_session(sid))
    return f"[manage_session] updated {sid}: {', '.join(changes)}."


def _action_sync(db, harness: str) -> str:
    from openprogram.state.store.session.external_import import app_sync, codex_sync

    want = _norm_harness(harness) if (harness or "").strip() else ""
    codex_res: list[dict[str, Any]] = []
    app_res: list[dict[str, Any]] = []
    if not want or want == "codex":
        codex_res = codex_sync.sync(store=db) or []
    if want != "codex":
        found = None
        if want:
            item_agent = want.replace("-", "_")
            found = [item for item in app_sync.items() if item.agent == item_agent or item.agent.replace("_", "-") == want]
        app_res = app_sync.sync(store=db, found=found) or []

    combined = [*codex_res, *app_res]
    changed = [r for r in combined if r.get("status") not in ("unchanged", "deferred")]
    for r in changed:
        if r.get("session_id"):
            _broadcast_session(str(r["session_id"]), db.get_session(str(r["session_id"])))
    if not combined:
        return "[manage_session sync] no external harness sessions found to sync."
    summary = [
        f"  - session={r.get('session_id') or '?'} ({r.get('status') or 'synced'}, +{r.get('turns_added', 0)} turns)"
        for r in changed[:20]
    ]
    head = f"[manage_session sync] scanned {len(combined)} external conversation(s); {len(changed)} created/updated."
    return "\n".join([head, *summary]) if summary else head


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
        refresh: Re-probe installed harnesses (with ``action="harnesses"``).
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
