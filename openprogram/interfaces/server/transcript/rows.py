"""Display rows from stored rows: the one place a transcript row is shaped."""
from __future__ import annotations

import json
from typing import Any

from openprogram.state.messages.failure_text import headline_fields

from .blocks import assign_block_ids, project_blocks
from .children import assign_block_owners, is_reference_card
from .legacy import (
    attach_with_call,
    chapter_pinned_at,
    read_notice,
    read_pasted_elements,
    read_speaker,
    receipt_address,
)
from .status import is_open_status, stored_row_status

_SYSTEM_EVENT_KINDS = {"compaction", "snip", "event", "unreadable"}
_GOAL_SPAWN_LABELS = {"goal 判定", "goal 完善"}


def _present(row: dict) -> dict:
    return {key: value for key, value in row.items() if value is not None}


def _truthy(value: Any) -> Any:
    """``value || undefined``: an empty object or list counts as present."""
    if value is None or value is False or value == "" or (isinstance(value, (int, float)) and value == 0):
        return None
    return value


def _string(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _number(value: Any) -> Any:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _sibling_fields(row: dict) -> dict:
    return {
        "siblingIndex": row.get("sibling_index"), "siblingTotal": row.get("sibling_total"),
        "prevSiblingId": row.get("prev_sibling_id"), "nextSiblingId": row.get("next_sibling_id"),
    }


class _CallTrees:
    """The rows folded into a reply's call tree, by the row that called them."""

    def __init__(self, rows: list[dict]):
        by_id = {row["id"]: row for row in rows if row.get("id")}
        self.kids: dict[str, list[dict]] = {}
        self.folded: set[str] = set()
        for row in rows:
            caller, row_id = row.get("caller"), row.get("id")
            if not caller or caller == "ROOT" or not row_id or caller not in by_id:
                continue
            is_tool = row.get("role") == "tool" and bool(row.get("function"))
            is_leaf = row.get("role") == "assistant" and by_id[caller].get("role") == "tool"
            if is_tool or is_leaf:
                self.kids.setdefault(caller, []).append(row)
                self.folded.add(row_id)

    def node(self, row: dict) -> dict:
        kids = [self.node(kid) for kid in self.kids.get(row.get("id") or "", [])]
        content = row.get("content") if isinstance(row.get("content"), str) else None
        failed = row.get("status") == "error" or row.get("is_error") is True
        return _present({
            "path": row.get("id"), "tool_call_id": row.get("tool_call_id") or None,
            "name": "LLM" if row.get("role") == "assistant" else (row.get("function") or "call"),
            "status": row.get("status"), "output": content,
            "error": (content or "error") if failed else None,
            "duration_ms": row.get("duration_ms"), "children": kids or None,
        })


def _sender_exists(db: Any, address: str) -> bool:
    """Whether the session a receipt names exists, so a typed look-alike stays the person's own message."""
    session_id = address.split(":", 1)[0]
    if not session_id:
        return False
    if db is None:
        from openprogram.runtime.context.session_database import default_db

        db = default_db()
    try:
        get_meta = getattr(db, "get_session_meta", None)
        found = get_meta(session_id) if callable(get_meta) else db.get_session(session_id)
        if found is not None:
            return True
        if len(session_id) == 18 and callable(getattr(db, "list_sessions", None)):
            try:
                listed = db.list_sessions(limit=10_000, include_archived=True)
            except TypeError:
                listed = db.list_sessions()
            return any(
                str((row or {}).get("id") or "").startswith(session_id)
                for row in (listed or ())
            )
        return False
    except Exception:  # noqa: BLE001 - an unreadable store names no sender
        return False


def _user_row(row: dict, row_id: str, timestamp: Any, db: Any) -> dict:
    spawned = row.get("spawned_from") or {}
    origin = row.get("origin")
    if origin == "agent":
        origin = "agent_delivery"
    drawn = _present({
        "id": row_id, "role": "user", "content": row.get("content") or "",
        "display": "runtime" if row.get("display") == "runtime" else None,
        "status": "done", "timestamp": timestamp, "agentId": row.get("agent_id") or None,
        "source": _string(row.get("source")), "notice": read_notice(row.get("notice")),
        "trigger": row.get("trigger") if row.get("trigger") in ("restart", "limit_reset") else None,
        "startsGoal": True if row.get("starts_goal") is True else None,
        "compare": _comparison(row.get("compare")),
        "audioAttachments": _audio_attachments(row) if row.get("audio_attachments") else None,
        "speaker": read_speaker(row), "steering": row.get("steering") is True,
        "calledBy": _string(row.get("predecessor")), "pastedElements": read_pasted_elements(row),
        "spawnedFrom": _present({
            "callerId": spawned["caller_id"],
            "label": spawned.get("label") or None,
            "sessionId": _string(spawned.get("session_id")) or None,
        })
        if spawned.get("caller_id") else None,
        "chapterPinnedAt": chapter_pinned_at(row.get("chapter")),
        **_live_control(row),
        **_sibling_fields(row),
    })
    if origin not in ("person", "agent_delivery"):
        # An old row with no origin: a receipt line counts only when the session it names exists.
        address = receipt_address(row.get("content") or "")
        origin = "agent_delivery" if address and _sender_exists(db, address) else "person"
    drawn["origin"] = origin
    request = row.get("client_request_id") or (row.get("command_id") if row.get("steering") is True else None)
    if request:
        drawn["clientRequestId"] = request
    return drawn


def _audio_attachments(row: dict) -> list[dict] | None:
    raw = row.get("audio_attachments")
    if not isinstance(raw, list) or not raw:
        return None
    from openprogram.state.audio_attachments import sanitize_audio_attachments
    projected = sanitize_audio_attachments(raw)
    return projected or None


def _comparison(compare: Any) -> dict | None:
    """Which comparison a message belongs to; its first message names the columns
    and the one taken over (``runtime/conversation/comparison.py``)."""
    if not isinstance(compare, dict) or not isinstance(compare.get("id"), str):
        return None
    columns = compare.get("columns")
    return _present({
        "id": compare["id"], "taken": compare.get("taken"),
        "columns": [_present({"model": entry.get("model"), "effort": entry.get("effort")})
                    for entry in columns if isinstance(entry, dict)] if isinstance(columns, list) else None,
    })


def _runtime_child(row: dict, row_id: str, timestamp: Any, called_by: str, running: bool) -> dict:
    return _present({
        "id": row_id, "role": "assistant", "content": row.get("content") or "",
        "function": row.get("function") or None, "display": "runtime",
        "status": stored_row_status("running" if running else row.get("status"), row.get("type")),
        "rawType": row.get("type"), "timestamp": timestamp, "contextTree": _truthy(row.get("context_tree")),
        "usage": row.get("usage"), "toolCallId": row.get("tool_call_id") or None,
        "calledBy": called_by, "agentId": row.get("agent_id") or None,
        "rowKind": "function_run",
    })


def _assistant_row(row: dict, row_id: str, timestamp: Any, running: bool) -> dict:
    stored = row.get("blocks") or [{"type": "tool", **call} for call in row.get("tool_calls") or [] if isinstance(call, dict)]
    blocks, tools, thinking = project_blocks(row_id, stored)
    failed = row.get("status") == "error" or row.get("type") == "error"
    detail = row.get("error_detail")
    error_detail = detail if detail is not None else (row.get("content") if failed else None)
    if failed and (not detail or row.get("content") == detail):
        from openprogram.state.messages.reply_text import reply_text
        content = reply_text(blocks)
    else:
        content = row.get("content") or ""
    said = headline_fields({**row, "error_detail": error_detail}) if failed else {}
    return _present({
        "id": row_id, "role": "assistant", "content": content, "errorDetail": error_detail,
        "errorHeadline": said.get("error_headline"), "errorHeadlineZh": said.get("error_headline_zh"),
        "errorReason": row.get("error_reason"), "errorRetryable": row.get("error_retryable"),
        "errorRetryAfterS": row.get("error_retry_after_s"),
        # Which limit or refusal it was (``errors.failure_cause``): the chat's
        # spent-quota card reads the provider, limit and reset from it.
        "errorCause": row.get("error_cause") if failed and isinstance(row.get("error_cause"), dict) else None,
        # The provider's credentials that took over before the reply started.
        "credentialNotices": _notices(row.get("credential_notices")),
        "modelRef": _model_ref(row),
        # Why Auto chose it, and the models that failed before it answered.
        "autoChoice": _choice(row.get("auto_choice")),
        "modelSwitch": _tried(row.get("model_switch")),
        "streamSeq": _number(row.get("stream_seq")),
        "thinking": thinking, "tools": tools or None, "blocks": blocks or None,
        "function": row.get("function") or None,
        "display": "runtime" if row.get("display") == "runtime" else None,
        "status": stored_row_status("running" if running else row.get("status"), row.get("type")),
        "rawType": row.get("type"), "goalVerification": row.get("goal_verification"), "timestamp": timestamp,
        # When the reply ended, however it ended: a task block that was
        # stopped or cut off counts its time up to here.
        "finishedAt": _number(row.get("finished_at")),
        "contextTree": _truthy(row.get("context_tree")), "usage": row.get("usage"), "turnFiles": row.get("turn_files"),
        "reverted": bool(_truthy(row.get("reverted"))), "attempts": row.get("attempts"),
        "current_attempt": row.get("current_attempt"), "attach": attach_with_call(row),
        "calledBy": _string(row.get("predecessor")), "agentId": row.get("agent_id") or None,
        **_report_fields(row),
        **_live_control(row),
        **_sibling_fields(row),
    })


#: What a drawn reply has besides its own stored fields: its blocks and what is made of them, and what the rows
#: around it add.
AROUND_FIELDS = frozenset({
    "content", "thinking", "tools", "blocks", "siblingIndex", "siblingTotal", "prevSiblingId", "nextSiblingId",
    "goalVerification", "attach", "rowKind", "coveredBy",
})


def reply_fields(row: dict) -> dict:
    """The fields a reply's own stored row decides, for one whose blocks are not read."""
    from openprogram.state.store.session.reading.parts import fact_of

    drawn = _assistant_row({**row, "stream_seq": fact_of(row, "stream_seq") or None}, row["id"],
                           row.get("timestamp") or row.get("created_at"), False)
    return {name: value for name, value in drawn.items() if name not in AROUND_FIELDS}


def _model_ref(row: dict) -> str | None:
    """``provider/model`` of the model that wrote a reply; None on a row that names neither."""
    provider, model = row.get("provider"), row.get("model")
    return f"{provider}/{model}" if isinstance(provider, str) and provider and isinstance(model, str) and model else None


def _stored_json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _choice(value: Any) -> dict | None:
    value = _stored_json(value)
    if not isinstance(value, dict) or not value.get("why"):
        return None
    return {"tier": str(value.get("tier") or ""), "why": str(value["why"])}


def _tried(value: Any) -> list[dict] | None:
    value = _stored_json(value)
    kept = [{"model": str(item["model"]), "reason": str(item.get("reason") or "")}
            for item in (value if isinstance(value, list) else []) if isinstance(item, dict) and item.get("model")]
    return kept or None


def _notices(value: Any) -> list[dict] | None:
    """Stored credential switches, each ``{to, from, cause?}``; None when there are none."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, list):
        return None
    kept = [{k: str(n[k]) for k in ("to", "from", "cause") if n.get(k) is not None}
            for n in value if isinstance(n, dict) and n.get("to")]
    return kept or None


def _report_fields(row: dict) -> dict:
    """An always-on report posted as a message: the chat labels it by these."""
    if not row.get("always_on_report"):
        return {}
    return {"reportId": row.get("always_on_report"), "reportKind": _string(row.get("kind")),
            "reportSource": _string(row.get("report_source")), "reportTitle": _string(row.get("report_title"))}


def _live_control(row: dict) -> dict:
    """What Live Control wrote on a message (``live_control/history.py``): its session, and on a checked reply what the
    screen showed, with the ``picture`` it was judged by."""
    mark = row.get("live_control")
    if not isinstance(mark, dict):
        return {}
    picture = next((record.get("path") for record in row.get("media") or () if mark.get("verdict")), None)
    return {"live_control": _present({**mark, "picture": picture})}


def _system_row(row: dict, row_id: str, timestamp: Any) -> dict:
    return _present({
        "id": row_id, "role": "system", "content": row.get("content") or "",
        "status": "error" if row.get("status") == "error" else "done",
        "timestamp": timestamp,
        "kind": row.get("kind") if row.get("kind") in _SYSTEM_EVENT_KINDS else None,
        "slot": row.get("slot") if row.get("slot") in ("card", "event") else None,
        "summarisedCount": _number(row.get("summarised_count")),
        "tokensBefore": _number(row.get("tokens_before")), "tokensAfter": _number(row.get("tokens_after")),
    })


def _move_top_level_cards(out: list[dict]) -> None:
    """A card anchored on a row that is no reply draws straight after that row."""
    i = 0
    while i < len(out):
        card = out[i]
        if card["role"] == "assistant" and card.get("function") == "attach" and card.get("calledBy"):
            anchor = next((at for at, row in enumerate(out) if row["id"] == card["calledBy"]), -1)
            if anchor >= 0 and anchor != i - 1:
                if anchor < i:
                    del out[i]
                    out.insert(anchor + 1, card)
                else:
                    out.insert(anchor + 1, card)
                    del out[i]
                    i -= 1
        i += 1


def _is_agent_steering(user: dict | None, raw_user: dict | None, block_text: str, db: Any) -> bool:
    if user and user.get("origin") == "agent_delivery":
        return True
    if raw_user and raw_user.get("origin") in ("agent", "agent_delivery"):
        return True
    address = receipt_address(block_text)
    return bool(address and _sender_exists(db, address))


def _stamp_steering(out: list[dict], raw_by_id: dict[str, dict], db: Any = None) -> None:
    """A steer stays its own row; the reply it steered draws it at its boundary."""
    by_id = {row["id"]: row for row in out}
    for reply in out:
        if reply["role"] != "assistant":
            continue
        marked: set[str] = set()
        for block in reply.get("blocks") or []:
            if block.get("type") != "steering":
                continue
            message_id = block.get("message_id")
            if message_id:
                marked.add(message_id)
            user = by_id.get(message_id) if message_id else None
            if user and user.get("steering"):
                user["steeringReplyId"] = reply["id"]
            raw_user = raw_by_id.get(message_id) if message_id else None
            block_text = str(block.get("text") or (user or {}).get("content") or "")
            if block.get("origin") in ("agent", "agent_delivery") or _is_agent_steering(user, raw_user, block_text, db):
                block["origin"] = "agent_delivery"
        legacy: list[dict] = []
        predecessor = raw_by_id.get(reply["id"], {}).get("predecessor")
        visited: set = set()
        while predecessor and predecessor not in visited:
            visited.add(predecessor)
            user = by_id.get(predecessor)
            if not user or not user.get("steering"):
                break
            user["steeringReplyId"] = reply["id"]
            if user["id"] not in marked:
                raw_user = raw_by_id.get(user["id"])
                block_text = str(user.get("content") or "")
                legacy.insert(0, _present({
                    "type": "steering",
                    "message_id": user["id"],
                    "text": user["content"],
                    "timestamp": user.get("timestamp"),
                    "origin": "agent_delivery" if _is_agent_steering(user, raw_user, block_text, db) else None,
                }))
            predecessor = user.get("calledBy")
        if legacy:
            held = reply.get("blocks") or ([{"index": 0, "type": "text", "text": reply["content"]}] if reply["content"] else [])
            if is_open_status(reply.get("status")):
                # A running reply writes its own block for the steer a moment
                # after the steer is stored. Until then it stands at the end,
                # where that block will be: in front it would move every block
                # the page already holds by position.
                after = held[-1]["index"] + 1 if held else 0
                for at, block in enumerate(legacy):
                    block["index"] = after + at
                reply["blocks"] = [*held, *legacy]
                continue
            for at, block in enumerate(legacy):
                block["index"] = at - len(legacy)
            reply["blocks"] = [*legacy, *held]


def _prompt_of(by_id: dict, reply: dict) -> dict | None:
    prompt_id = reply.get("calledBy")
    if prompt_id is None and reply["id"].endswith("_reply"):
        prompt_id = reply["id"][: -len("_reply")]
    return by_id.get(prompt_id) if prompt_id else None


def _stamp_continuations(out: list[dict]) -> None:
    """A reply a restart cut off is drawn by the reply that continues it."""
    by_id = {row["id"]: row for row in out}
    for reply in out:
        if reply["role"] != "assistant" or not reply.get("calledBy"):
            continue
        prompt = by_id.get(reply["calledBy"])
        cut = by_id.get(prompt["calledBy"]) if prompt and prompt.get("trigger") == "restart" and prompt.get("calledBy") else None
        if cut and cut["role"] == "assistant":
            cut["continuedBy"] = reply["id"]
    for reply in out:
        if reply["role"] != "assistant":
            continue
        cut_ids: list[str] = []
        seen = {reply["id"]}
        prompt = _prompt_of(by_id, reply)
        while prompt and prompt.get("trigger") == "restart" and prompt.get("calledBy") and prompt["calledBy"] not in seen:
            cut = by_id.get(prompt["calledBy"])
            if not cut or cut["role"] != "assistant":
                break
            seen.add(cut["id"])
            cut_ids.insert(0, cut["id"])
            prompt = _prompt_of(by_id, cut)
        if cut_ids:
            reply["continues"] = cut_ids


def _row_kind(row: dict, by_id: dict, session_id: str | None, spawn_labels: dict) -> str:
    """One value per branch of the transcript's dispatch."""
    role = row["role"]
    if role == "system":
        if row.get("kind") == "compaction" and row.get("slot") == "card":
            return "compaction_card"
        return "system_event" if row.get("kind") in _SYSTEM_EVENT_KINDS else "system_text"
    if role == "assistant" and row.get("function") == "attach":
        return "external_reference" if is_reference_card(row.get("attach"), session_id) else "sub_agent_step"
    if role == "user" and row.get("source") == "job_followup" and row.get("notice"):
        return "agent_notice"
    if role == "user" and row.get("display") != "runtime" and not row.get("spawnedFrom") and row.get("origin") == "agent_delivery":
        return "received_message"
    if role == "user" and row.get("spawnedFrom"):
        return "spawned_root"
    if row.get("display") == "runtime":
        return "silent" if role == "user" else "function_run"
    if role == "user":
        return "user"
    called_by = row.get("calledBy")
    parent_label = ((by_id.get(called_by) or {}).get("spawnedFrom") or {}).get("label") or spawn_labels.get(called_by)
    return "silent" if row.get("goalVerification") or parent_label in _GOAL_SPAWN_LABELS else "assistant"


def _unreadable_notice(row: dict) -> dict:
    """The line drawn where damaged log lines left messages out."""
    return {
        "id": f"{row['id']}_unreadable", "role": "system", "status": "done", "rowKind": "system_event",
        "kind": "unreadable", "content": "Part of this conversation could not be read",
    }


def _no_id_key(row: dict, position: int) -> str:
    """A key for a row an old store wrote with no id, the same wherever it is read."""
    return f"hist_{row.get('role') or 'row'}_{row.get('timestamp') or row.get('created_at') or 0}_{position}"


def project_rows(
    rows: list[dict],
    *,
    session_id: str | None = None,
    covered_by: dict[str, str] | None = None,
    spawn_labels: dict[str, str] | None = None,
    db: Any = None,
) -> list[dict]:
    """One turn's stored rows, shaped as the chat draws them."""
    trees = _CallTrees(rows)
    raw_by_id = {row["id"]: row for row in rows if row.get("id")}
    out: list[dict] = []
    replies: dict[str, dict] = {}
    for position, row in enumerate(rows):
        if row.get("id") and row["id"] in trees.folded:
            continue
        placeholder = row.get("type") == "status" and row.get("display") == "runtime"
        running = placeholder and row.get("status") == "running"
        if row.get("type") == "status" and not placeholder:
            continue
        row_id = row.get("id") or _no_id_key(row, position)
        timestamp = row.get("timestamp") or row.get("created_at")
        role = row.get("role")
        if role == "user":
            out.append(_user_row(row, row_id, timestamp, db))
            continue
        if placeholder and role == "assistant":
            caller = row.get("caller")
            called_by = caller if isinstance(caller, str) and caller and caller != "ROOT" else None
            parent = replies.get(called_by) if called_by else None
            if parent:
                parent.setdefault("runtimeChildren", []).append(_runtime_child(row, row_id, timestamp, called_by, running))
                continue
        if role == "assistant":
            reply = _assistant_row(row, row_id, timestamp, running)
            if row.get("function") == "attach" and reply.get("calledBy"):
                parent = replies.get(reply["calledBy"])
                if parent:
                    reply["rowKind"] = "external_reference" if is_reference_card(reply.get("attach"), session_id) else "sub_agent_step"
                    parent.setdefault("attachCards", []).append(reply)
                    continue
            roots = [kid for kid in trees.kids.get(row_id, []) if kid.get("role") == "tool" and kid.get("function")]
            if roots:
                reply["callRoots"] = [trees.node(kid) for kid in roots]
            out.append(reply)
            replies[row_id] = reply
            continue
        if role == "tool" and row.get("function"):
            content = row.get("content")
            out.append(_present({
                "id": row_id, "role": "assistant",
                "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, separators=(",", ":"), default=str),
                "function": row.get("function") or None, "display": "runtime",
                "status": stored_row_status(row.get("status"), row.get("type")),
                "rawType": row.get("type"), "timestamp": timestamp, "contextTree": _truthy(row.get("context_tree")),
                "agentId": row.get("agent_id") or None, **_sibling_fields(row),
            }))
            continue
        out.append(_system_row(row, row_id, timestamp))
    _move_top_level_cards(out)
    _stamp_steering(out, raw_by_id, db)
    _stamp_continuations(out)
    by_id = {row["id"]: row for row in out}
    for row in out:
        row["rowKind"] = _row_kind(row, by_id, session_id, spawn_labels or {})
        if covered_by and row["id"] in covered_by:
            row["coveredBy"] = covered_by[row["id"]]
        if row["role"] == "assistant":
            if row.get("blocks"):
                assign_block_ids(row["blocks"])
            assign_block_owners(row, session_id)
    if any(row.get("unreadable_before") for row in rows):
        out = [drawn for row in out for drawn in (
            [_unreadable_notice(row), row] if raw_by_id.get(row["id"], {}).get("unreadable_before") else [row])]
    return out
