"""Headless CLI and cross-session orchestration REST routes on the live Worker.

Exposes owner-authorized endpoints under ``/api/sessions/cross/*`` so headless
``openprogram sessions ...`` and ``openprogram subagent merge`` commands execute
inside the live Worker's ``JobRunner``, ``inbox``, ``notices``, and in-memory
session index, updating open Desktop App windows immediately.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import time
import uuid
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import Both, chinese_of, tr
from openprogram.interfaces.server.caller import authority_of


_log = logging.getLogger(__name__)

_PROJECT_WARM_MARKERS = (
    ".git", ".hg", ".svn", "pyproject.toml", "setup.py", "setup.cfg",
    "package.json", "Cargo.toml", "go.mod", "pom.xml", "build.gradle",
    "build.gradle.kts", "CMakeLists.txt", "Makefile", "composer.json",
    "Gemfile", "Package.swift", "build.zig", "meson.build", "mix.exs",
    "pubspec.yaml", "deno.json", "tsconfig.json",
)


def _schedule_session_code_index_warmup(folder: str | None) -> None:
    """Trigger non-blocking ``RepoCodeIndex`` and LSP warm-up when binding a session to a code project."""
    if not folder or not any(os.path.exists(os.path.join(folder, m)) for m in _PROJECT_WARM_MARKERS):
        return
    try:
        from openprogram.state.code_index_warmup import schedule_repo_index_warmup

        schedule_repo_index_warmup(folder)
    except Exception:  # noqa: BLE001 - session creation/update must never fail on warmup
        _log.debug("session code index auto-warm skipped for %s", folder, exc_info=True)
    try:
        from openprogram.host.lsp import prewarm_workspace

        prewarm_workspace(folder, auto=True)
    except Exception:  # noqa: BLE001 - session creation/update must never fail on LSP warmup
        _log.debug("session LSP prewarm skipped for %s", folder, exc_info=True)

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


def normalize_harness_id(value: str | None) -> str:
    folded = " ".join(str(value or "").split()).casefold()
    if not folded:
        return ""
    return _HARNESS_ALIASES.get(folded, folded.removesuffix("-harness"))


def validate_known_harness(harness_norm: str) -> str | None:
    """Return an error string if ``harness_norm`` is not a recognized engine."""
    if not harness_norm or harness_norm == _OPENPROGRAM:
        return None
    from openprogram.runtime.harnesses import HARNESS_IDS

    known = set(HARNESS_IDS.values())
    if harness_norm not in known:
        choices = ", ".join((_OPENPROGRAM, *sorted(known)))
        return Both(f"Unknown harness {harness_norm!r}; choose from: {choices}", f"没有运行方式 {harness_norm!r}，可用：{choices}")
    return None


def _not_found(target: str) -> Both:
    return Both(f"Target {target!r} not found", f"没有目标 {target!r}")


def _no_session(target: str) -> Both:
    return Both(f"Session {target!r} not found", f"没有对话 {target!r}")


def _no_directory(cwd: str) -> Both:
    return Both(f"Working directory {cwd!r} does not exist or is not a directory", f"工作目录 {cwd!r} 不存在，或不是目录")


def _unverified(what: str, what_zh: str) -> Both:
    return Both(f"Cannot verify {what}", f"无法核实{what_zh}")


_JOB = ("the requested Job", "所请求的任务")
_EXECUTION = ("the requested execution", "所请求的执行")
_ARGUMENT_NEEDED = Both("`target` is required", "需要 `target`")


def _with_chinese(payload: dict[str, Any]) -> dict[str, Any]:
    """``error_zh`` beside the ``error`` of an answer: the commands that ask look for words of the English one."""
    zh = chinese_of(payload.get("error") or "")
    return {**payload, "error_zh": zh} if zh and not payload.get("error_zh") else payload


def _refused(error: str, status_code: int) -> JSONResponse:
    return JSONResponse(_with_chinese({"error": error}), status_code=status_code)


def _compact_workdir(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = raw.strip()
    home = os.path.expanduser("~")
    if home and (text == home or text.startswith(home + os.sep)):
        return "~" + text[len(home):]
    return text


def _session_meta(db: Any, session_id: str) -> dict[str, Any] | None:
    """Read lightweight session metadata without cold-opening ``nodes.jsonl``."""
    if not session_id:
        return None
    get_meta = getattr(db, "get_session_meta", None)
    if callable(get_meta):
        try:
            return get_meta(session_id)
        except Exception:  # noqa: BLE001
            _log.debug("get_session_meta failed for %s", session_id, exc_info=True)
    get_sess = getattr(db, "get_session", None)
    if callable(get_sess):
        return get_sess(session_id)
    return None


def _fast_session_meta(db: Any, session_id: str, row: dict[str, Any]) -> dict[str, Any]:
    """Read lightweight session metadata without cold-opening ``nodes.jsonl``, falling back to ``row``."""
    if row.get("old_form"):
        return row      # it is not converted yet, and a list does not make it so
    loaded = _session_meta(db, session_id)
    return loaded if isinstance(loaded, dict) else row


def _resolve_harness_and_model_fast(
    db: Any,
    row: dict[str, Any],
    meta: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve ``(harness, model)`` from index/meta without opening message logs."""
    from openprogram.runtime.harnesses import HARNESS_IDS
    from openprogram.state.store.session.branch_config import config_for_branch

    source_doc = meta if isinstance(meta, dict) else row
    refs = source_doc.get("branch_refs")
    if isinstance(refs, dict) and refs:
        try:
            cfg = config_for_branch(source_doc, source_doc.get("active_branch_id"))
        except Exception:  # noqa: BLE001
            cfg = {}
    else:
        cfg = {}
    model = str(
        cfg.get("model_override")
        or source_doc.get("model_override")
        or row.get("model_override")
        or ""
    )
    provider = str(cfg.get("provider_override") or source_doc.get("provider_override") or "")
    model_prefix_prov = model.split("/", 1)[0] if "/" in model else ""
    for candidate in (
        cfg.get("harness"),
        HARNESS_IDS.get(provider),
        source_doc.get("harness"),
        row.get("harness"),
        HARNESS_IDS.get(model_prefix_prov) if not provider else None,
    ):
        norm = normalize_harness_id(str(candidate or ""))
        if norm and norm != _OPENPROGRAM:
            return norm, model
    if provider and model and "/" not in model and not provider.endswith("-harness"):
        model = f"{provider}/{model}"
    return _OPENPROGRAM, model


def _project_path_maps() -> tuple[dict[str, str], dict[str, str], set[str]]:
    by_session: dict[str, str] = {}
    by_project: dict[str, str] = {}
    known_projects: set[str] = set()
    try:
        from openprogram.state.store.project import project_store as ps

        projects = ps.list_projects()
        owned = ps.conversations_by_project(projects)
        for proj in projects:
            proj_id = str(getattr(proj, "id", "") or "")
            if proj_id:
                known_projects.add(proj_id)
            if getattr(proj, "is_default", False) or not getattr(proj, "path", None):
                continue
            proj_path = str(proj.path)
            if proj_id:
                by_project[proj_id] = proj_path
            for sid in owned.get(proj.id, ()):
                if sid:
                    by_session.setdefault(str(sid), proj_path)
    except Exception:  # noqa: BLE001
        _log.debug("project paths lookup skipped", exc_info=True)
    return by_session, by_project, known_projects


def _project_paths_by_session() -> dict[str, str]:
    return _project_path_maps()[0]


def _nonterminal_sessions() -> set[str]:
    try:
        from openprogram.runtime.execution import default_store

        return {
            str(ex.session_id)
            for ex in default_store().list_nonterminal()
            if getattr(ex, "session_id", None)
        }
    except Exception:  # noqa: BLE001
        return set()


