"""One message answered by several models beside each other, and one reply taken over.

A comparison has two to four columns, each a model with its thinking effort.
Every column is an ordinary turn on a branch of its own: the first runs on the
branch the message was sent to, each of the others on a new branch that starts
at the same place with the same message. So stopping, usage, a restart and a
reopened conversation work as for any turn, and the replies that are not taken
over stay as branches.

The first column's message is the comparison's identity and holds its columns
(``metadata.compare``: ``id``, ``tools``, ``columns`` and ``taken``, the place
of the column the person chose to go on from); the messages of the others hold
only ``id`` and ``tools``.

The columns have no tools, or only tools that read: the same command run by
four models at once would change the same files four times.

This module reads and checks a comparison, says what it may cost and tells
what became of its columns. Who admits and runs the turns is the surface
(``interfaces/server/websocket_actions/compare.py``, ``interfaces/cli``).
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from openprogram.host._platform.language import Both

_log = logging.getLogger(__name__)

MIN_COLUMNS = 2
MAX_COLUMNS = 4

TOOLS_OFF = "none"
TOOLS_READ = "read_only"
TOOL_CHOICES = (TOOLS_OFF, TOOLS_READ)

MODELS_SETTING = "compare.models"
TOOLS_SETTING = "compare.tools"

#: The reply an estimate counts with, and the tokens of a first message's
#: instructions when nothing was sent yet that says how many there are.
REPLY_TOKENS = 1_000
FIRST_PROMPT_TOKENS = 3_000

#: Reads that are not in ``permissions.tool_profiles.READ_ONLY_TOOLS`` because they reach the network.
_WEB_READS = ("web_search", "web_fetch")


DUPLICATE = Both("A model with the same thinking effort is named twice.", "同一个模型以相同的思考强度出现了两次。")


class ComparisonError(ValueError):
    """Why a comparison cannot start; ``code`` is the refusal's ``compare_*`` code."""

    def __init__(self, code: str, message: Both) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Column:
    #: ``provider/model``.
    model: str
    effort: Optional[str] = None

    @property
    def label(self) -> str:
        """What the column's branch is called."""
        name = self.model.partition("/")[2]
        found = _model(self.model)
        name = getattr(found, "name", None) or name
        return f"{name} · {self.effort}" if self.effort else name


@dataclass(frozen=True)
class Comparison:
    columns: tuple[Column, ...]
    tools: str = TOOLS_OFF


def _model(ref: str) -> Any:
    from openprogram.models.providers.catalog.enabled_models import use_model_in_process
    from openprogram.models.providers.catalog.models import get_model

    provider, _, model_id = ref.partition("/")
    if not provider or not model_id:
        return None
    try:
        return get_model(provider, model_id) if use_model_in_process(provider, model_id) else None
    except Exception:  # noqa: BLE001 - an unreadable catalogue entry is a model not usable here
        _log.debug("model %s not read", ref, exc_info=True)
        return None


def _column(raw: Any) -> Column:
    if isinstance(raw, str):
        raw = {"model": raw}
    ref = raw.get("model") if isinstance(raw, Mapping) else None
    provider, slash, model_id = ref.strip().partition("/") if isinstance(ref, str) else ("", "", "")
    if not slash or not provider or not model_id:
        raise ComparisonError("compare_invalid", Both("Each model is named as provider/model.",
                                                      "每个模型的格式是“服务商/模型”。"))
    from openprogram.models.auto_ref import is_auto_provider
    from openprogram.runtime.harness_link import is_harness_provider

    ref = f"{provider}/{model_id}"
    if is_auto_provider(provider):
        raise ComparisonError("compare_auto", Both("Auto chooses a model by itself. Name the models to compare.",
                                                   "Auto 会自行选择模型。请指定要比较的模型。"))
    if is_harness_provider(provider):
        raise ComparisonError(
            "compare_outside_agent",
            Both(f"{ref} runs in an outside agent, which works with its own tools. Choose models of a provider.",
                 f"{ref} 在第三方 Agent 中运行，使用它自己的工具。请选择服务商的模型。"))
    model = _model(ref)
    if model is None:
        raise ComparisonError("compare_unknown_model", Both(f"{ref} is not available.", f"{ref} 不可用。"))
    # A column says its effort: a turn without one would take the conversation's.
    levels = list(getattr(model, "thinking_levels", None) or ())
    effort = raw.get("effort") or (getattr(model, "default_thinking_level", None) if levels else None)
    if effort is not None:
        if effort not in levels:
            offered = ", ".join(levels) if levels else "none"
            raise ComparisonError(
                "compare_effort", Both(f"{ref} has no thinking effort {effort!r}. It offers: {offered}.",
                                       f"{ref} 没有思考强度 {effort!r}。可用：{offered if levels else '无'}。"))
    return Column(ref, effort)


