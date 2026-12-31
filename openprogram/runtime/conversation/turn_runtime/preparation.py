"""Turn preparation — pipeline steps 1-2 (dispatcher-split).

Step 1: ensure the session row exists and resolve the LLM history for
this turn (history_override / INHERIT_PARENT branch walk / explicit
branch_from fork). Step 2: resolve the user node's predecessor, recall
the memory prefetch, build the user_msg dict, seed the ROOT node and
persist the user message through the TurnWriter.

Called once per turn by ``_process_turn_once`` in ``__init__.py``;
returns the (session, history) pair the rest of the pipeline consumes.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Optional, TYPE_CHECKING

from openprogram.runtime.events import emit_safe
from openprogram.runtime.agent.turns.request import _InheritParent
from openprogram.runtime.conversation.turn_runtime.titles import _default_title
from openprogram.state.memory.chat_references import RUNTIME_PROMPT_SOURCES

if TYPE_CHECKING:
    from openprogram.runtime.conversation.turn_runtime.types import EventCallback
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.turn_runtime.turn_writer import TurnWriter

_log = logging.getLogger(__name__)
_code_context_failures: set[str] = set()


def continues_after_limit(req: "TurnRequest") -> bool:
    """Whether this turn goes on by itself after a usage limit reset
    (``conversation/limit_continuation.py``)."""
    mark = getattr(req, "limit_continuation", None)
    return bool(isinstance(mark, dict) and mark.get("message_id") and mark["message_id"] == req.user_msg_id)


def is_runtime_prompt(req: "TurnRequest") -> bool:
    """Whether the turn's prompt was written by the runtime, not a person.

    Such a prompt is still sent to the model, but the chat does not draw it
    as a message: a restart resume, for one, reads as the interrupted reply
    simply carrying on, and so does the turn a stop hook asked for."""
    return bool(req.source in RUNTIME_PROMPT_SOURCES or req.source == "hook_continue" or req.goal_trigger
                or req.restart_resume or continues_after_limit(req))


def _own_branch_tip(session: dict, req: "TurnRequest") -> str | None:
    """The tip of the branch the turn was admitted on, when that branch is
    recorded and is not the selected one; ``None`` reads the selected head.

    A turn keeps its branch: a message, a Goal continuation or a sub-agent's
    return admitted on one branch continues it even after the person
    switched to another."""
    branch = getattr(req, "branch_id", None)
    if not branch or branch == session.get("active_branch_id"):
        return None
    ref = (session.get("branch_refs") or {}).get(branch)
    if not isinstance(ref, dict) or ref.get("status") == "aborted":
        return None
    return ref.get("head_id") or None


_WARMUP_PROJECT_MARKERS = (
    ".git", ".hg", ".svn", "pyproject.toml", "setup.py", "setup.cfg",
    "package.json", "Cargo.toml", "go.mod", "pom.xml", "build.gradle",
    "build.gradle.kts", "CMakeLists.txt", "Makefile", "composer.json",
    "Gemfile", "Package.swift", "build.zig", "meson.build", "mix.exs",
    "pubspec.yaml", "deno.json", "tsconfig.json",
)


_RICH_MENTION_MARKERS = (
    "@symbol:", "@sym:", "@diff", "@staged", "@git:", "@agent:",
    '@"symbol:', '@"sym:', '@"git:', '@"agent:',
)


def _may_have_rich_mentions(text: Any) -> bool:
    """Zero-import fast check before lazily loading ``rich_mentions``."""
    if not isinstance(text, str) or "@" not in text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in _RICH_MENTION_MARKERS)


def _may_schedule_auto_warm(root: Any) -> bool:
    """Zero-import fast check before loading ``code_index_warmup``."""
    import os

    base = os.fspath(root)
    return any(os.path.exists(os.path.join(base, marker)) for marker in _WARMUP_PROJECT_MARKERS)


def _reader_may_prefetch(req: "TurnRequest", root: Any):
    """Return ``(reader, call)`` if this turn is allowed to read code in ``root``."""
    from openprogram.models.providers.types import ToolCall
    from openprogram.runtime.conversation.model_tools import (
        apply_turn_tool_filters,
        load_agent_profile,
        resolve_tools,
    )
    from openprogram.runtime.tool_calls import limits

    profile = req.profile_snapshot if req.profile_snapshot is not None else load_agent_profile(req.agent_id)
    tools = resolve_tools(profile, req.tools_override, source=req.source)
    tools = apply_turn_tool_filters(tools, req, source=req.source)
    reader = next((tool for tool in tools or () if tool.name == "read"), None)
    call = ToolCall(id="code-prefetch", name="read")
    if reader is None or not limits.leaves_read_uncounted(reader, call):
        return None, call
    probe = {"file_path": str(root)}
    if (not limits.reads_only(reader, probe) or limits.wants_approval(reader, probe)
            or limits.refused_unasked(reader, req, call.id, probe) is not None):
        return None, call
    return reader, call


def _prefetch_code_context(
    query: str,
    *,
    req: "TurnRequest",
    session: dict[str, Any],
    db,
) -> str:
    """Where the names a message writes as code are defined, from an index the project already has.

    When the project has no index on disk yet, eligible code projects are
    scheduled for non-blocking background warming so subsequent turns receive
    code context without stalling Turn 1.

    ``OPENPROGRAM_PROACTIVE_CODE_PREFETCH=0`` turns it off.
    """
    import hashlib
    import os
    import sys
    from pathlib import Path
    from openprogram.host import sandbox
    from openprogram.runtime.conversation.session_settings.workdir import project_workdir_for
    from openprogram.runtime.conversation.turn_runtime.turn_context import (
        sandbox_override_for_turn, worktree_for_turn,
    )
    from openprogram.runtime.tool_calls import limits
    from openprogram.state.store.project.project_store import DEFAULT_PROJECT_ID, project_for_session
    from openprogram.state.worktree.context import current_worktree_path
    from openprogram.state.authority import normalize_authority
    from openprogram.state.code_index import get_pooled_repo_index, names_as_code
    from openprogram.state.paths import get_state_dir
    from openprogram.state.safeguards.taint_ledger import contains_secret_material

    flag = os.environ.get("OPENPROGRAM_PROACTIVE_CODE_PREFETCH", "1").strip().lower()
    if flag in {"0", "false", "off"}:
        return ""
    if normalize_authority(req).get("authority_tier") != "owner":
        return ""
    clean_q = str(query or "").strip()
    has_code_names = bool(names_as_code(clean_q)[0])
    # work_dir binds a session to a project at creation. Re-resolve the
    # binding for this branch, never a path supplied by a turn or stale
    # session metadata. An unbound chat must not search the home directory.
    project_id = session.get("project_id")
    if not project_id or project_id == DEFAULT_PROJECT_ID:
        return ""
    project = project_for_session(req.session_id)
    if project is None or project.id != project_id:
        return ""
    directory = project_workdir_for(req.session_id)
    if directory is None:
        return ""
    tree = worktree_for_turn(req)
    if tree is not None and tree.parent_session != req.session_id:
        return ""
    root = Path(tree.worktree_path if tree else directory).resolve()
    # A production Job may have bound its own directory before preparation.
    # A conflicting or unregistered binding never falls back to the project.
    bound = current_worktree_path()
    if bound is not None and Path(bound).resolve() != root:
        return ""
    if not root.is_dir():
        return ""
    repo_hash = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:16]
    db_file = get_state_dir() / "repo_index" / f"{repo_hash}.sqlite"
    if not db_file.exists():
        if _may_schedule_auto_warm(root):
            override = sandbox_override_for_turn(req, db)
            policy = sandbox.resolve_policy(session_enabled=override) or sandbox.SandboxPolicy()
            if (not sandbox.read_is_denied(str(root), policy)
                    and _reader_may_prefetch(req, root)[0] is not None):
                from openprogram.state.code_index_warmup import schedule_repo_index_warmup

                schedule_repo_index_warmup(root)
        return ""
    warmup_mod = sys.modules.get("openprogram.state.code_index_warmup")
    if warmup_mod is not None and warmup_mod.is_repo_index_warming(root):
        return ""
    if not has_code_names:
        return ""

    idx = get_pooled_repo_index(root, refresh=False)
    hits = idx.definitions_named_in(clean_q, limit=4)
    if not hits:
        return ""

    # Preloading code must not give a tool-restricted task access it
    # would lack if it requested the file itself.
    from openprogram.models.providers.types import ToolCall
    from openprogram.runtime.conversation.model_tools import (
        apply_turn_tool_filters,
        load_agent_profile,
        resolve_tools,
    )

    profile = req.profile_snapshot if req.profile_snapshot is not None else load_agent_profile(req.agent_id)
    tools = resolve_tools(profile, req.tools_override, source=req.source)
    tools = apply_turn_tool_filters(tools, req, source=req.source)
    reader = next((tool for tool in tools or () if tool.name == "read"), None)
    call = ToolCall(id="code-prefetch", name="read")
    if reader is None or not limits.leaves_read_uncounted(reader, call):
        return ""
    override = sandbox_override_for_turn(req, db)
    policy = sandbox.resolve_policy(session_enabled=override) or sandbox.SandboxPolicy()

    def _esc(val: str) -> str:
        return val.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    lines: list[str] = ["<proactive-code-context>"]
    total_chars = len(lines[0])
    for item in hits:
        rel = str(item.get("relpath") or item.get("file") or "").strip()
        if not rel:
            continue
        try:
            abs_p = (root / rel).resolve()
            if (not abs_p.is_relative_to(root) or not abs_p.is_file()
                    or sandbox.read_is_denied(str(abs_p), policy)):
                continue
            args = {"file_path": str(abs_p)}
            if (not limits.reads_only(reader, args) or limits.wants_approval(reader, args)
                    or limits.refused_unasked(reader, req, call.id, args) is not None
                    or limits.refused_unasked(reader, req, call.id, {"file_path": rel}) is not None):
                continue
        except OSError:
            continue
        # The file may have been edited since it was indexed.
        item = idx.as_it_is_now(item)
        if item is None:
            continue
        qname = str(item.get("qualname") or item.get("name") or "")
        s_line = item.get("start_line") or item.get("line") or 0
        e_line = item.get("end_line") or s_line
        snippet = str(item.get("snippet") or item.get("signature") or "").strip().replace("\n", " ")[:180]
        if contains_secret_material(snippet) or contains_secret_material(rel) or contains_secret_material(qname):
            continue
        entry = f"- {_esc(qname)} ({_esc(rel)}:{s_line}-{e_line})" + (
            f" :: {_esc(snippet)}" if snippet else ""
        )
        if total_chars + len(entry) > 1800:
            break
        lines.append(entry)
        total_chars += len(entry)
    if len(lines) <= 1:
        return ""
    lines.append("</proactive-code-context>")
    return "\n".join(lines)


_ANAPHORIC_RE = re.compile(
    r"(上次|那个|这个|那些|这些|他|她|它|按.{0,6}说|前面|刚才|上面|那份|那位|那个方案|那个人"
    r"|\b(?:that|this|it|its|they|them|their|he|she|him|her|previous|last one|same|above|earlier)\b)",
    re.IGNORECASE,
)
_PURE_ACK_RE = re.compile(
    r"^\s*(?:(?:ok|okay|k|kk|yes|yep|yeah|sure|fine|cool|great|nice|good|thanks|thank you|thx|ty|"
    r"got it|sounds good|makes sense|that(?:'s| is) (?:fine|good|great|ok|okay)|that works|"
    r"continue|go on|go ahead|keep going|"
    r"好的|好吧|好|嗯|嗯嗯|行|行吧|可以|对|对的|是的|谢谢|多谢|收到|明白|知道了|没问题|继续)[\s,!！.。，、~]*)+$",
    re.IGNORECASE,
)
_MAX_CONTEXT_TERMS = 6


def _message_plain_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def _enrich_recall_context_terms(
    user_text: str, history: list[dict[str, Any]],
) -> list[str]:
    """Zero-LLM contextual terms from the last 1-2 turns for short/anaphoric follow-ups.

    Keeps pure acknowledgements/greetings (e.g. ``"ok 继续"``, ``"thanks"``,
    ``"ok, got it"``) silent by returning ``[]``.
    """
    if not user_text or not history:
        return []
    if _PURE_ACK_RE.match(user_text):
        return []
    from openprogram.state.memory.chat_references import is_runtime_turn
    from openprogram.state.memory.retrieval.words import content_terms

    primary = content_terms(user_text)
    anaphoric = bool(_ANAPHORIC_RE.search(user_text))
    if not primary and not anaphoric:
        return []
    if len(primary) > 3 and not anaphoric:
        return []

    seen = set(primary)
    selected: list[str] = []
    # Prefer the most recent 2 user turns first, then the latest assistant reply.
    recent_users: list[str] = []
    last_assistant = ""
    for row in reversed(history):
        if not isinstance(row, dict) or is_runtime_turn(row):
            continue
        role = row.get("role")
        if role == "user" and len(recent_users) < 2:
            text = _message_plain_text(row).strip()
            if text:
                recent_users.append(text)
        elif role == "assistant" and not last_assistant:
            text = _message_plain_text(row).strip()
            if text:
                last_assistant = text[:400]
        if len(recent_users) >= 2 and last_assistant:
            break

    for source_text in (*recent_users, last_assistant):
        if not source_text:
            continue
        for term in content_terms(source_text):
            if term not in seen:
                seen.add(term)
                selected.append(term)
                if len(selected) >= _MAX_CONTEXT_TERMS:
                    return selected
    return selected


def prepare_turn(
    *,
    db,
    req: "TurnRequest",
    writer: "TurnWriter",
    user_msg_id: str,
    on_event: "EventCallback",
    assistant_msg_id: str | None = None,
) -> tuple[dict, list[dict]]:
    """Steps 1-2 of the turn pipeline. Returns ``(session, history)``."""
    # 1. Ensure session exists. Load history along the *active branch*
    #    (parent-walked from head_id) instead of the full append log,
    #    so retried / forked branches don't pollute the LLM context.
    session = db.get_session(req.session_id)
    if session is None:
        db.create_session(
            req.session_id, req.agent_id,
            title=_default_title(req),
            source=req.source,
            channel=req.source if req.source in {"wechat", "telegram", "discord", "slack", "feishu", "dingtalk"} else None,
            peer_display=req.peer_display,
            peer_id=req.peer_id,
        )
        session = db.get_session(req.session_id) or {}
    # A message the caller stored before is read with its history, once: a
    # long conversation's rows cost more than the rest of this step.
    at_message = None
    if req.user_already_persisted and req.history_override is None:
        from openprogram.runtime.context.compaction.persistence import rendered_history
        at_message = rendered_history(db, req.session_id, head_id=user_msg_id) or None
    if req.history_override is not None:
        history = list(req.history_override)
    elif at_message is not None and isinstance(req.branch_from, _InheritParent):
        history = at_message
    elif isinstance(req.branch_from, _InheritParent):
        # Normal append — walk the turn's own branch: the selected one
        # unless the person selected another since it was admitted.
        from openprogram.runtime.context.compaction.persistence import rendered_history
        own_tip = _own_branch_tip(session, req)
        history = (rendered_history(db, req.session_id, head_id=own_tip) if own_tip
                   else rendered_history(db, req.session_id)) \
            or db.get_messages(req.session_id)
    elif req.branch_from is None:
        # Root-level fork — LLM starts with empty history.
        history = []
    else:
        # Sibling fork — history is the branch ending at the explicit
        # parent. LLM sees what existed up to the fork point, not
        # what's currently on the active branch.
        # A stored message is sent with ``at_message``; the memory policy
        # below reads no text of these rows.
        read_branch = db.get_branch_outline if at_message is not None else db.get_branch
        history = read_branch(req.session_id, req.branch_from)

    from openprogram.state.memory.policy import bind_history, stamp
    policy_history = list(history)
    if req.spawn_caller:
        caller_session = req.spawned_from_session or req.session_id
        caller_rows = db.get_messages_by_id(caller_session, [req.spawn_caller])
        policy_history.extend(caller_rows or [{"memory_policy": {}}])
    bind_history(req, policy_history)

    # 2. Persist user message immediately (so a crash mid-stream still
    #    leaves the user's input recorded). Resolve predecessor:
    #      INHERIT_PARENT → tail of active branch, or NULL if empty
    #      explicit None  → NULL (root-level fork)
    #      explicit str   → that string (sibling fork)
    if isinstance(req.branch_from, _InheritParent):
        if history:
            user_caller_id = history[-1].get("id")
        else:
            user_caller_id = _own_branch_tip(session, req) or session.get("head_id")
    else:
        user_caller_id = req.branch_from
    # Memory prefetch belongs to THIS turn, not to the system prompt
    # (dag/overview.md §7). Recall it here, where the user node id is known,
    # so it can be stamped on the node for replay; the agent loop renders it
    # as a prefix block inside the wire user message. Recomputing it per LLM
    # call would be pointless — it only ever varies with the user's input.
    memory_prefetch = ""
    recall_query = req.user_text if req.recall_query is None else req.recall_query
    if recall_query:
        try:
            from openprogram.state.authority import normalize_authority
            from openprogram.state.memory import get_backend

            context_terms = (
                _enrich_recall_context_terms(recall_query, history)
                if req.recall_query is None else []
            )
            backend = get_backend()
            tier = normalize_authority(req).get("authority_tier")
            # The tier of the turn being prepared, resolved here and passed
            # down. The backend must not re-derive it: by the time recall
            # runs, a pairing could have changed, and the answer belongs to
            # the request as it was authorized.
            if context_terms:
                try:
                    memory_prefetch = backend.search(
                        recall_query,
                        session_id=req.session_id,
                        tier=tier,
                        context_terms=context_terms,
                    ) or ""
                except TypeError:
                    memory_prefetch = backend.search(
                        recall_query,
                        session_id=req.session_id,
                        tier=tier,
                    ) or ""
            else:
                memory_prefetch = backend.search(
                    recall_query,
                    session_id=req.session_id,
                    tier=tier,
                ) or ""
        except Exception as exc:
            from openprogram.state.memory.policy import require_or_empty
            require_or_empty(exc)
            memory_prefetch = ""
        try:
            code_ctx = _prefetch_code_context(recall_query, req=req, session=session, db=db)
            if code_ctx:
                memory_prefetch = f"{memory_prefetch}\n\n{code_ctx}" if memory_prefetch else code_ctx
        except Exception as exc:
            # The turn goes on without it. Told once in a process for each kind of failure.
            kind = type(exc).__name__
            _log.log(logging.DEBUG if kind in _code_context_failures else logging.WARNING,
                     "no code context for this turn (%s: %s)", kind, exc)
            _code_context_failures.add(kind)
    user_msg: dict[str, Any] = {
        "id": user_msg_id,
        "role": "user",
        "content": req.user_text,
        "timestamp": time.time(),
        "predecessor": user_caller_id,
        "source": req.source,
        "peer_display": req.peer_display,
        "peer_id": req.peer_id,
        "speaker_id": req.speaker_id,
        "speaker_display": req.speaker_display,
        # Stamp which agent this turn was sent to so the UI can render
        # per-agent avatar / label / colour. Same field on assistant
        # below — the pair lets the UI tag both halves of a turn.
        "agent_id": req.agent_id,
    }
    turn_stamp = stamp(req)
    user_msg.update(turn_stamp)
    if req.spawn_caller and req.spawned_from_session:
        # A cross-session fork has two independent relations: predecessor is
        # the exact target-session context node, while caller identifies the
        # source-session node that requested the work.  Keep the node id on
        # the graph edge and persist only its session namespace as metadata.
        user_msg["caller"] = req.spawn_caller
        user_msg["spawned_from_session"] = req.spawned_from_session
    from openprogram.state.authority import normalize_authority, stamp_schema
    user_msg.update(normalize_authority(req))
    # Marks the node as written by a build that records authority, so a
    # later reader can tell "this turn was never attributed" from "this
    # turn predates attribution" instead of granting both the benefit of
    # the doubt.
    stamp_schema(user_msg)
    # System-internal triggers — job_followup auto-notification, failed
    # checks of a pull request — write a user-role node so the LLM
    # treats it as a turn, but they're NOT chats the human typed.
    # Mark display="runtime" so the chat panel renders them as a
    # quiet system marker (transparent surface, robot avatar) rather
    # than as a regular blue You-bubble that makes it look like the
    # user sent two messages in a row.
    #
    # Note: ``agent_spawn`` (the sub-agent's own first user msg) is
    # intentionally NOT in this set. When the user checks out the
    # sub branch, they want to see the prompt that started it — it's
    # the natural "You" message on that branch's HEAD path. On main,
    # the linear_history walk doesn't reach it (it's only on the sub
    # branch chain), so leaving it visible doesn't pollute main.
    if is_runtime_prompt(req):
        user_msg["display"] = "runtime"
    # What kind of row this is must not be read back from its text.
    if req.message_origin:
        user_msg["origin"] = req.message_origin
    elif req.speaker_kind in ("owner", "human") and not is_runtime_prompt(req):
        user_msg["origin"] = "person"
    if req.restart_resume:
        # The chat draws this turn's reply as the rest of the reply the
        # restart cut off, with no row for the prompt (Codex likewise keeps
        # a recovered turn under its original one).
        user_msg["trigger"] = "restart"
    elif continues_after_limit(req):
        # The chat draws no message for it and takes the limit's card away.
        user_msg["trigger"] = "limit_reset"
    if req.notice:
        user_msg["notice"] = req.notice
    if req.starts_goal:
        # The message that sets a Goal; the chat labels it Goal.
        user_msg["starts_goal"] = True
    if req.automation:
        # Still drawn as the message it is; a reader of the history can tell
        # that nobody typed it (always_on/pending.py).
        user_msg["automation"] = req.automation
    # The date the turn is sent on goes beside its message, not in the system
    # prompt, so a conversation that crosses midnight keeps its cached prefix.
    # What goes beside the message is stored on its node as it happens
    # (``context.prompt_assembly.turn_context``): the date, a rewind made before this turn,
    # the memory it recalled (replay reproduces the exact wire message from
    # the node) and a scheduled run's note, sent after the recalled memory.
    from openprogram.runtime.context.prompt_assembly import turn_context as _turn_context
    from openprogram.runtime.context.prompt_assembly.components import current_date_note
    current_date = current_date_note()
    beside: list[dict[str, Any]] = []
    for ident, text in (
        ("date", current_date),
        ("memory_prefetch", memory_prefetch),
        ("run_note", req.run_note),
        ("application", getattr(req, "application_note", None)),
        ("tool_guide", getattr(req, "guide_note", None)),
    ):
        if isinstance(text, str) and text:
            beside.append({"kind": _turn_context.ATTACHMENT, "id": ident, "text": text})

    stored_loaded = False
    stored_user: Any = {}
    stored_entries: list[dict] = []

    def _stored_user_and_entries() -> tuple[Any, list[dict]]:
        nonlocal stored_loaded, stored_user, stored_entries
        if not stored_loaded:
            stored_loaded = True
            if hasattr(db, "get_messages_by_id"):
                stored_user = (db.get_messages_by_id(req.session_id, [user_msg_id]) or [{}])[0]
            stored_entries = _turn_context.entries(stored_user)
        return stored_user, stored_entries

    user_text = req.user_text
    if isinstance(user_text, str) and "@" in user_text and _may_have_rich_mentions(user_text):
        rich_mentions_ctx = ""
        if req.user_already_persisted:
            _, se = _stored_user_and_entries()
            rich_mentions_ctx = _turn_context.entry_text(se, "rich_mentions")
        if not rich_mentions_ctx and not is_runtime_prompt(req):
            try:
                from openprogram.runtime.conversation.rich_mentions import resolve_rich_mentions

                rich_mentions_ctx = resolve_rich_mentions(user_text, req=req, session=session, db=db)
            except Exception as exc:
                _log.debug("rich mention resolution failed (%s: %s)", type(exc).__name__, exc)
                rich_mentions_ctx = ""
        if rich_mentions_ctx:
            beside.append({"kind": _turn_context.ATTACHMENT, "id": "rich_mentions", "text": rich_mentions_ctx})
    if not req.restart_resume:
        # The reply this message follows was stopped: the note is written
        # now, onto this message, so every later request sends it unchanged.
        interrupted = _interrupted_note(
            db, req, user_msg_id, user_caller_id,
            load_stored=_stored_user_and_entries if req.user_already_persisted else None,
        )
        if interrupted:
            beside.append({"kind": _turn_context.ATTACHMENT, "id": "interrupted", "text": interrupted})
    from openprogram.runtime.conversation.turn_runtime.loop_runner import owns_conversation_contract
    if owns_conversation_contract(req):
        # A rewind is told to the conversation's own next turn. It is taken
        # now, onto this message, so a turn that fails and is sent again
        # still carries it.
        from openprogram.runtime.conversation.rewinds.rewind_marks import take_rewind_note
        from openprogram.runtime.conversation.view_context import take_view_context
        if req.user_already_persisted:
            _, se = _stored_user_and_entries()
            earlier = _turn_context.entry_text(se, "rewind")
            earlier_view = _turn_context.entry_text(se, "view_context")
        else:
            earlier = ""
            earlier_view = ""
        rewind_note = take_rewind_note(req.session_id)
        if earlier and rewind_note:
            beside.append({"kind": _turn_context.ATTACHMENT, "id": "rewind", "text": f"{earlier}\n\n{rewind_note}"})
        elif earlier or rewind_note:
            beside.append({"kind": _turn_context.ATTACHMENT, "id": "rewind", "text": earlier or rewind_note})
        # What a view in the conversation last said it shows (MCP Apps'
        # ``ui/update-model-context``) goes to this turn, taken the same way.
        view_note = take_view_context(req.session_id)
        if earlier_view and view_note:
            beside.append({"kind": _turn_context.ATTACHMENT, "id": "view_context", "text": f"{earlier_view}\n\n{view_note}"})
        elif earlier_view or view_note:
            beside.append({"kind": _turn_context.ATTACHMENT, "id": "view_context", "text": earlier_view or view_note})
    beside_meta = _turn_context.node_metadata(beside)
    user_msg.update(beside_meta)
    turn_settings = getattr(req, "turn_settings", None)
    if turn_settings:
        # What this turn ran with and where each value came from, frozen at
        # admission: the conversation's own record of the turn's settings.
        user_msg["turn_settings"] = turn_settings
        if turn_settings.get("model_changed_from"):
            # The branch follows its Agent and the Agent's model changed:
            # one quiet row above this message says so.
            user_msg["model_change"] = {"from": turn_settings["model_changed_from"],
                                        "to": turn_settings.get("model"),
                                        "follows": "agent"}
    # Persist a lightweight attachment manifest (count + media types)
    # so /resume + the search picker can show "[2 images]" badges
    # without re-loading the base64 blobs. Full data still goes to
    # the LLM via the in-context UserMessage but doesn't need to live
    # in SessionDB rows — that would bloat the FTS5 index with base64.
    if req.attachments:
        manifest = []
        for att in req.attachments:
            if isinstance(att, dict):
                manifest.append({
                    "type": att.get("type"),
                    "media_type": att.get("media_type"),
                    "size_b64": len(att.get("data") or ""),
                })
        user_msg["extra"] = json.dumps({"attachments": manifest},
                                         default=str)
        # The images themselves, kept so later requests send them again
        # after the text, where the turn put them (``store.session.media``).
        try:
            from openprogram.state.store.session.files.media import records_for_attachments
            # The text block comes first when the turn has text (loop_runner).
            media = records_for_attachments(db._session_dir(req.session_id), req.attachments,  # noqa: SLF001
                                            1 if req.user_text else 0)
        except Exception:  # noqa: BLE001 - the turn goes on without the copy
            _log.warning("user message media not kept for session %s", req.session_id, exc_info=True)
            media = []
        if media:
            user_msg["media"] = media
    # Ensure ROOT node exists (session DAG root). Idempotent.
    #
    # ``advance_head=False``: seeding the graph root is not a turn
    # extending the conversation, so it must not move head — the head
    # policy belongs to the TurnWriter alone (context/compaction.md §5).
    # With the shim's default the seed set head to "ROOT", which an
    # ordinary turn then overwrote milliseconds later and nobody
    # noticed; a session whose FIRST turn is a spawn turn writes
    # nothing head-advancing after it, so head stayed parked on ROOT.
    _ROOT_ID = "ROOT"
    try:
        from openprogram.state.store.session.nodes import Call as _RCall, ROLE_USER as _RU
        from openprogram.state.store import SessionNodeWriter as _GShim0
        if not db.message_exists(req.session_id, _ROOT_ID):
            _GShim0(db, req.session_id, advance_head=False).append(_RCall(
                id=_ROOT_ID, created_at=time.time(), role=_RU,
                output="", metadata={"display": "root"},
            ))
    except Exception:
        # Without a root the session graph is disconnected, so this is a
        # real defect even though the turn can still proceed.
        _log.warning(
            "failed to seed ROOT node for session %s",
            req.session_id, exc_info=True,
        )

    if not req.user_already_persisted:
        # Write the user node through the TurnWriter — the one object
        # allowed to move this turn's head (turn_writer.py).
        writer.persist_user(user_msg_id, user_msg, user_caller_id)
        on_event({
            "type": "chat_ack",
            "data": {"session_id": req.session_id, "msg_id": user_msg_id},
        })
        # Broadcast the inbound user message itself so any UI tailing
        # this session (web sidebar transcript, TUI mirror) shows it
        # in real time — without this, channel-sourced messages
        # (wechat / discord) only appeared after the LLM started
        # replying. Carries source + peer_display so the UI can label
        # it appropriately and dedup against optimistic renders.
        on_event({
            "type": "chat_response",
            "data": {
                "type": "user_message",
                "session_id": req.session_id,
                "msg_id": user_msg_id,
                "content": req.user_text or "",
                "source": req.source,
                "peer_display": req.peer_display,
                "timestamp": user_msg.get("timestamp"),
                "predecessor": user_msg.get("predecessor"),
                # A runtime trigger (agent notice, merge) draws as a
                # quiet row live too, not as a bubble the user typed.
                "display": user_msg.get("display"),
                "notice": user_msg.get("notice"),
                "trigger": user_msg.get("trigger"),
                "model_change": user_msg.get("model_change"),
            },
        })
    else:
        # Caller already wrote the user msg + emitted ack (webui
        # path): the history is the one that ends at it.
        history = at_message or history
    # The message is in the conversation (written here or by the chat action
    # before): a person's message can answer a decision in the pending inbox.
    from openprogram.runtime.conversation.always_on import pending as _pending
    _pending.person_wrote(req.session_id, user_msg)

    # A prompt that starts a turn is a point its branch can rewind to, on the
    # selected branch or beside it (another branch, a scheduled run's own).
    # A turn with no point of its own records its file edits in the point it
    # belongs to: its spawner's, or the nearest earlier prompt on its branch.
    from openprogram.state.store.snapshot.checkpoint.helpers import (
        capture_prompt_checkpoint,
        join_prompt_checkpoint,
    )
    from openprogram.runtime.conversation.turn_runtime.finalize import record_left_running

    spawned = req.source == "agent_spawn" or bool(req.spawn_caller or req.spawned_from_session)
    # Before the prompt's own point: what changed until now is not this turn's.
    record_left_running(req.session_id, last=not spawned)
    if (
        req.source != "agent_spawn"
        and not is_runtime_prompt(req)
        and not req.restart_resume
        and (getattr(req, "advance_head", True) or not spawned)
    ):
        capture_prompt_checkpoint(db, req.session_id, user_msg_id, assistant_msg_id)
    elif assistant_msg_id:
        join_prompt_checkpoint(
            db, req.session_id, assistant_msg_id, spawned=spawned,
            # A job names its caller's session even when that is this one.
            spawned_by=(
                req.spawn_caller
                if req.spawned_from_session in (None, "", req.session_id) else None
            ),
            ancestors=lambda: [
                message["id"] for message in reversed(db.get_branch(req.session_id, user_msg_id))
                if message.get("id")
            ],
        )

    # 事件层 tap：无论哪条持久化路径（webui 先存 / dispatcher 自己存），
    # "用户消息提交了"都成立，所以放在分支外。
    emit_safe(
        "user.prompt_submitted", "user",
        {"msg_id": user_msg_id, "chars": len(req.user_text or "")},
        {"session": req.session_id},
    )

    if req.user_already_persisted:
        # The caller stored the message before this turn recalled memory or
        # was given its note; later turns render both from the node.
        sent_before = {key: value for key, value in (
            ("turn_settings", getattr(req, "turn_settings", None)),
            ("model_change", user_msg.get("model_change")),) if value}
        db.merge_node_metadata(req.session_id, user_msg_id, {
            **turn_stamp, **sent_before, **beside_meta})
    _record_last_branch(db, req)
    return session, history


def _record_last_branch(db, req: "TurnRequest") -> None:
    """Remember the branch a person's message was last written to
    (``last_branch_id``): where an entry that names no branch, and a
    conversation opened afresh, continue. A background turn (a scheduled
    run, a check-in) is not a person's message and leaves it alone."""
    branch = getattr(req, "branch_id", None)
    if not branch or getattr(req, "background", False):
        return
    try:
        if (db.get_session(req.session_id) or {}).get("last_branch_id") != branch:
            db.update_session(req.session_id, last_branch_id=branch)
    except Exception:  # noqa: BLE001 - the selected branch stays the default
        _log.debug("last branch not recorded for %s", req.session_id, exc_info=True)