def list_sessions_summary(
    db: Any,
    *,
    scope: str = "active",
    harness: str | None = None,
    status: str | None = None,
    query: str | None = None,
    limit: int = 10_000,
    live_worker: bool = False,
) -> dict[str, Any]:
    """List sessions with ``harness``, ``model``, ``status``, ``queued``, and ``workdir``
    using index/meta reads only (never cold-opening ``nodes.jsonl``)."""
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.state.store.catalog.catalog import Catalog
    from openprogram.state.store.record.documents import INBOX

    kwargs: dict[str, Any] = {"limit": max(1, int(limit))}
    if scope == "archived":
        kwargs["archived"] = True
    elif scope == "all":
        kwargs["include_archived"] = True

    rows = [r for r in (db.list_sessions(**kwargs) or ()) if not r.get("agent_trial")]
    harness_filter = normalize_harness_id(harness)
    status_filter = (status or "").strip().lower()
    query_filter = (query or "").strip().casefold()

    proj_paths, proj_paths_by_id, known_projects = _project_path_maps()
    busy_exec_sessions = _nonterminal_sessions()
    is_turn_running_fn = None
    if live_worker:
        try:
            from openprogram.runtime.conversation.run_control import is_turn_running

            is_turn_running_fn = is_turn_running
        except Exception:  # noqa: BLE001
            is_turn_running_fn = None

    catalog = getattr(db, "catalog", None)
    has_catalog = isinstance(catalog, Catalog)
    older_ids: set[str] = set()
    inbox_candidates: set[str] | None = None
    if has_catalog:
        try:
            older_ids = set(catalog.older_rows())
            inbox_candidates = set(catalog.with_document(INBOX, open=True)) | older_ids
        except Exception:  # noqa: BLE001
            has_catalog = False

    out_rows: list[dict[str, Any]] = []
    for row in rows:
        sid = str(row.get("id") or "")
        if not sid:
            continue
        if has_catalog:
            needs_meta = sid in older_ids
        else:
            needs_meta = (
                bool(harness_filter or query_filter)
                or ("harness" not in row and "model_override" not in row)
                or sid not in proj_paths
            )
        meta = _fast_session_meta(db, sid, row) if needs_meta else row
        sess_harness, sess_model = _resolve_harness_and_model_fast(db, row, meta)
        if harness_filter and sess_harness != harness_filter:
            continue

        is_busy = sid in busy_exec_sessions
        if not is_busy and is_turn_running_fn is not None:
            try:
                is_busy = bool(is_turn_running_fn(sid))
            except Exception:  # noqa: BLE001
                is_busy = False
        if not is_busy and not live_worker and row.get("status") == "running":
            is_busy = True
        status_label = "busy" if is_busy else "idle"
        if status_filter in ("busy", "idle") and status_label != status_filter:
            continue

        imported = (
            meta.get("imported_from")
            if isinstance(meta.get("imported_from"), dict)
            else (row.get("imported_from") if isinstance(row.get("imported_from"), dict) else {})
        )
        bound_proj_path = proj_paths.get(sid) or ""
        proj_id = str(meta.get("project_id") or row.get("project_id") or "")
        if not bound_proj_path and proj_id:
            if proj_id in known_projects:
                bound_proj_path = proj_paths_by_id.get(proj_id, "")
            else:
                try:
                    from openprogram.state.store.project import project_store as ps

                    proj = ps.get_project(proj_id)
                    if proj is not None and not getattr(proj, "is_default", False) and proj.path:
                        bound_proj_path = str(proj.path)
                except Exception:  # noqa: BLE001
                    bound_proj_path = ""
        raw_workdir = (
            bound_proj_path
            or meta.get("work_dir")
            or row.get("work_dir")
            or (imported.get("cwd") if isinstance(imported, dict) else None)
            or meta.get("imported_cwd")
            or row.get("imported_cwd")
            or ""
        )
        workdir = _compact_workdir(raw_workdir)
        title = str(row.get("title") or meta.get("title") or "").strip()

        if query_filter:
            haystack = [
                sid.casefold(),
                title.casefold(),
                workdir.casefold(),
                str(raw_workdir).casefold(),
                sess_harness.casefold(),
                sess_model.casefold(),
            ]
            branch_names = row.get("branch_names")
            if isinstance(branch_names, list):
                for b_name in branch_names:
                    if isinstance(b_name, str) and b_name:
                        haystack.append(b_name.casefold())
            branches_meta = meta.get("branches")
            if isinstance(branches_meta, dict):
                for b_entry in branches_meta.values():
                    if isinstance(b_entry, dict) and b_entry.get("name"):
                        haystack.append(str(b_entry["name"]).casefold())
            if not any(query_filter in item for item in haystack if item):
                continue

        if inbox_candidates is not None and sid not in inbox_candidates:
            queued = 0
        else:
            try:
                queued = int(inbox.pending_count(sid))
            except Exception:  # noqa: BLE001
                queued = 0

        if sess_model and sess_model not in ("default", "auto"):
            if sess_model.startswith(f"{sess_harness}/"):
                harness_model = sess_model
            else:
                harness_model = f"{sess_harness}/{sess_model}"
        else:
            harness_model = sess_harness

        enriched = {
            **row,
            "id": sid,
            "title": title,
            "harness": sess_harness,
            "model": sess_model,
            "harness_model": harness_model,
            "status": status_label,
            "busy": is_busy,
            "queued": queued,
            "workdir": workdir,
        }
        out_rows.append(enriched)

    return {"scope": scope, "sessions": out_rows}