_NO_MODELS = Both("A comparison names its models.", "请指定要比较的模型。")


def read_columns(raw: Any, *, least: int = MIN_COLUMNS, most: int = MAX_COLUMNS) -> tuple[Column, ...]:
    """The columns a client names, checked; :class:`ComparisonError` says what is wrong."""
    if not isinstance(raw, (list, tuple)):
        raise ComparisonError("compare_invalid", _NO_MODELS)
    if not least <= len(raw) <= most:
        raise ComparisonError("compare_count", Both(f"A comparison takes {MIN_COLUMNS} to {MAX_COLUMNS} models.",
                                                    f"一次比较需要 {MIN_COLUMNS} 到 {MAX_COLUMNS} 个模型。"))
    columns = tuple(_column(item) for item in raw)
    if len(set(columns)) != len(columns):
        raise ComparisonError("compare_duplicate", DUPLICATE)
    return columns


def read_comparison(raw: Any, *, pictures: bool = False) -> Optional[Comparison]:
    """The ``compare`` field of a message, or None for a message without one.
    ``pictures`` says that the message has some: each model has to read them."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ComparisonError("compare_invalid", _NO_MODELS)
    tools = raw.get("tools") or tools_setting()
    if tools not in TOOL_CHOICES:
        raise ComparisonError("compare_invalid", Both(f"Tools are one of: {', '.join(TOOL_CHOICES)}.",
                                                      f"工具可用的值：{', '.join(TOOL_CHOICES)}。"))
    columns = read_columns(raw.get("columns"))
    if pictures:
        blind = next((column for column in columns if not _reads_pictures(_model(column.model))), None)
        if blind is not None:
            raise ComparisonError("compare_pictures", Both(
                f"{blind.label} reads no pictures. Choose another model for this message.",
                f"{blind.label} 不能读取图片。请为这条消息选择其他模型。"))
    return Comparison(columns, tools)


def _reads_pictures(model: Any) -> bool:
    """True as well for a model that is no longer listed: nothing is known of it."""
    return model is None or "image" in (getattr(model, "input", None) or ())


def tools_setting() -> str:
    from openprogram.state.settings import setting_value

    return str(setting_value(TOOLS_SETTING) or TOOLS_OFF)


def remember(comparison: Comparison) -> None:
    """Offer these columns first the next time."""
    from openprogram.state.settings import set_setting, setting_value

    columns = [as_json(column) for column in comparison.columns]
    try:
        if setting_value(MODELS_SETTING) != columns:
            set_setting(MODELS_SETTING, columns)
    except (OSError, ValueError):
        _log.warning("the compared models were not remembered", exc_info=True)


def as_json(column: Column) -> dict[str, Any]:
    return {"model": column.model, **({"effort": column.effort} if column.effort else {})}


def tools_override(tools: str, agent_id: Optional[str] = None) -> dict[str, Any]:
    """The tools of a column's turn, as a turn's ``tools_override``.

    ``read_only`` keeps to the reading tools the Agent has; an Agent without
    tools has none here either.
    """
    if tools != TOOLS_READ:
        return {"mode": "none", "web_search": False, "web": False}
    from openprogram.runtime.agent_registry.manager import DEFAULT_AGENT_ID, get
    from openprogram.runtime.permissions.tool_profiles import READ_ONLY_TOOLS

    spec = get(agent_id or DEFAULT_AGENT_ID)
    policy = getattr(spec, "tools", None)
    policy = policy if isinstance(policy, Mapping) else {}
    if policy.get("mode") == "none":
        return {"mode": "none", "web_search": False, "web": False}
    return {"mode": "selected", "allowed": sorted({*READ_ONLY_TOOLS, *_WEB_READS}),
            "disabled": list(policy.get("disabled") or [])}


# ── what is on the messages ────────────────────────────────────────────


def first_message_fields(message_id: str, comparison: Comparison) -> dict[str, Any]:
    """``compare`` of the message of the first column."""
    columns = [as_json(column) for column in comparison.columns]
    columns[0]["msg_id"] = message_id
    return {"id": message_id, "tools": comparison.tools, "columns": columns}


def comparison_of(db: Any, session_id: str, message_id: str) -> Optional[tuple[str, dict[str, Any]]]:
    """``(id, compare)`` of the comparison a message belongs to, from its
    first column's message; None when there is none or that message is gone."""
    node = db.get_node(session_id, message_id)
    own = (getattr(node, "metadata", None) or {}).get("compare") if node is not None else None
    if not isinstance(own, dict) or not own.get("id"):
        return None
    if own["id"] != message_id:
        node = db.get_node(session_id, own["id"])
        own = (getattr(node, "metadata", None) or {}).get("compare") if node is not None else None
        if not isinstance(own, dict):
            return None
    return (own["id"], own) if isinstance(own.get("columns"), list) else None