def _interrupted_note(
    db, req: "TurnRequest", user_msg_id: str, parent_id: Optional[str],
    *, load_stored=None,
) -> str:
    """The note this message carries when the reply it follows was stopped.

    A message stored before this turn keeps the note it already has (a turn
    sent again sends the same bytes); otherwise the note comes from the
    reply the message follows on its own branch, so a message on a new
    branch from a stopped reply carries it and a retry of the message
    before it does not (``stop_reasons.interruption_note``).
    """
    from openprogram.runtime.context.prompt_assembly import turn_context as _turn_context
    from openprogram.runtime.execution.run_control.stop_reasons import interruption_note

    if not hasattr(db, "get_messages_by_id"):
        return ""
    try:
        if req.user_already_persisted:
            if load_stored is not None:
                stored, se = load_stored()
            else:
                stored = (db.get_messages_by_id(req.session_id, [user_msg_id]) or [{}])[0]
                se = _turn_context.entries(stored)
            kept = _turn_context.entry_text(se, "interrupted")
            if kept or not isinstance(stored, dict):
                return kept
            parent_id = stored.get("predecessor") or parent_id
        if not parent_id:
            return ""
        parent = (db.get_messages_by_id(req.session_id, [parent_id]) or [None])[0]
        return interruption_note(_turn_context.reply_interruption(parent))
    except Exception:  # noqa: BLE001 - the turn goes out without the note
        _log.debug("interruption note not read for %s", req.session_id, exc_info=True)
        return ""