def resolve_session_by_id_or_title(
    db: Any,
    target: str,
    *,
    include_archived: bool = True,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve ``target`` (``SID``, ``SID:HEAD``, or exact case-insensitive title) to a session row."""
    needle = (target or "").strip()
    if not needle:
        return None, Both("Target session is required", "需要指定对话")
    sid_part = needle.partition(":")[0].strip() if ":" in needle else needle
    direct = _session_meta(db, sid_part)
    if direct is not None:
        return direct, None
    from openprogram.runtime.conversation.peer_agents.addressing import literal_target

    if literal_target(needle):
        return None, _no_session(target)
    listed = db.list_sessions(limit=10_000, include_archived=include_archived) or []
    folded = needle.casefold()
    matches = [
        r for r in listed
        if not r.get("agent_trial") and str(r.get("title") or "").strip().casefold() == folded
    ]
    if len(matches) == 1:
        sid = str(matches[0]["id"])
        return _session_meta(db, sid) or matches[0], None
    if len(matches) > 1:
        ids = ", ".join(str(m["id"]) for m in matches[:8])
        return None, Both(f"Multiple sessions match title {target!r}: {ids}; pass the exact session ID",
                          f"有多个对话的标题是 {target!r}：{ids}；请使用准确的对话 ID")
    return None, _no_session(target)


def list_branches_summary(
    db: Any,
    target: str,
    *,
    archived: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """List branches for ``target`` with ``SID:HEAD``, ``name``, ``turn_count``, ``active``, and ``preview``."""
    from openprogram.programs.tools.agents.send_message.shared import _last_text
    from openprogram.state.store.session.graph.branches import build_branches_payload

    row, err = resolve_session_by_id_or_title(db, target, include_archived=True)
    if err or row is None:
        return None, err or _no_session(target)
    sid = str(row["id"])
    active_head = str(row.get("head_id") or "")

    if archived:
        raw_branches = list(db.list_archived_branches(sid) or [])
        base_payload: dict[str, Any] = {
            "session_id": sid,
            "active": active_head or None,
            "trunk_head": active_head or None,
            "archived": True,
        }
    else:
        base_payload = dict(build_branches_payload(sid, include_graph=False) or {})
        base_payload.setdefault("session_id", sid)
        raw_branches = list(base_payload.get("branches") or [])
        try:
            from openprogram.runtime.conversation.peer_agents.addressing import agent_tips

            listed_heads = {b.get("head_msg_id") for b in raw_branches if isinstance(b, dict)}
            for label, tip in agent_tips(sid):
                if tip not in listed_heads:
                    b_meta = db.get_branch_meta(sid, tip) if callable(getattr(db, "get_branch_meta", None)) else {}
                    raw_branches.append({
                        "head_msg_id": tip,
                        "name": (b_meta or {}).get("name") or label,
                        "active": tip == active_head,
                        "sub_agent": True,
                    })
                    listed_heads.add(tip)
        except Exception:  # noqa: BLE001
            _log.debug("agent_tips lookup skipped for %s", sid, exc_info=True)

    enriched_branches: list[dict[str, Any]] = []
    for item in raw_branches:
        if not isinstance(item, dict):
            continue
        head = str(item.get("head_msg_id") or "")
        turn_count = 0
        preview = ""
        if head and callable(getattr(db, "get_branch", None)):
            try:
                chain = db.get_branch(sid, head) or []
                user_turns = sum(
                    1 for m in chain
                    if isinstance(m, dict) and m.get("role") == "user" and m.get("display") != "runtime"
                )
                turn_count = user_turns or len(chain)
            except Exception:  # noqa: BLE001
                turn_count = 0
            preview = tr(*_last_text(sid, head_id=head))
        is_active = bool(item.get("active")) if "active" in item else bool(head and head == active_head)
        enriched_branches.append({
            **item,
            "head_msg_id": head,
            "address": f"{sid}:{head}" if head else sid,
            "name": item.get("name") or None,
            "turn_count": turn_count,
            "active": is_active,
            "archived": bool(item.get("archived") or archived),
            "preview": preview,
        })

    base_payload.update(_target_fields(target, sid))
    base_payload["branches"] = enriched_branches
    return base_payload, None


def build_branch_config_patch(
    current_cfg: dict[str, Any],
    *,
    harness: str | None = None,
    model: str | None = None,
    agent_id: str | None = None,
    permission_mode: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    """Build a ``branch_config`` patch cleanly without ``BranchConfigConflict``."""
    from openprogram.runtime.harnesses import provider_of
    from openprogram.runtime.permissions.modes import VALID_PERMISSION

    patch: dict[str, Any] = {}
    if agent_id is not None and agent_id.strip():
        patch["agent_id"] = agent_id.strip()

    if permission_mode is not None and permission_mode.strip():
        perm = permission_mode.strip()
        if perm not in VALID_PERMISSION:
            modes = ", ".join(sorted(VALID_PERMISSION))
            return {}, Both(f"Unknown permission_mode {perm!r}; choose from: {modes}", f"没有权限模式 {perm!r}，可用：{modes}")
        patch["permission_mode"] = perm

    prov_part: str | None = None
    mod_part: str | None = None
    if model is not None and model.strip():
        raw_m = model.strip()
        if "/" in raw_m:
            p, _, m = raw_m.partition("/")
            prov_part = p.strip() or None
            mod_part = m.strip() or None
        else:
            mod_part = raw_m

    if harness is not None and harness.strip():
        norm_h = normalize_harness_id(harness)
        err = validate_known_harness(norm_h)
        if err:
            return {}, err
        was = current_cfg.get("harness") or _OPENPROGRAM
        kept = (
            current_cfg.get("harness_return")
            if was != _OPENPROGRAM
            else {key: current_cfg.get(key) for key in _RETURN_FIELDS}
        )
        kept = kept if isinstance(kept, dict) else {}
        if norm_h == _OPENPROGRAM:
            patch.update({
                "harness": None,
                "harness_agent": None,
                "harness_return": None,
                **{key: kept.get(key) for key in _RETURN_FIELDS},
            })
            if prov_part is not None:
                patch["provider_override"] = prov_part
            if mod_part is not None:
                patch["model_override"] = mod_part
        else:
            harness_prov = provider_of(norm_h)
            chosen_model = mod_part
            if not chosen_model:
                try:
                    from openprogram.runtime.harnesses.models import cached_harness

                    models = (cached_harness(harness_prov) or {}).get("models") or []
                    first = next((m for m in models if m.get("default")), models[0] if models else None)
                    chosen_model = str((first or {}).get("id") or "default")
                except Exception:  # noqa: BLE001
                    chosen_model = "default"
            chosen_provider = (
                prov_part
                if (prov_part and prov_part != harness_prov)
                else harness_prov
            )
            patch.update({
                "harness": norm_h,
                "harness_agent": None,
                "harness_return": kept,
                "provider_override": chosen_provider,
                "model_override": chosen_model,
                "thinking_effort": None,
            })
    elif prov_part is not None or mod_part is not None:
        if prov_part is not None:
            patch["provider_override"] = prov_part
        if mod_part is not None:
            patch["model_override"] = mod_part

    return patch, None


def _agent_settings_changed(session_id: str) -> None:
    try:
        from openprogram.runtime import interface_link

        interface_link.broadcast({"type": "agent_settings_changed", "data": {"session_id": session_id}})
    except Exception:  # noqa: BLE001
        _log.debug("interface_link broadcast skipped for %s", session_id, exc_info=True)


def create_configured_session(
    db: Any,
    *,
    title: str = "",
    agent: str = "main",
    project_id: str | None = None,
    cwd: str | None = None,
    harness: str | None = None,
    model: str | None = None,
    permission_mode: str | None = None,
    source: str = "cli",
    live_worker: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Create a session and configure ``branch_config`` without ``BranchConfigConflict``."""
    from openprogram.state.store.project import project_store as ps
    from openprogram.state.store.session.branch_config import config_for_branch

    branch_patch, patch_err = build_branch_config_patch(
        {},
        harness=harness,
        model=model,
        permission_mode=permission_mode,
    )
    if patch_err:
        return None, patch_err

    from openprogram.runtime.agent_registry import delegation
    from openprogram.runtime.agent_registry.builtin_agents import BUILTIN_IDS

    chosen_agent = (agent or "main").strip() or "main"
    if found := delegation.find(chosen_agent):
        chosen_agent = found.id
    elif chosen_agent != "main" and chosen_agent not in BUILTIN_IDS:
        names = ", ".join(spec.name or spec.id for spec in delegation.delegatable())
        return None, Both(f"No Agent {chosen_agent!r}; there are: {names or 'none'}", f"没有 Agent {chosen_agent!r}，可用：{names or '无'}")

    resolved_project_id = project_id
    resolved_project_path: str | None = None
    if resolved_project_id:
        proj = ps.get_project(resolved_project_id)
        if proj is None:
            return None, Both(f"Project {resolved_project_id!r} not found", f"没有项目 {resolved_project_id!r}")
        if getattr(proj, "path", None) and not getattr(proj, "is_default", False):
            resolved_project_path = str(proj.path)
    elif cwd:
        expanded = Path(cwd).expanduser()
        if not expanded.is_dir():
            return None, _no_directory(cwd)
        resolved_cwd = str(expanded.resolve())
        proj = ps.resolve_project(resolved_cwd)
        resolved_project_id = proj.id
        resolved_project_path = proj.path or resolved_cwd

    sid = f"local_{uuid.uuid4().hex[:10]}"
    extra: dict[str, Any] = {}
    if resolved_project_id:
        extra["project_id"] = resolved_project_id
    if resolved_project_path:
        extra["project_path"] = resolved_project_path
        extra["work_dir"] = resolved_project_path

    db.create_session(sid, chosen_agent, title=title or "", source=source, **extra)
    if branch_patch:
        row_doc = _session_meta(db, sid) or {}
        current = config_for_branch(row_doc, row_doc.get("active_branch_id"))
        recomputed, _ = build_branch_config_patch(
            current,
            harness=harness,
            model=model,
            permission_mode=permission_mode,
        )
        db.update_branch_config(sid, row_doc.get("active_branch_id"), recomputed)

    created = _session_meta(db, sid) or {"id": sid, "agent_id": chosen_agent, "title": title}
    if resolved_project_path:
        _schedule_session_code_index_warmup(resolved_project_path)
    if live_worker and branch_patch:
        _agent_settings_changed(sid)
    return created, None


def update_configured_session(
    db: Any,
    *,
    target: str,
    title: str | None = None,
    cwd: str | None = None,
    harness: str | None = None,
    model: str | None = None,
    agent_id: str | None = None,
    permission_mode: str | None = None,
    archived: bool | None = None,
    live_worker: bool = False,
) -> tuple[dict[str, Any] | None, str | None, int]:
    """Update session metadata, project/workdir binding, branch config, and archive state."""
    from openprogram.state.store.project import project_store as ps
    from openprogram.state.store.project.relocate_node import record_move
    from openprogram.state.store.session.branch_config import config_for_branch

    row, err = resolve_session_by_id_or_title(db, target, include_archived=True)
    if err or row is None:
        return None, err or _no_session(target), 404
    sid = str(row["id"])

    if title is not None and not title.strip():
        return None, Both("Title cannot be empty", "标题不能为空"), 400

    resolved_cwd: str | None = None
    if cwd is not None and cwd.strip():
        expanded = Path(cwd.strip()).expanduser()
        if not expanded.is_dir():
            return None, _no_directory(cwd), 400
        resolved_cwd = str(expanded.resolve())
        if live_worker:
            from openprogram.runtime.conversation.run_control import is_turn_running

            if is_turn_running(sid):
                return None, Both(f"Session {sid!r} has an active run; stop it before changing --cwd",
                                  f"对话 {sid!r} 正在运行；请先停止，再更改 --cwd"), 409

    current_cfg = config_for_branch(row, row.get("active_branch_id"))
    branch_patch, patch_err = build_branch_config_patch(
        current_cfg,
        harness=harness,
        model=model,
        agent_id=agent_id,
        permission_mode=permission_mode,
    )
    if patch_err:
        return None, patch_err, 400

    changes: list[str] = []
    settings_changed = False

    if title is not None:
        clean_title = title.strip()
        db.update_session(sid, title=clean_title, _user_titled=True)
        try:
            from openprogram.runtime.harnesses.archive_sync import schedule_sync
            schedule_sync(sid, title=clean_title)
        except Exception:  # noqa: BLE001
            _log.debug("title sync skipped for %s", sid, exc_info=True)
        changes.append("title")

    if resolved_cwd is not None:
        old_proj = ps.project_for_session(sid)
        target_proj = ps.resolve_project(resolved_cwd)
        moved_info = db.move_session(sid, target_proj.id)
        if moved_info.get("moved"):
            record_move(
                db,
                sid,
                old_project_id=old_proj.id if old_proj is not None else "",
                new_project_id=target_proj.id,
                old_name=old_proj.name if old_proj is not None else "",
                new_name=target_proj.name,
            )
        db.update_session(
            sid,
            work_dir=resolved_cwd,
            project_path=target_proj.path or resolved_cwd,
        )
        _schedule_session_code_index_warmup(target_proj.path or resolved_cwd)
        changes.append("cwd")
        settings_changed = True

    if agent_id is not None and agent_id.strip():
        db.update_session(sid, agent_id=agent_id.strip())
        changes.append("agent_id")
        settings_changed = True

    if branch_patch:
        db.update_branch_config(sid, row.get("active_branch_id"), branch_patch)
        for key in ("harness", "model_override", "provider_override", "permission_mode"):
            if key in branch_patch and key not in changes:
                changes.append(key)
        settings_changed = True
        if live_worker:
            try:
                from openprogram.interfaces.server import server as _s

                with _s._sessions_lock:
                    conv = _s._sessions.get(sid)
                if isinstance(conv, dict):
                    if "provider_override" in branch_patch:
                        conv["provider_override"] = branch_patch["provider_override"]
                    if "model_override" in branch_patch:
                        conv["model_override"] = branch_patch["model_override"]
            except Exception:  # noqa: BLE001
                _log.debug("live session cache update skipped for %s", sid, exc_info=True)

    if archived is not None:
        was_archived = bool(row.get("archived"))
        db.set_archived(sid, bool(archived))
        if bool(archived) != was_archived:
            try:
                from openprogram.runtime.conversation.always_on.runtime import archive_changed
                from openprogram.runtime.harnesses.archive_sync import schedule_sync

                archive_changed(sid, bool(archived))
                schedule_sync(sid, bool(archived))
            except Exception:  # noqa: BLE001
                _log.debug("archive hooks skipped for %s", sid, exc_info=True)
        changes.append("archived")

    updated = _session_meta(db, sid) or row
    if live_worker and settings_changed:
        _agent_settings_changed(sid)
    return {**_target_fields(target, sid), "changes": changes, "session": updated}, None, 200


def resolve_cross_target(
    db: Any,
    to: str,
    caller_sid: str = "",
    *,
    allow_archived: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """Resolve ``to`` (``SID``, ``SID:HEAD``, session title, branch name, or saved Agent)
    into ``(session_id, head_id, error)``."""
    from openprogram.runtime.conversation.peer_agents.addressing import (
        AddressRefused,
        _parse_to,
        addressable_conversation,
        literal_target,
        resolve_conversation,
        resolve_existing_target,
    )

    clean = (to or "").strip()
    if not clean:
        return None, None, Both("Target address is required", "需要目标地址")
    kind, _, _ = _parse_to(clean)
    if kind == "spawn_syntax":
        return None, None, Both(f"Invalid target {to!r}; use `sessions new` to create a session",
                                f"目标 {to!r} 无效；请用 `sessions new` 新建对话")

    literal = literal_target(clean)
    if literal == "execution" or (literal == "session" and _session_meta(db, clean.partition(":")[0]) is None):
        return None, None, _not_found(clean)
    status, payload = resolve_existing_target(clean, caller_sid, allow_archived=allow_archived)
    if status == "ok":
        run_sid, branch_tip = payload  # type: ignore[misc]
        return str(run_sid), str(branch_tip or ""), None

    if ":" in clean and _session_meta(db, clean.partition(":")[0]) is not None:
        # An explicit session:head never falls through to a title, Agent or the main head.
        return None, None, str(payload)

    if ":" not in clean:
        direct = _session_meta(db, clean)
        if direct is not None:
            if direct.get("archived") and not allow_archived:
                return None, None, Both(f"Session {clean!r} is archived; unarchive it first",
                                        f"对话 {clean!r} 已归档，请先取消归档")
            if not allow_archived and not addressable_conversation(direct):
                return None, None, Both(f"Session {clean!r} cannot accept messages", f"对话 {clean!r} 不能接收消息")
            head = str(direct.get("head_id") or "")
            if not head:
                return str(direct["id"]), "", None
            st2, pl2 = resolve_existing_target(
                f"{direct['id']}:{head}", caller_sid, allow_archived=allow_archived
            )
            if st2 == "ok":
                r_sid, r_tip = pl2  # type: ignore[misc]
                return str(r_sid), str(r_tip or ""), None
            return None, None, str(pl2)

    try:
        target = resolve_conversation(caller_sid, clean)
    except AddressRefused as exc:
        if allow_archived:
            row, r_err = resolve_session_by_id_or_title(db, clean, include_archived=True)
            if row is not None and r_err is None:
                return str(row["id"]), str(row.get("head_id") or ""), None
        return None, None, Both.of(exc)
    except Exception:  # noqa: BLE001
        row, r_err = resolve_session_by_id_or_title(db, clean, include_archived=allow_archived)
        if row is not None and r_err is None:
            return str(row["id"]), str(row.get("head_id") or ""), None
        return None, None, str(payload)

    target_sid = str(target["id"])
    head = str(target.get("head_id") or (_session_meta(db, target_sid) or {}).get("head_id") or "")
    if not head:
        return target_sid, "", None
    st3, pl3 = resolve_existing_target(
        f"{target_sid}:{head}", caller_sid, allow_archived=allow_archived
    )
    if st3 == "ok":
        r_sid, r_tip = pl3  # type: ignore[misc]
        return str(r_sid), str(r_tip or ""), None
    return None, None, str(pl3)


def _target_fields(target: str, sid: str, key: str = "session_id") -> dict[str, str]:
    """Echo a resolved name so a client can distinguish it from a different literal ID."""
    return {key: sid, **({"resolved_alias": target} if target.partition(":")[0] != sid else {})}


def _same_job(job, job_id: str, session_id: str | None = None) -> bool:
    return bool(job and job.id == job_id and job.parent_session_id
                and (session_id is None or job.parent_session_id == session_id))


def _same_execution(record, execution_id: str, session_id: str | None = None) -> bool:
    return bool(record and record.execution_id == execution_id and record.session_id
                and (session_id is None or record.session_id == session_id))


def _execution_reply(db, store, execution) -> tuple[str, str] | None:
    """Only the assistant message reserved by this admission can answer it."""
    from openprogram.state.messages.reply_text import reply_text

    source = store.get_execution_input(execution.execution_id)
    if not _same_execution(source, execution.execution_id, execution.session_id) or not source.assistant_message_id:
        return None
    mid = source.assistant_message_id
    for row in db.get_messages_by_id(execution.session_id, [mid]):
        if (row.get("id") == mid and row.get("role") == "assistant"
                and row.get("execution_id") in (None, execution.execution_id)
                and isinstance(row.get("content"), (str, list))):
            return reply_text(row["content"]), mid
    return None


_ACTIONS_ZH = {"Delivery": "发送", "Steering": "引导", "Stop": "停止", "Archive": "归档"}


def _unconfirmed(action: str) -> tuple[dict[str, Any], int]:
    return {"ok": False, "error": Both(f"{action} outcome unconfirmed. Check the session before retrying.",
                                       f"无法确认{_ACTIONS_ZH[action]}的结果。重试之前请先检查对话。")}, 503


def read_target_summary(
    db: Any,
    target: str,
    *,
    head_id: str | None = None,
    start_turn: int = 0,
    end_turn: int = 0,
    last: int | None = None,
    no_tools: bool = False,
    max_chars: int = 60_000,
) -> tuple[dict[str, Any] | None, str | None, int]:
    """Read a session transcript (``SID``, ``SID:HEAD``, title, branch name) or ``execution_id``."""
    ident = (target or "").strip()
    if not ident:
        return None, Both("Target session or execution_id is required", "需要指定对话或 execution_id"), 400

    eff_head = (head_id or "").strip()
    if not eff_head and ":" not in ident and _session_meta(db, ident) is None:
        # Check whether ident is a Job or Execution ID.
        try:
            from openprogram.runtime.jobs import agent_result, get_runner
            from openprogram.runtime.jobs.types import JobStatus, is_terminal

            job = get_runner().get_job(ident)
            if job is not None:
                if not _same_job(job, ident):
                    return None, _unverified(*_JOB), 503
                done = is_terminal(job.status)
                rendered = agent_result.render(job) if done else (job.result_text or "")
                _, stop_reason = agent_result.status_of(job)
                failed = done and job.status != JobStatus.COMPLETED
                return {
                    "ok": True,
                    "kind": "execution",
                    "execution_id": job.id,
                    "session_id": job.parent_session_id,
                    "head_id": job.head_id or None,
                    "status": getattr(job.status, "value", str(job.status)),
                    "reason": stop_reason or None,
                    "terminal": done,
                    "failed": failed,
                    "error": job.error,
                    "output": rendered,
                }, None, 200
        except Exception:  # noqa: BLE001
            _log.debug("job lookup skipped for %s", ident, exc_info=True)
        try:
            from openprogram.runtime.execution import default_store
            from openprogram.runtime.execution.model import TERMINAL_EXECUTION_STATUSES

            execution = default_store().get_execution(ident)
            if execution is not None:
                if not _same_execution(execution, ident):
                    return None, _unverified(*_EXECUTION), 503
                return {
                    "ok": True,
                    "kind": "execution",
                    "execution_id": execution.execution_id,
                    "session_id": execution.session_id,
                    "head_id": None,
                    "status": execution.status.value,
                    "terminal": execution.status in TERMINAL_EXECUTION_STATUSES,
                    "failed": execution.status.value in ("failed", "interrupted", "cancelled", "reconciliation_required"),
                    "error": execution.reason_code,
                    "output": f"[{execution.status.value}] execution_id={execution.execution_id} session={execution.session_id}",
                }, None, 200
        except Exception:  # noqa: BLE001
            _log.debug("execution lookup skipped for %s", ident, exc_info=True)

    run_sid, resolved_tip, err = resolve_cross_target(db, ident, "", allow_archived=True)
    if err or not run_sid:
        return None, err or _not_found(ident), 404
    chosen_head = eff_head or resolved_tip or None

    eff_start = int(start_turn or 0)
    if last is not None and int(last) > 0 and eff_start == 0:
        eff_start = -int(last)

    from openprogram.state.store.session.reading.transcript import (
        render_session_transcript,
        session_read_violation,
    )

    violation = session_read_violation(db, run_sid)
    if violation:
        return None, violation, 403

    if eff_head and not any(row.get("id") == eff_head for row in db.get_messages_by_id(run_sid, [eff_head])):
        return None, Both("Requested head not found in this session", "这个对话中没有所请求的分支末端"), 404
    transcript = render_session_transcript(
        run_sid,
        head_id=chosen_head,
        start_turn=eff_start,
        end_turn=int(end_turn or 0),
        include_function_calls=not bool(no_tools),
        max_chars=max(1_000, int(max_chars or 60_000)),
        store=db,
    )
    is_busy = run_sid in _nonterminal_sessions()
    return {
        "ok": True,
        "kind": "transcript",
        **_target_fields(ident, run_sid),
        "head_id": chosen_head or (_session_meta(db, run_sid) or {}).get("head_id"),
        "status": "busy" if is_busy else "idle",
        "transcript": transcript,
    }, None, 200


def latest_reply_for_session(db: Any, session_id: str, head_id: str | None = None) -> tuple[str, str | None]:
    """Return ``(reply_text, resolved_head_id)`` for ``session_id`` / ``head_id``."""
    eff_head = head_id
    if eff_head:
        try:
            from openprogram.runtime.conversation.peer_agents.addressing import _normalize_existing_target

            st, tip = _normalize_existing_target(session_id, eff_head)
            if st == "ok" and isinstance(tip, str) and tip:
                eff_head = tip
        except Exception:  # noqa: BLE001
            _log.debug("failed to normalize head %s for %s", eff_head, session_id, exc_info=True)
    else:
        eff_head = (_session_meta(db, session_id) or {}).get("head_id")

    try:
        from openprogram.runtime.jobs import notices

        tip_text = notices.tip_reply(session_id, eff_head or "")
        if tip_text:
            return tip_text, eff_head
    except Exception:  # noqa: BLE001
        _log.debug("failed reading tip_reply for %s", session_id, exc_info=True)

    try:
        chain = db.get_branch(session_id, eff_head) if eff_head else db.get_branch(session_id)
        for msg in reversed(chain or ()):
            if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("content"):
                from openprogram.state.messages.reply_text import reply_text

                return reply_text(msg["content"]), eff_head or msg.get("id")
    except Exception:  # noqa: BLE001
        _log.debug("failed reading branch reply for %s", session_id, exc_info=True)
    return "", eff_head


def _is_target_busy(session_id: str, head_id: str | None, *, whole_session: bool) -> bool:
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.runtime.conversation.run_control import is_turn_running

    if whole_session:
        if is_turn_running(session_id):
            return True
        if session_id in _nonterminal_sessions():
            return True
        return inbox.pending_count(session_id) > 0
    if head_id and inbox.branch_busy(session_id, head_id):
        return True
    return is_turn_running(session_id) and (
        not head_id or (
            # Active foreground turn on main head
            head_id == ((_safe_session(session_id) or {}).get("head_id") or "")
        )
    )


def _safe_session(session_id: str) -> dict[str, Any] | None:
    try:
        from openprogram.runtime.context.session_database import default_db

        return _session_meta(default_db(), session_id)
    except Exception:  # noqa: BLE001
        return None


def _authorize_owner(request: Request, permission: str) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    from openprogram.interfaces.server.rbac import authorize_route_actor
    from openprogram.state.authority import is_scoped_principal

    actor, bound_session, err_code = authorize_route_actor(request, permission)
    if err_code:
        return None, JSONResponse(
            content={"error": "unauthorized" if err_code == 401 else "forbidden"},
            status_code=err_code,
        )
    if bound_session is not None or (
        is_scoped_principal(actor) and "*" not in ((actor or {}).get("scopes") or ())
    ):
        return None, JSONResponse(content={"error": "forbidden"}, status_code=403)
    return actor, None


def _wait_for_ending(store, execution_id: str, deadline: float) -> bool:
    """Reading a reply requires both a terminal execution and its committed turn."""
    from openprogram.runtime.execution.event_effects import wait_until_settled

    remaining = max(0.0, deadline - time.monotonic())
    return wait_until_settled(store, execution_id, timeout=min(remaining, 5.0))


async def _watch_execution(db, target: str, timeout: float, until_asked: bool) -> JSONResponse | None:
    """Keep one owner and one execution across every poll, including its durable waits."""
    from openprogram.interfaces.server.websocket_actions.session.glance import _question
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.model import TERMINAL_EXECUTION_STATUSES, ExecutionStatus
    from openprogram.runtime.jobs import agent_result, get_runner
    from openprogram.runtime.jobs.types import JobStatus, is_terminal

    runner = get_runner()
    job = await asyncio.to_thread(runner.get_job, target)
    store = default_store()
    execution = None if job else await asyncio.to_thread(store.get_execution, target)
    if job is None and execution is None:
        return None
    is_job = job is not None
    sid = job.parent_session_id if is_job else execution.session_id
    deadline = time.monotonic() + timeout
    question = ""
    while True:
        if is_job:
            if not _same_job(job, target, sid):
                return _refused(_unverified(*_JOB), 503)
            done = is_terminal(job.status)
        else:
            if (not _same_execution(execution, target, sid)
                    or execution.status == ExecutionStatus.RECONCILIATION_REQUIRED):
                return _refused(_unverified(*_EXECUTION), 503)
            done = execution.status in TERMINAL_EXECUTION_STATUSES
        if done or time.monotonic() >= deadline:
            break
        if until_asked:
            question = await asyncio.to_thread(_question, sid, execution_id=target)
            if question:
                break
        left = max(0.01, deadline - time.monotonic())
        if is_job:
            job = await asyncio.to_thread(runner.await_job, target, min(0.5, left) if until_asked else left)
        else:
            await asyncio.sleep(min(0.2, left))
            execution = await asyncio.to_thread(store.get_execution, target)

    if done and not is_job:
        done = await asyncio.to_thread(_wait_for_ending, store, target, deadline)
    payload = {
        "ok": True,
        "kind": "execution",
        "execution_id": target,
        "session_id": sid,
        "head_id": None,
        "status": "idle" if done else "needs_input" if question else "timeout",
        "timed_out": not done and not question,
        "reply": None,
        **({"question": question} if question else {}),
    }
    if is_job:
        failed = done and job.status != JobStatus.COMPLETED
        payload.update(job_status=job.status.value, head_id=job.head_id, failed=failed,
                       reason=agent_result.status_of(job)[1] or None, **({"error": job.error} if failed and job.error else {}))
        if done and not failed:
            payload["reply"] = job.result_text or await asyncio.to_thread(agent_result.render, job)
    else:
        failed = done and execution.status != ExecutionStatus.COMPLETED
        payload.update(execution_status=execution.status.value, failed=failed)
        if done and not failed:
            result = await asyncio.to_thread(_execution_reply, db, store, execution)
            if result is None:
                return _refused(_unverified("the reply to this execution", "这次执行的回复"), 503)
            payload["reply"], payload["head_id"] = result
    return JSONResponse(payload)


def _cross_send_sync(body: dict[str, Any], caller: dict[str, Any]) -> tuple[dict[str, Any], int]:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents.dispatch import DeliveryAdmission, deliver
    from openprogram.runtime.jobs import agent_result, get_runner, notices
    from openprogram.runtime.jobs.types import JobStatus, is_terminal
    from openprogram.state.authority import runtime_authority

    db = default_db()
    if (not isinstance(body.get("to"), str) or not isinstance(body.get("message"), str)
            or (body.get("from_session") is not None and not isinstance(body.get("from_session"), str))
            or not isinstance(body.get("wait", True), bool) or not isinstance(body.get("steer", False), bool)
            or ("timeout" in body and type(body["timeout"]) is not int)
            # How many agents above this message made one another, on a paired computer: the limit holds across both.
            or type(body.get("generations", 0)) is not int or body.get("generations", 0) < 0):
        return {"ok": False, "error": Both("Invalid session delivery arguments", "发送的参数无效")}, 400
    to = str(body.get("to") or "").strip()
    message = str(body.get("message") or "")
    from_raw = str(body.get("from_session") or "").strip()
    steer = bool(body.get("steer", False))
    wait = bool(body.get("wait", True))
    timeout = max(1, min(int(body.get("timeout") or 300), 3600))

    if not to:
        return {"ok": False, "error": Both("`to` target is required", "需要目标 `to`")}, 400
    if not message.strip():
        return {"ok": False, "error": Both("`message` cannot be empty", "`message` 不能为空")}, 400

    caller_sid, caller_aid = notices.OUTSIDE_SENDER
    parent_agent: str | None = None
    if from_raw:
        if ":" in from_raw and _session_meta(db, from_raw.partition(":")[0]) is not None:
            return {"ok": False, "error": Both("The sender must be a session ID or title", "发送方必须是对话的 ID 或标题")}, 400
        caller_row, c_err = resolve_session_by_id_or_title(db, from_raw, include_archived=True)
        if c_err or caller_row is None:
            return {"ok": False, "error": c_err or Both(f"Caller session {from_raw!r} not found", f"没有发送方对话 {from_raw!r}")}, 404
        caller_sid = str(caller_row["id"])
        caller_aid = str(caller_row.get("head_id") or "ROOT")
        parent_agent = str(caller_row.get("agent_id") or "main")

    run_session, target_tip, t_err = resolve_cross_target(
        db, to, caller_sid if from_raw else "", allow_archived=False
    )
    if t_err or not run_session:
        return {"ok": False, "error": t_err or _not_found(to)}, 404

    if from_raw and run_session == caller_sid and (not target_tip or target_tip == caller_aid):
        return {
            "ok": False,
            "error": Both("Target resolves to the caller session's own active head; choose another session or branch",
                          "目标就是发送方对话当前的分支；请选择其他对话或分支"),
        }, 400

    target_row = _session_meta(db, run_session) or {}
    chosen_agent = str(target_row.get("agent_id") or parent_agent or "main")
    authority = runtime_authority(caller, "cli")
    ancestors = [caller_sid] if from_raw and caller_sid != run_session else None

    admissions: list[DeliveryAdmission] = []
    out = deliver(
        on_admitted=admissions.append,
        message=message,
        sid=caller_sid,
        aid=caller_aid,
        parent_agent=parent_agent,
        chosen_agent=chosen_agent,
        run_session=run_session,
        target_tip=target_tip or "",
        caller_authority=authority,
        messages=0,
        generations=body.get("generations", 0),
        ancestors=ancestors,
        steer=steer,
    )
    if not admissions and isinstance(out, str) and out.startswith("[send_message error]"):
        return {"ok": False, "error": out}, 400
    if not admissions and isinstance(out, str) and out.startswith("[send_message] duplicate"):
        return {"ok": False, "status": "duplicate", "error": out}, 409
    if len(admissions) != 1 or not isinstance(admissions[0], DeliveryAdmission):
        return _unconfirmed("Delivery")
    admission = admissions[0]
    exec_id = admission.execution_id
    if (admission.session_id != run_session or admission.target_tip != (target_tip or "")
            or not isinstance(exec_id, str) or not exec_id.strip()
            or admission.kind not in ("steering", "delivered", "queued")):
        return _unconfirmed("Delivery")
    receipt = {
        "ok": True,
        "status": admission.kind,
        "execution_id": exec_id,
        **_target_fields(to, run_session, "target_session_id"),
        "head_id": target_tip or None,
        "output": out,
        "reply": None,
    }
    if admission.kind == "steering":
        return _steered_reply(db, receipt, admission.command_id, wait, timeout)

    runner = get_runner()
    job = runner.get_job(exec_id)
    if (not _same_job(job, exec_id, run_session)
            or job.caller_session_id and job.caller_session_id != caller_sid):
        return _unconfirmed("Delivery")
    if not wait:
        return receipt, 200
    job = runner.await_job(exec_id, timeout=float(timeout))
    if (not _same_job(job, exec_id, run_session)
            or job.caller_session_id and job.caller_session_id != caller_sid):
        return _unconfirmed("Delivery")
    if not is_terminal(job.status):
        return {**receipt, "status": "timeout", "timed_out": True}, 200

    try:
        notices.consume(job)
    except Exception:  # noqa: BLE001
        _log.debug("notice consume skipped for %s", job.id, exc_info=True)
    status_label, stop_reason = agent_result.status_of(job)
    failed = job.status != JobStatus.COMPLETED
    rendered = agent_result.render(job)
    return {
        **receipt,
        "ok": status_label != "failed",
        "status": status_label if failed else "replied",
        "reason": stop_reason or None,
        "failed": failed,
        "error": job.error if failed else None,
        **({"error_zh": agent_result.not_delivered(agent_result.agent_name(job), job.reason_code)[1]}
           if job.reason_code in agent_result.NOT_DELIVERED else {}),
        "head_id": job.head_id or target_tip or None,
        "output": rendered,
        "reply": None if failed else (job.result_text or rendered),
    }, 200


def _steered_reply(db, receipt: dict, command_id: str | None, wait: bool, timeout: int) -> tuple[dict, int]:
    """A completed execution can answer a steer only after consuming this command."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.model import (
        TERMINAL_EXECUTION_STATUSES,
        CommandKind,
        CommandStatus,
        ExecutionStatus,
    )

    if not command_id:
        return _unconfirmed("Steering")
    store = default_store()
    exec_id, sid = receipt["execution_id"], receipt["target_session_id"]
    deadline = time.monotonic() + timeout
    receipt = {**receipt, "command_id": command_id}
    while True:
        record = store.get_execution(exec_id)
        if not _same_execution(record, exec_id, sid) or record.status == ExecutionStatus.RECONCILIATION_REQUIRED:
            return _unconfirmed("Steering")
        if not wait or record.status in TERMINAL_EXECUTION_STATUSES:
            break
        if time.monotonic() >= deadline:
            return {**receipt, "status": "timeout", "timed_out": True}, 200
        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))

    if wait and not _wait_for_ending(store, exec_id, deadline):
        return {**receipt, "status": "timeout", "timed_out": True}, 200
    command = store.get_command(command_id)
    if (command is None or command.command_id != command_id or command.execution_id != exec_id
            or command.kind != CommandKind.STEER
            or command.status not in (CommandStatus.ACCEPTED, CommandStatus.APPLYING, CommandStatus.APPLIED)):
        return _unconfirmed("Steering")
    if not wait:
        return receipt, 200
    if record.status != ExecutionStatus.COMPLETED:
        return {**receipt, "status": record.status.value, "failed": True, "error": record.reason_code}, 200
    if command.status != CommandStatus.APPLIED:
        return _unconfirmed("Steering")
    result = _execution_reply(db, store, record)
    if result is None:
        return _unconfirmed("Steering")
    text, head = result
    return {**receipt, "status": "replied", "steered": True, "head_id": head, "reply": text}, 200


def _checked_cancellation(result: dict, sid: str, execution_id: str | None = None) -> bool:
    if (not isinstance(result, dict) or result.get("session_id") != sid or not result.get("execution_id")
            or (execution_id and result["execution_id"] != execution_id) or result.get("recovery_required")):
        raise ValueError("Unconfirmed execution cancellation")
    if result.get("issue_code") == "already_terminal":
        return False
    if result.get("issue_code") not in (None, "already_delivered") or result.get("status") not in ("cancelled", "cancelling"):
        raise ValueError("Unconfirmed execution status")
    return True


def _stop_execution(execution) -> bool:
    from openprogram.runtime.execution.model import TERMINAL_EXECUTION_STATUSES
    from openprogram.runtime.execution.run_control.cancellation import cancel_execution
    from openprogram.runtime.execution.run_control.errors import ExecutionNotCancellable

    if execution.status in TERMINAL_EXECUTION_STATUSES:
        return False
    try:
        result = cancel_execution(execution.execution_id)
    except ExecutionNotCancellable:
        return False
    return _checked_cancellation(result, execution.session_id, execution.execution_id)


def _stop_job(runner, job, reason: str) -> bool:
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.runtime.jobs import notices
    from openprogram.runtime.jobs.types import JobStatus, is_terminal

    if is_terminal(job.status):
        return False
    result = runner._cancel_cascade(  # noqa: SLF001
        job.id, reason=reason or "stopped from CLI", root_reason_code="cancel.user",
    )
    if not _same_job(result, job.id, job.parent_session_id):
        raise ValueError("Unconfirmed Job cancellation")
    if result.status != JobStatus.CANCELLED:
        if is_terminal(result.status):
            return False
        if not result.cancel_requested_at:
            raise ValueError("Unconfirmed Job cancellation intent")
    inbox.discard_job(job.parent_session_id, job.id)
    if is_terminal(result.status):
        try:
            notices.consume(result)
        except Exception:  # noqa: BLE001
            _log.debug("notices.consume failed while stopping job %s", job.id, exc_info=True)
    return True


def _cross_stop_sync(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """A failed exact stop must never widen to a whole session, or archive it."""
    try:
        return _stop_target(body)
    except Exception:  # noqa: BLE001 - a stop can have committed before the transport or projection failed
        _log.warning("Session stop could not be confirmed", exc_info=True)
        return _unconfirmed("Stop")


def _stop_target(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    from openprogram.programs.tools.agents.send_message.archive_agent.archive_agent import (
        _archive_agent_impl,
    )
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.control.submission import hold_waiting
    from openprogram.runtime.execution.run_control.cancellation import (
        cancel_session_executions,
    )
    from openprogram.runtime.jobs import get_runner
    from openprogram.runtime.jobs.runner.shared import _turn_head_id
    from openprogram.runtime.jobs.types import is_terminal

    db = default_db()
    if not isinstance(body.get("target"), str) or not isinstance(body.get("archive", False), bool):
        return {"ok": False, "error": Both("Invalid stop target or archive flag", "停止的目标或归档标志无效")}, 400
    target = body["target"].strip()
    archive = body.get("archive", False)
    reason = str(body.get("reason") or "").strip()
    if not target:
        return {"ok": False, "error": _ARGUMENT_NEEDED}, 400

    runner = get_runner()
    exec_store = default_store()

    # 1. Target is a Job ID or Execution ID (when no ':' and not a session ID).
    if ":" not in target and _session_meta(db, target) is None:
        job = runner.get_job(target)
        if job is not None:
            if not _same_job(job, target):
                return _unconfirmed("Stop")
            stopped = _stop_job(runner, job, reason)
            archived_branch = False
            tip = job.head_id or _turn_head_id(getattr(runner, "_execution_store", None), job.id, None)
            if archive and tip:
                out = _archive_agent_impl(f"{job.parent_session_id}:{tip}", reason)
                archived_branch = out.startswith("[archive_agent]")
            return {
                "ok": True,
                "kind": "execution",
                "execution_id": job.id,
                "session_id": job.parent_session_id,
                "head_id": tip,
                "stopped": stopped,
                "archived": archived_branch,
            }, 200

        execution = exec_store.get_execution(target)
        if execution is not None:
            if not _same_execution(execution, target):
                return _unconfirmed("Stop")
            stopped = _stop_execution(execution)
            if archive:
                if not db.set_archived(execution.session_id, True):
                    return _unconfirmed("Archive")
            return {
                "ok": True,
                "kind": "execution",
                "execution_id": execution.execution_id,
                "session_id": execution.session_id,
                "stopped": stopped,
                "archived": bool(archive),
            }, 200

    # 2. Target is a whole session (SID or exact session title, including colon-bearing titles).
    is_sid_head = ":" in target and _session_meta(db, target.partition(":")[0].strip()) is not None
    if not is_sid_head:
        sess_row, _ = resolve_session_by_id_or_title(db, target, include_archived=True)
        if sess_row is not None:
            sid = str(sess_row["id"])
            discarded = inbox.clear(sid, detail=reason)
            hold_waiting(sid)
            cancelled = cancel_session_executions(sid)
            stopped_count = sum(_checked_cancellation(item, sid) for item in cancelled)
            if archive and not sess_row.get("archived"):
                if not db.set_archived(sid, True):
                    return _unconfirmed("Archive")
                try:
                    from openprogram.runtime.conversation.always_on.runtime import archive_changed
                    from openprogram.runtime.harnesses.archive_sync import schedule_sync

                    archive_changed(sid, True)
                    schedule_sync(sid, True)
                except Exception:  # noqa: BLE001
                    _log.debug("harness archive sync skipped for %s", sid, exc_info=True)
            return {
                "ok": True,
                "kind": "session",
                **_target_fields(target, sid),
                "stopped_count": stopped_count,
                "discarded_inbox": discarded,
                "archived": bool(archive or sess_row.get("archived")),
            }, 200

    # 3. Target is a branch (`SID:HEAD` or branch/helper name).
    run_sid, tip, err = resolve_cross_target(db, target, "", allow_archived=True)
    if err or not run_sid:
        return {"ok": False, "error": err or _not_found(target)}, 404

    if not tip:
        return {"ok": False, "error": Both("A branch stop requires a branch head", "停止分支需要指定分支末端")}, 400
    from openprogram.runtime.jobs.store import list_jobs
    from openprogram.runtime.jobs.types import branch_nodes

    stopped_count = 0
    known_jobs: set[str] = set()
    for job in list_jobs(run_sid):
        if job.parent_session_id != run_sid:
            return _unconfirmed("Stop")
        known_jobs.add(job.id)
        if not is_terminal(job.status) and tip in branch_nodes(job):
            stopped_count += _stop_job(runner, job, reason)
    # A foreground turn can run alongside other branches of the same session.
    # Match its immutable input, never the session's current selection.
    for record in exec_store.list_nonterminal(session_id=run_sid):
        if record.execution_id in known_jobs or record.session_id != run_sid:
            continue
        source = exec_store.get_execution_input(record.execution_id)
        if _same_execution(source, record.execution_id, run_sid) and source.assistant_message_id == tip:
            stopped_count += _stop_execution(record)

    archived_flag = False
    if archive:
        out = _archive_agent_impl(f"{run_sid}:{tip}", reason)
        archived_flag = out.startswith("[archive_agent]")

    return {
        "ok": True,
        "kind": "branch",
        **_target_fields(target, run_sid),
        "head_id": tip or None,
        "stopped_count": stopped_count,
        "archived": archived_flag,
    }, 200


def register(app) -> None:
    if getattr(app.state, "_cross_session_routes_registered", False):
        return
    app.state._cross_session_routes_registered = True

    @app.get("/api/sessions/cross/list")
    async def api_cross_sessions_list(
        request: Request,
        scope: str = "active",
        harness: str | None = None,
        status: str | None = None,
        query: str | None = None,
        limit: int = 10_000,
    ):
        _, denied = _authorize_owner(request, "chat:read")
        if denied is not None:
            return denied
        if scope not in ("active", "archived", "all"):
            return _refused(Both(f"Invalid scope {scope!r}", f"范围 {scope!r} 无效"), 400)
        if status and status.strip().lower() not in ("busy", "idle"):
            return _refused(Both(f"Invalid status {status!r}; expected busy or idle",
                                 f"状态 {status!r} 无效，应为 busy 或 idle"), 400)
        def _load() -> dict[str, Any]:
            from openprogram.runtime.context.session_database import default_db

            return list_sessions_summary(
                default_db(),
                scope=scope,
                harness=harness,
                status=status,
                query=query,
                limit=limit,
                live_worker=True,
            )

        payload = await asyncio.to_thread(_load)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @app.get("/api/sessions/cross/branches")
    async def api_cross_sessions_branches(
        request: Request,
        target: str,
        archived: bool = False,
    ):
        _, denied = _authorize_owner(request, "chat:read")
        if denied is not None:
            return denied
        from openprogram.runtime.context.session_database import default_db

        payload, err = await asyncio.to_thread(
            list_branches_summary,
            default_db(),
            target,
            archived=bool(archived),
        )
        if err or payload is None:
            return _refused(err or "not_found", 404)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @app.post("/api/sessions/cross/new")
    async def api_cross_sessions_new(request: Request, body: dict | None = None):
        _, denied = _authorize_owner(request, "chat:write")
        if denied is not None:
            return denied
        data = body if isinstance(body, dict) else {}
        from openprogram.runtime.context.session_database import default_db

        created, err = await asyncio.to_thread(
            create_configured_session,
            default_db(),
            title=str(data.get("title") or ""),
            agent=str(data.get("agent") or "main"),
            project_id=data.get("project_id"),
            cwd=data.get("cwd"),
            harness=data.get("harness"),
            model=data.get("model"),
            permission_mode=data.get("permission_mode"),
            source=str(data.get("source") or "cli"),
            live_worker=True,
        )
        if err or created is None:
            return _refused(err or "create_failed", 400)
        return JSONResponse(created)

    @app.post("/api/sessions/cross/send")
    async def api_cross_sessions_send(request: Request, body: dict | None = None):
        _, denied = _authorize_owner(request, "chat:write")
        if denied is not None:
            return denied
        data = body if isinstance(body, dict) else {}
        payload, code = await asyncio.to_thread(_cross_send_sync, data, authority_of(request.scope))
        return JSONResponse(_with_chinese(payload), status_code=code)

    @app.get("/api/sessions/cross/read")
    async def api_cross_sessions_read(
        request: Request,
        target: str,
        head_id: str | None = None,
        start_turn: int = 0,
        end_turn: int = 0,
        last: int | None = None,
        no_tools: bool = False,
        max_chars: int = 60_000,
    ):
        _, denied = _authorize_owner(request, "chat:read")
        if denied is not None:
            return denied
        from openprogram.runtime.context.session_database import default_db

        payload, err, code = await asyncio.to_thread(
            read_target_summary,
            default_db(),
            target,
            head_id=head_id,
            start_turn=start_turn,
            end_turn=end_turn,
            last=last,
            no_tools=no_tools,
            max_chars=max_chars,
        )
        if err or payload is None:
            return _refused(err or "not_found", code)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @app.post("/api/sessions/cross/watch")
    async def api_cross_sessions_watch(request: Request, body: dict | None = None):
        _, denied = _authorize_owner(request, "chat:read")
        if denied is not None:
            return denied
        data = body if isinstance(body, dict) else {}
        target = str(data.get("target") or "").strip()
        timeout = max(1.0, min(float(data.get("timeout") or 300.0), 3600.0))
        # Opt-in: end the wait when the conversation asks its user something,
        # and say what it does now. Callers that do not ask see no new status.
        until_asked = data.get("until_needs_input") is True
        if not target:
            return _refused(_ARGUMENT_NEEDED, 400)

        async def asked(session_id: str) -> str:
            from openprogram.interfaces.server.websocket_actions.session.glance import _question

            return await asyncio.to_thread(_question, session_id) if until_asked else ""

        async def doing(session_id: str) -> dict[str, Any]:
            from openprogram.interfaces.server.websocket_actions.session.glance import session_glance

            if not until_asked:
                return {}
            glance = await asyncio.to_thread(session_glance, db, session_id)
            running = [block for block in glance["now"] or () if block.get("state") == "running"]
            return {"tool": {"name": running[-1]["tool"], "input": running[-1]["input"]} if running else None,
                    "steps": glance["steps"]}

        from openprogram.runtime.context.session_database import default_db

        db = default_db()
        # Check if target is an execution/job id first.
        if ":" not in target and _session_meta(db, target) is None:
            response = await _watch_execution(db, target, timeout, until_asked)
            if response is not None:
                return response

        is_sid_head = ":" in target and _session_meta(db, target.partition(":")[0].strip()) is not None
        whole_session = not is_sid_head and (
            _session_meta(db, target) is not None
            or resolve_session_by_id_or_title(db, target, include_archived=True)[0] is not None
        )
        run_sid, tip, err = await asyncio.to_thread(
            resolve_cross_target, db, target, "", allow_archived=True
        )
        if err or not run_sid:
            return _refused(err or _not_found(target), 404)

        deadline = time.monotonic() + timeout
        question = ""
        while time.monotonic() < deadline:
            busy = await asyncio.to_thread(
                _is_target_busy, run_sid, tip or None, whole_session=whole_session
            )
            if not busy:
                break
            question = await asked(run_sid)
            if question:
                break
            await asyncio.sleep(0.2)

        still_busy = await asyncio.to_thread(
            _is_target_busy, run_sid, tip or None, whole_session=whole_session
        )
        reply_text, resolved_head = await asyncio.to_thread(
            latest_reply_for_session, db, run_sid, None if whole_session else (tip or None)
        )
        return JSONResponse({
            "ok": True,
            "kind": "session" if whole_session else "branch",
            **_target_fields(target, run_sid),
            "head_id": resolved_head,
            "status": "idle" if not still_busy else "needs_input" if question else "timeout",
            "timed_out": bool(still_busy) and not question,
            "reply": reply_text,
            **({"question": question} if question and still_busy else {}),
            **(await doing(run_sid) if still_busy else {}),
        })

    @app.post("/api/sessions/cross/stop")
    async def api_cross_sessions_stop(request: Request, body: dict | None = None):
        _, denied = _authorize_owner(request, "chat:write")
        if denied is not None:
            return denied
        data = body if isinstance(body, dict) else {}
        payload, code = await asyncio.to_thread(_cross_stop_sync, data)
        return JSONResponse(_with_chinese(payload), status_code=code)

    @app.post("/api/sessions/cross/update")
    async def api_cross_sessions_update(request: Request, body: dict | None = None):
        _, denied = _authorize_owner(request, "chat:write")
        if denied is not None:
            return denied
        data = body if isinstance(body, dict) else {}
        from openprogram.runtime.context.session_database import default_db

        payload, err, code = await asyncio.to_thread(
            update_configured_session,
            default_db(),
            target=str(data.get("target") or ""),
            title=data.get("title"),
            cwd=data.get("cwd"),
            harness=data.get("harness"),
            model=data.get("model"),
            agent_id=data.get("agent_id"),
            permission_mode=data.get("permission_mode"),
            archived=data.get("archived"),
            live_worker=True,
        )
        if err or payload is None:
            return _refused(err or "update_failed", code)
        return JSONResponse(payload)

    @app.post("/api/sessions/cross/merge")
    async def api_cross_sessions_merge(request: Request, body: dict | None = None):
        _, denied = _authorize_owner(request, "chat:write")
        if denied is not None:
            return denied
        data = body if isinstance(body, dict) else {}
        raw_target = str(data.get("target") or data.get("session_id") or "").strip()
        raw_peers = data.get("peers") or []
        message = str(data.get("message") or "")
        agent_id = str(data.get("agent_id") or "main").strip() or "main"
        base_spec = data.get("base")

        from openprogram.interfaces.server import server as _s
        from openprogram.interfaces.server.websocket_actions.merge import (
            _normalize_peers,
            _run as _run_merge,
        )
        from openprogram.runtime.context.session_database import default_db

        db = default_db()
        target_row, t_err = await asyncio.to_thread(
            resolve_session_by_id_or_title, db, raw_target, include_archived=True
        )
        if t_err or target_row is None:
            return _refused(t_err or Both(f"Unknown target session {raw_target!r}", f"没有目标对话 {raw_target!r}"), 404)
        target_session_id = str(target_row["id"])

        resolved_peers: list[dict[str, Any]] = []
        raw_peer_tokens: list[str] = []
        for item in raw_peers if isinstance(raw_peers, list) else []:
            if isinstance(item, dict):
                normalized = _normalize_peers([item])
                if normalized:
                    resolved_peers.extend(normalized)
                    p = normalized[0]
                    raw_peer_tokens.append(f"{p['session_id']}:{p['head_id']}" if p.get("head_id") else p["session_id"])
            elif isinstance(item, str) and item.strip():
                token = item.strip()
                p_sid, p_tip, p_err = await asyncio.to_thread(
                    resolve_cross_target, db, token, target_session_id, allow_archived=True
                )
                if p_err or not p_sid:
                    return _refused(p_err or Both(f"Unknown peer {token!r}", f"没有对等分支 {token!r}"), 404)
                resolved_peers.append({"session_id": p_sid, "head_id": p_tip or None})
                raw_peer_tokens.append(token)

        if not resolved_peers:
            return _refused(Both("At least one peer branch is required", "至少需要一个对等分支"), 400)

        base_peer: int | None = None
        if base_spec is not None and base_spec != "":
            if isinstance(base_spec, int) and not isinstance(base_spec, bool):
                base_peer = base_spec
            elif isinstance(base_spec, str) and base_spec.strip().isdigit():
                base_peer = int(base_spec.strip())
            elif isinstance(base_spec, str):
                needle = base_spec.strip()
                match_idx = next(
                    (
                        idx for idx, (tok, p) in enumerate(zip(raw_peer_tokens, resolved_peers))
                        if tok == needle
                        or p["session_id"] == needle
                        or f"{p['session_id']}:{p.get('head_id') or ''}" == needle
                    ),
                    None,
                )
                if match_idx is None:
                    return _refused(Both(f"--base {needle!r} does not match a peer index or peer address",
                                         f"--base {needle!r} 不是对等分支的索引或地址"), 400)
                base_peer = match_idx
            if base_peer is not None and not (0 <= base_peer < len(resolved_peers)):
                return _refused(Both(f"--base index {base_peer} out of range (0..{len(resolved_peers) - 1})",
                                     f"--base 索引 {base_peer} 超出范围（0..{len(resolved_peers) - 1}）"), 400)

        touched = {target_session_id} | {p["session_id"] for p in resolved_peers if p.get("session_id")}
        busy_sid = await asyncio.to_thread(
            lambda: next((s for s in touched if s and _s._is_run_active(s)), None)
        )
        if busy_sid:
            return JSONResponse(
                _with_chinese({
                    "session_id": target_session_id,
                    "target_assistant_id": None,
                    "merged_from": [],
                    "final_text": "",
                    "failed": True,
                    "code": "run_active",
                    "error": _s.RUN_ACTIVE_ERROR,
                }),
                status_code=409,
            )

        branch_id = await asyncio.to_thread(_s._selected_branch, target_session_id)
        result = await asyncio.to_thread(
            _run_merge,
            target_session_id,
            resolved_peers,
            [],
            message,
            agent_id,
            base_peer,
            branch_id,
        )
        payload = {
            **_target_fields(raw_target, target_session_id),
            **result,
            "base_branch": result.get("base_peer"),
        }
        try:
            _s._broadcast(json.dumps({"type": "merge_branches_result", "data": payload}, default=str))
        except Exception:  # noqa: BLE001
            _log.debug("merge_branches_result broadcast failed", exc_info=True)
        if not payload.get("failed") and payload.get("target_assistant_id"):
            try:
                from openprogram.interfaces.server.transcript import publisher

                publisher.notice_merged(target_session_id)
            except Exception:  # noqa: BLE001
                _log.warning("merge not announced for session %s", target_session_id, exc_info=True)
        return JSONResponse(payload, status_code=500 if payload.get("failed") else 200)