#: How far back :func:`last_comparison` looks.
_LOOK_BACK = 200


def last_comparison(db: Any, session_id: str) -> Optional[str]:
    """The message of the newest comparison on the branch shown, within its last messages."""
    at = (db.get_session(session_id) or {}).get("head_id")
    for _ in range(_LOOK_BACK):
        node = db.get_node(session_id, at) if at and at != "ROOT" else None
        if node is None:
            return None
        if isinstance((node.metadata or {}).get("compare"), dict):
            return node.id
        at = node.predecessor
    return None


def change_column(db: Any, session_id: str, comparison_id: str, index: int, fields: Mapping[str, Any]) -> bool:
    """Write ``fields`` onto one column's entry; None removes a field. ``index``
    past the last column adds one. A column that is asked again is no longer
    the one taken over."""
    def change(node: Any) -> Optional[dict[str, Any]]:
        compare = dict((node.metadata or {}).get("compare") or {})
        columns = [dict(entry) for entry in compare.get("columns") or []]
        if index == len(columns):
            columns.append({})
        elif not 0 <= index < len(columns):
            return None
        columns[index].update(fields)
        columns[index] = {key: value for key, value in columns[index].items() if value is not None}
        if "msg_id" in fields and compare.get("taken") == index:
            compare.pop("taken")
        return {"metadata": {"compare": {**compare, "columns": columns}}}

    return db.merge_node(session_id, comparison_id, change)


def mark_taken(db: Any, session_id: str, comparison_id: str, index: int) -> None:
    """The person chose this column's reply to go on from."""
    def change(node: Any) -> Optional[dict[str, Any]]:
        compare = (node.metadata or {}).get("compare")
        return {"metadata": {"compare": {**compare, "taken": index}}} if isinstance(compare, dict) else None

    db.merge_node(session_id, comparison_id, change)


# ── the columns whose turns are being started ──────────────────────────


class Starting:
    """The columns this process is about to start, so that nobody reads them
    as models that were never asked. True once a stop named the column."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._columns: dict[tuple[str, str], dict[int, bool]] = {}

    def begin(self, session_id: str, comparison_id: str, *indexes: int) -> bool:
        """False, and nothing noted, when one of them is being started already."""
        with self._lock:
            held = self._columns.setdefault((session_id, comparison_id), {})
            if any(index in held for index in indexes):
                return False
            held.update(dict.fromkeys(indexes, False))
            return True

    def end(self, session_id: str, comparison_id: str, *indexes: int) -> bool:
        """The turns began, or could not. Whether a stop named one of them meanwhile."""
        with self._lock:
            held = self._columns.get((session_id, comparison_id), {})
            stopped = any([held.pop(index, False) for index in indexes])
            if not held:
                self._columns.pop((session_id, comparison_id), None)
            return stopped

    def stop(self, session_id: str, comparison_id: str, index: int) -> bool:
        with self._lock:
            held = self._columns.get((session_id, comparison_id), {})
            if index not in held:
                return False
            held[index] = True
            return True

    def of(self, session_id: str, comparison_id: str) -> dict[int, bool]:
        with self._lock:
            return dict(self._columns.get((session_id, comparison_id), {}))


starting = Starting()


# ── what became of the columns ─────────────────────────────────────────

#: How a reply's stored status is told of a column.
_REPLY_STATUS = {"error": "failed", "cancelled": "stopped", "interrupted": "interrupted"}
_EXECUTION_STATUS = {"completed": "done", "cancelled": "stopped", "failed": "failed",
                     "interrupted": "interrupted", "reconciliation_required": "interrupted",
                     "paused": "interrupted"}


def state(db: Any, session_id: str, message_id: str, *, texts: bool = False,
          starting_too: bool = True) -> Optional[dict[str, Any]]:
    """The comparison a message belongs to, as its clients show it.

    ``columns`` in their order, each with its ``model`` and ``effort``,
    ``msg_id``, ``reply_id``, ``branch_id``, ``status`` (``running``,
    ``done``, ``failed``, ``stopped``, ``interrupted``, ``not_started`` or
    ``gone`` for a reply that was deleted or stayed in the conversation this
    one was copied from),
    ``started_at``, ``finished_at``, ``tokens``, ``cost_usd`` (None while no
    price is known), ``included`` for a plan's model, ``selected`` for the
    column the conversation shows now, and with ``texts`` the reply so far.
    A ``failed`` one says why in ``error`` and ``error_zh``.
    ``taken`` is the place of the column taken over. A column about to start
    is ``running``; without ``starting_too`` it is what it was before. Reads
    only the messages and runs of these columns.
    """
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.projections.run_reads import StoredRunReads

    found = comparison_of(db, session_id, message_id)
    if found is None:
        return None
    comparison_id, compare = found
    entries = [entry for entry in compare["columns"] if isinstance(entry, dict)]
    # The runs first: a run that has ended has its reply settled, so the rows read after it are final.
    begins = starting.of(session_id, comparison_id) if starting_too else {}
    store = default_store()
    runs = StoredRunReads(store, session_id)
    answers = {entry["msg_id"]: _runs_of(store, runs, f"{entry['msg_id']}_reply") for entry in entries if entry.get("msg_id")}
    ids = [id for msg_id, column_runs in answers.items()
           for id in (msg_id, f"{msg_id}_reply", *(run.assistant_message_id for run in column_runs[1:]))]
    rows = {row["id"]: row for row in db.transcript_rows(session_id, ids, texts=texts)}
    session = db.get_session(session_id) or {}
    asked = rows.get(comparison_id) or {}
    pictures = any(isinstance(item, dict) for item in asked.get("media") or [])
    return {
        "id": comparison_id, "tools": compare.get("tools") or TOOLS_OFF, "pictures": pictures,
        "taken": compare.get("taken"),
        "columns": [_starting_column(entry) if index in begins else
                    _column_state(db, session_id, session, entry, rows, answers, texts)
                    for index, entry in enumerate(entries)],
    }


def _runs_of(store: Any, runs: Any, reply_id: str) -> list[Any]:
    """The run that wrote a reply, then each one a Worker restart continued it as."""
    from openprogram.runtime.execution.projections.execution_tree import continuation_ids

    found = [run] if (run := runs.answered_by(reply_id)) is not None else []
    while found and found[-1].record.status.value == "interrupted":
        later = next((run for id in reversed(continuation_ids(store, found[-1].record))
                      if (run := runs.execution(id)) is not None and run.assistant_message_id), None)
        if later is None:
            break
        found.append(later)
    return found


def _described(entry: dict) -> dict[str, Any]:
    from openprogram.models.listing.provider_status import is_subscription

    ref = str(entry.get("model") or "")
    model = _model(ref)
    return {
        "model": ref, "name": getattr(model, "name", None) or ref.partition("/")[2],
        "effort": entry.get("effort"), "included": is_subscription(ref.partition("/")[0]),
        "reads_pictures": _reads_pictures(model),
    }


def _starting_column(entry: dict) -> dict[str, Any]:
    return {**_described(entry), "msg_id": None, "status": "running"}


def _column_state(db: Any, session_id: str, session: dict, entry: dict, rows: dict, answers: dict,
                  texts: bool) -> dict[str, Any]:
    from openprogram.state.messages.failure_text import words_of

    msg_id = entry.get("msg_id")
    message = rows.get(msg_id) if msg_id else None
    said: dict[str, Any] = {**_described(entry), "msg_id": msg_id,
                            "status": "gone" if msg_id else "stopped" if entry.get("stopped") else "not_started"}
    if entry.get("error"):
        said["error"] = entry["error"]
        if entry.get("error_zh"):
            said["error_zh"] = entry["error_zh"]
    if message is None:
        return said
    first_reply = f"{msg_id}_reply"
    if first_reply not in rows and not answers.get(msg_id):
        # A copied conversation gives a reply an id of its own.
        copied = next((row for row in db.transcript_children(session_id, msg_id, texts=texts) if row.get("role") == "assistant"), None)
        if copied is not None:
            first_reply = copied["id"]
            rows = {**rows, first_reply: copied}
    replies = [first_reply, *(run.assistant_message_id for run in answers.get(msg_id, [])[1:])]
    reply = rows.get(replies[-1])
    own = entry.get("branch_id")
    if own not in (session.get("branch_refs") or {}):    # its record was replaced, or it never had one
        own = db.branch_holding(session_id, first_reply if first_reply in rows else msg_id)
    said["branch_id"] = own
    said["selected"] = own is not None and own == session.get("active_branch_id")
    runs = answers.get(msg_id, [])
    record = runs[-1].record if runs else None
    said.update(reply_id=replies[-1], started_at=message.get("timestamp"),
                finished_at=(reply or {}).get("finished_at"))
    if record is not None:
        said.update(execution_id=record.execution_id, status_version=record.status_version)
        said.update(_usage([run.record.execution_id for run in runs]))
    status = getattr(getattr(record, "status", None), "value", None)
    if status is not None and (status not in _EXECUTION_STATUS or _goes_on(record)):
        said["status"] = "running"
    elif status == "cancelled":    # its reply is settled a moment after it
        said["status"] = "stopped"
    elif reply is not None and str(reply.get("status")) in _REPLY_STATUS:
        said["status"] = _REPLY_STATUS[str(reply["status"])]
    elif status is not None or reply is not None:
        said["status"] = _EXECUTION_STATUS.get(status, "done")
    if said["status"] == "failed":
        said["error"], said["error_zh"] = words_of({**(reply or {}), "status": "failed"}, "")
        if (reply or {}).get("error_reason"):
            said["error_reason"] = reply["error_reason"]
    if texts and reply is not None and said["status"] != "failed":
        said["text"] = "\n\n".join(text for id in replies if (text := str((rows.get(id) or {}).get("content") or "").strip()))
    return said


def _goes_on(record: Any) -> bool:
    """The run waits for an answer of the person, or a restart cut it off and
    has still to decide whether it continues."""
    if record.status.value not in ("interrupted", "reconciliation_required", "paused"):
        return False
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.branch_holder import WAITING_PAUSE_REASONS
    from openprogram.runtime.execution.recovery.restart import undecided

    return (record.status.value == "paused" and record.reason_code in WAITING_PAUSE_REASONS
            or undecided(default_store(), record))


def _usage(execution_ids: list[str]) -> dict[str, Any]:
    from openprogram.models.usage.ledger import default_ledger

    try:
        total = default_ledger().query(execution_ids=execution_ids)[0]
    except Exception:  # noqa: BLE001 - the replies are shown without their cost
        _log.debug("usage of %s not read", execution_ids, exc_info=True)
        return {}
    if not total.events:
        return {}
    return {"tokens": {"input": total.input_tokens + total.cache_read_tokens + total.cache_write_tokens,
                       "output": total.output_tokens},
            "cost_usd": total.cost_total if total.cost_known else None}


# ── before it is sent ──────────────────────────────────────────────────


def options(session_id: Optional[str] = None, agent_id: Optional[str] = None, *, named: Any = ()) -> dict[str, Any]:
    """What a person chooses from: the enabled chat models with their price,
    the columns offered first, the tools of the next comparison and how many
    tokens of conversation each model reads. ``stored`` says whether the
    conversation named exists. The models of ``named`` columns are there as
    well, enabled or not; :class:`ComparisonError` for one that cannot answer."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.models.listing.listing import list_enabled_models
    from openprogram.models.listing.model_kinds import kind_of, serves_of
    from openprogram.models.listing.provider_status import is_subscription
    from openprogram.models.listing.provider_views import picker_states
    from openprogram.models.providers.catalog.local import is_local_provider
    from openprogram.models.providers.catalog.models import get_model

    listed = [row for row in list_enabled_models() if not kind_of(row) and not serves_of(row["id"])]
    states = picker_states([row["provider"] for row in listed])

    def described(provider: str, model_id: str, name: str, label: str, vision: bool, window: int, levels: list, default: Any,
                  ready: bool) -> dict[str, Any]:
        found = get_model(provider, model_id)
        price = found.cost if found is not None else None
        local = is_local_provider(provider)
        return {
            "model": f"{provider}/{model_id}", "name": name, "provider": provider, "provider_label": label,
            "vision": vision, "context_window": window, "thinking_levels": levels, "default_effort": default,
            "price_in": 0.0 if local else getattr(price, "input", None),
            "price_out": 0.0 if local else getattr(price, "output", None),
            "included": is_subscription(provider), "ready": ready,
        }

    models = [described(row["provider"], row["id"], row.get("name") or row["id"], row.get("provider_label") or row["provider"],
                        bool(row.get("vision")), row.get("context_window") or 0, row.get("thinking_levels") or [],
                        row.get("default_thinking_level"),
                        (states.get(row["provider"]) or {}).get("state") in ("ready", "unknown", None)) for row in listed]
    for column in [_column(item) for item in list(named)[:MAX_COLUMNS]]:
        if all(row["model"] != column.model for row in models):
            provider, _, model_id = column.model.partition("/")
            model = _model(column.model)
            models.append(described(provider, model_id, getattr(model, "name", None) or model_id, provider, _reads_pictures(model),
                                    getattr(model, "context_window", None) or 0, list(getattr(model, "thinking_levels", None) or ()),
                                    getattr(model, "default_thinking_level", None), True))
    current = _current(session_id, agent_id)
    return {
        "models": models, "tools": tools_setting(), "reply_tokens": REPLY_TOKENS,
        "context_tokens": _context_tokens(session_id) or FIRST_PROMPT_TOKENS,
        "columns": default_columns(models, current),
        "stored": bool(session_id and default_db().get_session(session_id)),
    }


def _current(session_id: Optional[str], agent_id: Optional[str]) -> Optional[Column]:
    """The model the conversation runs on now, with its effort."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.session_settings.session_model import (
        new_session_chat_model, read_session_chat_model,
    )

    row = (default_db().get_session(session_id) or {}) if session_id else {}
    provider, model = read_session_chat_model(session_id) if row else (None, None)
    if not (provider and model):
        provider, model = new_session_chat_model(agent_id or row.get("agent_id"))
    return Column(f"{provider}/{model}", row.get("thinking_effort") or None) if provider and model else None


def _context_tokens(session_id: Optional[str]) -> int:
    from openprogram.runtime.context.session_database import default_db

    row = (default_db().get_session(session_id) or {}) if session_id else {}
    ref = (row.get("branch_refs") or {}).get(row.get("active_branch_id")) or {}
    return int(ref.get("last_prompt_tokens") or row.get("last_prompt_tokens") or 0)


def default_columns(models: list[dict[str, Any]], current: Optional[Column]) -> list[dict[str, Any]]:
    """The columns of the last comparison that can still answer; else the
    conversation's model and another one, of another provider when there is
    one; with a single model, two of its thinking efforts."""
    from openprogram.state.settings import setting_value

    known = {row["model"]: row for row in models}

    def offered(ref: Any, effort: Any) -> Optional[dict[str, Any]]:
        row = known.get(ref)
        if row is None:
            return None
        return as_json(Column(ref, effort if effort in row["thinking_levels"] else None))

    kept = [column for entry in setting_value(MODELS_SETTING) or [] if isinstance(entry, dict)
            if (column := offered(entry.get("model"), entry.get("effort")))]
    if len(kept) >= MIN_COLUMNS:
        return kept[:MAX_COLUMNS]
    first = (offered(current.model, current.effort) if current else None) or (
        as_json(Column(models[0]["model"])) if models else None)
    if first is None:
        return []
    own = known[first["model"]]
    others = [row for row in models if row["model"] != own["model"]]
    others.sort(key=lambda row: (not row["ready"], row["provider"] == own["provider"]))
    if others:
        return [first, as_json(Column(others[0]["model"]))]
    levels = [level for level in own["thinking_levels"] if level != first.get("effort")]
    return [first, as_json(Column(own["model"], levels[-1]))] if levels else [first]


def estimate(models: list[dict[str, Any]], columns: list[dict[str, Any]], prompt_tokens: int) -> dict[str, Any]:
    """About what a comparison costs: ``usd`` for the columns charged per
    token with a known price, and which are ``included`` in a plan or have
    an ``unknown`` price."""
    known = {row["model"]: row for row in models}
    usd, included, unknown = 0.0, 0, 0
    for column in columns:
        row = known.get(column.get("model")) or {}
        if row.get("included"):
            included += 1
        elif row.get("price_in") is None or row.get("price_out") is None:
            unknown += 1
        else:
            usd += (prompt_tokens * row["price_in"] + REPLY_TOKENS * row["price_out"]) / 1_000_000
    return {"usd": usd, "included": included, "unknown": unknown}


# ── a column's turn ────────────────────────────────────────────────────


def _also_sent(session_id: str, comparison_id: str) -> dict[str, Any]:
    """What the first column's turn was given beside the message, so that every
    model is asked the same: the speed tier, an application's note and the form
    of the answer. From its stored input, so asking again later gives it too."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.projections.run_reads import StoredRunReads

    store = default_store()
    run = StoredRunReads(store, session_id).answered_by(f"{comparison_id}_reply")
    asked = ((store.get_agent_turn_input(run.record.execution_id) or {}).get("request") or {}) if run is not None else {}
    return {key: asked[key] for key in ("service_tier", "application_note", "response_format") if asked.get(key) is not None}


def column_request(db: Any, session_id: str, first: Mapping[str, Any], *, column: Column, tools: str,
                   message_id: str, parent_branch_id: Optional[str], authority: Mapping[str, Any],
                   source: str = "web", **fields: Any) -> tuple[Any, Callable[[], None], str]:
    """``(turn request, write_message, branch id)`` of a column on a new branch.

    ``first`` is the stored message of the first column: the new one says the
    same, with the same pictures, after the same message. ``write_message``
    stores it with its branch and is run by the turn's admission.
    """
    from openprogram.runtime.conversation.session_settings.session_config import load_session_run_config
    from openprogram.runtime.conversation.turn_admission.turn_input import build_turn_request
    from openprogram.state.store.session.branch_config import branch_identity, config_for_branch
    from openprogram.state.store.session.files.media import attachments_from_records
    from openprogram.state.store.session.nodes import Call, ROLE_USER
    import time

    row = db.get_session(session_id) or {}
    config = config_for_branch(row, parent_branch_id)
    before = first.get("predecessor") or "ROOT"
    branch_id = branch_identity(session_id, message_id)
    mark = {"id": first["id"]}
    if first.get("media") and not _reads_pictures(_model(column.model)):
        raise ComparisonError("compare_pictures", Both(f"{column.label} reads no pictures, and the message has some.",
                                                       f"{column.label} 不能读取图片，而这条消息中有图片。"))
    pictures = attachments_from_records(first.get("media"), db._session_dir(session_id)) or None  # noqa: SLF001
    request = build_turn_request(
        session_id, str(first.get("model_input") or first.get("content") or ""),
        agent_id=config.get("agent_id") or row.get("agent_id"), source=source, msg_id=message_id,
        authority=authority, permission={"permission_mode": None},
        run_config=("additional_working_dirs",), run_cfg=load_session_run_config(session_id),
        user_already_persisted=True, attachments=pictures,
        branch_id=branch_id, branch_from=before, advance_head=False, side_branch=True,
        model_override=column.model, thinking_effort=column.effort,
        tools_override=tools_override(tools, config.get("agent_id") or row.get("agent_id")),
        # The message is remembered once, from the first column.
        memory_policy_override={"mode": "read_only"},
        compare=mark, **_also_sent(session_id, first["id"]), **fields,
    )
    # What the person said and showed, and nothing of the turn it began.
    said = {key: first[key] for key in ("model_input", "media", "text_elements", "recording", "origin", "display",
                                        "attachments") if first.get(key) is not None}
    provider, _, model_id = column.model.partition("/")

    def write_message() -> None:
        db.append_on_new_branch(
            session_id,
            Call(id=message_id, role=ROLE_USER, output=first.get("content") or "", caller="ROOT",
                 predecessor=before, created_at=time.time(),
                 metadata={**said, **dict(authority), "source": source, "compare": {**mark, "tools": tools}}),
            branch_id=branch_id, parent_branch_id=parent_branch_id,
            changes={"provider_override": provider, "model_override": model_id, "thinking_effort": column.effort,
                     "harness": None, "harness_agent": None, "harness_return": None},
            # A name of its own, so no model is asked for one.
            label={"name": column.label[:80], "name_locked": True},
        )

    return request, write_message, branch_id


__all__ = [
    "Column", "Comparison", "ComparisonError", "MAX_COLUMNS", "MIN_COLUMNS", "MODELS_SETTING", "REPLY_TOKENS",
    "TOOLS_OFF", "TOOLS_READ", "TOOLS_SETTING", "TOOL_CHOICES", "as_json", "change_column", "column_request",
    "comparison_of", "default_columns", "estimate", "first_message_fields", "last_comparison", "mark_taken", "options",
    "read_columns", "read_comparison", "remember", "starting", "state", "tools_override",
]
