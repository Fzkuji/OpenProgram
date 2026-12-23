"""Resuming an Agent turn from its journal.

This module holds the runtime contract snapshot taken from live tools and the
turn request, and the continuation that turns a journal position back into
provider messages for a fresh attempt.
"""
from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field
from types import CodeType
from typing import Any, Mapping, TYPE_CHECKING

_log = logging.getLogger(__name__)

from openprogram.models.providers.types import (
    AssistantMessage, TextContent, ToolResultMessage, UserMessage,
)
from openprogram.runtime.execution.agent_journal import (
    INTERRUPTED_TOOL_TEXT, JournalState, interrupted_outcome, load_journal,
)
from openprogram.runtime.execution.admission_input.runtime_contract import (
    RUNTIME_CONTRACT_VERSION,
    RuntimeContractError,
    contract_sha256,
    json_safe as _json_safe,
    validate_runtime_contract,
)

if TYPE_CHECKING:
    from openprogram.runtime.execution.recovery.checkpoints import CheckpointManifest
    from openprogram.runtime.execution.store import ExecutionStore
    from openprogram.runtime.agent.turns.request import TurnRequest


def _code_material(value: Any) -> bytes:
    """What a code object does, in bytes that depend on nothing else.

    ``marshal.dumps`` is not that: it marks objects shared by reference only
    when something else holds them too, so the same function hashes
    differently as the process runs, and sets come out in hash-seed order.
    A continuation compared those bytes and refused tools that had not
    changed. Source location (file name, line numbers) is left out as well;
    moving a function does not change what it does.
    """
    if isinstance(value, CodeType):
        parts = [
            b"code", value.co_code,
            *(str(getattr(value, name)).encode() for name in (
                "co_argcount", "co_posonlyargcount", "co_kwonlyargcount",
                "co_flags", "co_names", "co_varnames", "co_freevars", "co_cellvars",
            )),
            *(_code_material(item) for item in value.co_consts),
        ]
    elif isinstance(value, (tuple, list)):
        parts = [type(value).__name__.encode(), *(_code_material(item) for item in value)]
    elif isinstance(value, (frozenset, set)):
        parts = [b"set", *sorted(_code_material(item) for item in value)]
    else:
        parts = [type(value).__name__.encode(), repr(value).encode("utf-8", "surrogatepass")]
    return b"".join(hashlib.sha256(part).digest() for part in parts)


def _callable_descriptor(value: Any) -> dict[str, str] | None:
    if not callable(value):
        return None
    code = getattr(value, "__code__", None)
    module = getattr(value, "__module__", None)
    qualname = getattr(value, "__qualname__", None)
    if not isinstance(code, CodeType) or not isinstance(module, str) or not isinstance(qualname, str):
        return None
    return {
        "module": module,
        "qualname": qualname,
        "code_sha256": hashlib.sha256(_code_material(code)).hexdigest(),
    }


def _implementation_descriptor(tool: Any) -> dict[str, Any] | None:
    declared = getattr(tool, "_runtime_implementation", None)
    if isinstance(declared, Mapping):
        value = _json_safe(declared)
        return value if isinstance(value, dict) else None
    return _callable_descriptor(getattr(tool, "execute", None))


def runtime_contract_snapshot(
    *,
    model: Any,
    system_prompt: str,
    tools: list[Any] | tuple[Any, ...] | None,
    request: Any,
    structured_output: Any = None,
    toolset: Any = None,
) -> dict[str, Any]:
    """Build the immutable runtime contract used by continuation activation.

    A tool is named with two digests, not copied: a resume resolves the live
    tools again and only has to tell whether each is still the one the turn
    saw. ``declaration_sha256`` covers what the model and the permission
    check were given (description, parameters, cache control, permission,
    approval), ``implementation_sha256`` the code that runs. A digest is
    None for a tool that cannot be resumed against (no schema, no
    identifiable code), which ``validate_runtime_contract`` rejects.
    """
    permission = {
        "mode": getattr(request, "permission_mode", None),
        "rules": _json_safe(getattr(request, "permission_rules", None)),
    }
    tool_values: list[dict[str, Any]] = []
    for tool in tools or ():
        implementation = _implementation_descriptor(tool)
        approval = getattr(tool, "_requires_approval", None)
        description = getattr(tool, "description", None)
        parameters = _json_safe(getattr(tool, "parameters", None))
        declared = isinstance(description, str) and isinstance(parameters, Mapping)
        identified = isinstance(implementation, Mapping) and all(
            isinstance(implementation.get(key), str) and implementation.get(key)
            for key in ("module", "qualname", "code_sha256")
        )
        tool_values.append({
            "name": getattr(tool, "name", None),
            "declaration_sha256": contract_sha256({
                "description": description,
                "parameters": parameters,
                "cache_control": _json_safe(getattr(tool, "cache_control", None)),
                "permission": permission,
                "approval": {
                    "requires": (approval if isinstance(approval, bool) or approval is None
                                 else _callable_descriptor(approval)),
                    "accept_edits_safe": bool(getattr(tool, "_accept_edits_safe", False)),
                },
            }) if declared else None,
            "implementation_sha256": contract_sha256(implementation) if identified else None,
        })
    request_semantics = {
        key: _json_safe(getattr(request, key, None))
        for key in (
            "thinking_effort", "service_tier", "tools_override", "response_format",
            "structured_output", "structured_output_mode", "structured_output_attempt",
            "additional_working_dirs", "_execution_revision_id",
        )
    }
    from openprogram.runtime.conversation.session_settings.workdir import runtime_location_for
    request_semantics["execution_location"] = runtime_location_for(
        getattr(request, "session_id", ""),
    )
    model_value = _json_safe(model)
    if isinstance(model_value, dict) and "endpoint" not in model_value:
        model_value["endpoint"] = model_value.get("base_url")
    return {
        "contract_version": RUNTIME_CONTRACT_VERSION,
        "model": model_value,
        "system_prompt": system_prompt,
        "tools": tool_values,
        "structured_output": _json_safe(structured_output),
        "toolset": _json_safe(toolset),
        "request_semantics": request_semantics,
    }


def _interrupted_result(step: Any) -> ToolResultMessage:
    return ToolResultMessage(
        tool_call_id=step.tool_call_id, tool_name=step.tool_name,
        content=[TextContent(text=INTERRUPTED_TOOL_TEXT)], is_error=True,
        timestamp=int(time.time() * 1000),
    )


def _scope_journal_to_active_turn(
    session_id: str,
    pointer: Mapping[str, Any],
    state: JournalState,
    *,
    sessions: Any = None,
) -> tuple[JournalState, list[tuple[str, str]]]:
    """Isolate ``state`` to the checkpoint's active turn when an execution's
    journal spans multiple turns (``turn.stop`` hook continuations) and return
    the ordered ``(user_message_id, assistant_message_id)`` anchors of prior
    turns recorded in the same execution journal."""
    from openprogram.runtime.execution import agent_journal as _aj

    turn = state.turn if isinstance(state.turn, Mapping) else {}
    active_user_id = str(turn.get("user_message_id") or "")
    prior: list[tuple[str, str]] = []

    root_u = turn.get("root_user_message_id")
    if isinstance(root_u, str) and root_u and root_u != active_user_id:
        root_a = str(turn.get("root_assistant_message_id") or f"{root_u}_reply")
        prior.append((root_u, root_a))

    try:
        store = sessions if sessions is not None else _aj._sessions()
        records = _aj._records_for(session_id, pointer, store)
    except Exception:
        return state, prior

    decision_turns: list[tuple[int, str, str]] = []
    for idx, rec in enumerate(records):
        if rec.get("type") != _aj.DECISION:
            continue
        data = rec.get("data") or {}
        rec_turn = data.get("turn") if isinstance(data.get("turn"), Mapping) else {}
        u_id = str(rec_turn.get("user_message_id") or "")
        if not u_id:
            continue
        a_id = str(rec_turn.get("assistant_message_id") or f"{u_id}_reply")
        decision_turns.append((idx, u_id, a_id))
        if active_user_id and u_id != active_user_id and (u_id, a_id) not in prior:
            prior.append((u_id, a_id))

    if not active_user_id or not any(u_id != active_user_id for _, u_id, _ in decision_turns):
        return state, prior

    # Find the start of the active turn's contiguous suffix of decisions so
    # completed decisions/cards from earlier turns (already persisted in the
    # session DAG) are not re-folded into the repair turn's reply.
    first_active_decision_idx: int | None = None
    last_prior_decision_idx = -1
    for idx, u_id, _a_id in decision_turns:
        if u_id != active_user_id:
            last_prior_decision_idx = idx
            first_active_decision_idx = None
        elif first_active_decision_idx is None:
            first_active_decision_idx = idx

    if first_active_decision_idx is None:
        return state, prior

    # Skip trailing tool/steer records belonging to the last prior turn's decision.
    boundary_idx = last_prior_decision_idx + 1
    while boundary_idx < first_active_decision_idx:
        rec_type = records[boundary_idx].get("type")
        if rec_type in {_aj.TOOL_STARTED, _aj.TOOL_RESULT, _aj.TOOL_SUSPENDED}:
            boundary_idx += 1
            continue
        break

    latest_snapshot_rec = None
    for idx in range(boundary_idx - 1, -1, -1):
        if records[idx].get("type") == _aj.SNAPSHOT:
            latest_snapshot_rec = records[idx]
            break

    scoped = JournalState(execution_id=str(pointer.get("execution_id") or state.execution_id))
    if latest_snapshot_rec is not None:
        _aj.apply_journal_record(scoped, latest_snapshot_rec)
    for rec in records[boundary_idx:]:
        _aj.apply_journal_record(scoped, rec)
    scoped.position = state.position
    return scoped, prior


def _collect_dag_stop_hook_ancestors(
    session_id: str,
    target_user_id: str,
    target_assistant_id: str,
    *,
    sessions: Any = None,
) -> tuple[list[tuple[str, str]], str | None]:
    """Walk ``source='hook_continue'`` ancestors of ``target_user_id`` in SessionDB.

    Returns ``(ancestors, target_user_text)`` where ``ancestors`` lists verified
    ``(user_id, assistant_id)`` pairs that preceded this stop-hook continuation
    chain in the session DAG.
    """
    if not session_id or not target_user_id:
        return [], None
    try:
        if sessions is not None:
            db = sessions
        else:
            from openprogram.runtime.context.session_database import default_db
            db = default_db()
        from openprogram.state.store.session.session_node_writer import SessionNodeWriter, load_unfrozen
        nodes = load_unfrozen(SessionNodeWriter(db, session_id)).nodes
    except Exception:
        return [], None

    user_node = nodes.get(target_user_id)
    if user_node is None:
        return [], None
    meta = getattr(user_node, "metadata", None) or {}
    if meta.get("source") != "hook_continue":
        return [], None
    assistant_node = nodes.get(target_assistant_id) if target_assistant_id else None
    if target_assistant_id != f"{target_user_id}_reply" and (
        assistant_node is None or getattr(assistant_node, "predecessor", None) != target_user_id
    ):
        return [], None

    target_text = getattr(user_node, "output", None)
    ancestors: list[tuple[str, str]] = []
    cur_user = user_node
    for _ in range(64):
        pred_assistant_id = getattr(cur_user, "predecessor", None)
        if not isinstance(pred_assistant_id, str) or not pred_assistant_id or pred_assistant_id == "ROOT":
            break
        pred_assistant = nodes.get(pred_assistant_id)
        if pred_assistant is None:
            break
        pred_user_id = getattr(pred_assistant, "predecessor", None)
        if not isinstance(pred_user_id, str) or not pred_user_id or pred_user_id == "ROOT":
            break
        pred_user = nodes.get(pred_user_id)
        # If steering nodes sit between pred_user and pred_assistant, walk back to the user turn root.
        hops = 0
        while (
            pred_user is not None
            and ((getattr(pred_user, "metadata", None) or {}).get("steering"))
            and hops < 32
        ):
            nxt_id = getattr(pred_user, "predecessor", None)
            if not isinstance(nxt_id, str) or not nxt_id or nxt_id == "ROOT":
                break
            pred_user_id = nxt_id
            pred_user = nodes.get(pred_user_id)
            hops += 1
        if pred_user is None:
            break
        pair = (pred_user_id, pred_assistant_id)
        if pair not in ancestors:
            ancestors.append(pair)
        pred_meta = getattr(pred_user, "metadata", None) or {}
        if pred_meta.get("source") != "hook_continue":
            break
        cur_user = pred_user

    return ancestors, (target_text if isinstance(target_text, str) else None)


def _transition_request_for_stop_hook(
    request: Any,
    *,
    user_msg_id: str,
    user_text: str | None,
    source: str = "hook_continue",
) -> None:
    """Align ``request`` reconstructed from initial admission input with the
    persisted ``hook_continue`` turn being resumed."""
    request.user_msg_id = user_msg_id
    if isinstance(user_text, str) and user_text and hasattr(request, "user_text"):
        request.user_text = user_text
    if hasattr(request, "user_already_persisted"):
        request.user_already_persisted = True
    if hasattr(request, "history_override"):
        request.history_override = None
    if hasattr(request, "attachments"):
        request.attachments = None
    if hasattr(request, "spawn_caller"):
        request.spawn_caller = None
    try:
        from openprogram.runtime.agent.turns.request import INHERIT_PARENT
        if hasattr(request, "branch_from"):
            request.branch_from = INHERIT_PARENT
    except Exception:
        _log.debug("stop-hook branch_from transition skipped", exc_info=True)
    if getattr(request, "source", None) != source:
        try:
            from openprogram.runtime.permissions.identity import detached_from_window
            if hasattr(request, "detached"):
                request.detached = detached_from_window(request)
        except Exception:
            _log.debug("stop-hook detached transition skipped", exc_info=True)
        try:
            from openprogram.state.authority import runtime_authority
            for key, val in runtime_authority(request, source).items():
                if hasattr(request, key):
                    setattr(request, key, val)
        except Exception:
            _log.debug("stop-hook authority transition skipped", exc_info=True)
        if hasattr(request, "source"):
            request.source = source


@dataclass(frozen=True)
class AgentContinuation:
    """A fresh attempt's starting point, rebuilt from the turn's journal."""

    request: "TurnRequest"
    checkpoint: "CheckpointManifest"
    journal: JournalState
    pointer: Mapping[str, Any]
    user_message_id: str
    assistant_message_id: str
    assistant_message: AssistantMessage
    tool_results: tuple[ToolResultMessage, ...]
    resolved_snapshot: Mapping[str, Any]
    display: tuple[dict[str, Any], ...] = ()
    # A tool that started and never reported back, when it is not safe to
    # repeat: this result tells the model so. The first owner puts it in the
    # journal, and the turn puts it on record (``call_records``).
    interrupted_result: ToolResultMessage | None = None
    origin_anchors: tuple[tuple[str, str], ...] = ()
    execution_store: Any = field(default=None, repr=False, compare=False)

    def allows_admission_anchors(
        self,
        user_message_id: str | None,
        assistant_message_id: str | None,
    ) -> bool:
        """Whether ``(user_message_id, assistant_message_id)`` from immutable
        admission input is valid for this checkpoint (exact match or a verified
        earlier turn of a ``turn.stop`` hook continuation chain)."""
        if not user_message_id or not assistant_message_id:
            return False
        if (
            user_message_id == self.user_message_id
            and assistant_message_id == self.assistant_message_id
        ):
            return True
        if (user_message_id, assistant_message_id) in self.origin_anchors:
            return True
        dag_ancestors, _ = _collect_dag_stop_hook_ancestors(
            getattr(self.request, "session_id", ""),
            self.user_message_id,
            self.assistant_message_id,
        )
        return (user_message_id, assistant_message_id) in dag_ancestors

    @classmethod
    def from_checkpoint(
        cls, *, store: "ExecutionStore", checkpoint: "CheckpointManifest", request: "TurnRequest",
        sessions: Any = None,
    ) -> "AgentContinuation":
        pointer = checkpoint.state_refs.get("agent_journal")
        if not isinstance(pointer, Mapping):
            raise RuntimeContractError("checkpoint_schema_invalid", "checkpoint names no journal position")
        raw_state = load_journal(request.session_id, pointer, sessions=sessions)
        state, journal_prior_anchors = _scope_journal_to_active_turn(
            request.session_id, pointer, raw_state, sessions=sessions,
        )
        decision = state.last
        if decision is None:
            raise RuntimeContractError("checkpoint_schema_invalid", "journal has no model decision")
        turn = state.turn
        turn_user_id = str(turn.get("user_message_id") or "")
        turn_assistant_id = str(turn.get("assistant_message_id") or "")
        dag_ancestors, hook_user_text = _collect_dag_stop_hook_ancestors(
            request.session_id, turn_user_id, turn_assistant_id, sessions=sessions,
        )
        origin_anchors: list[tuple[str, str]] = list(journal_prior_anchors)
        for pair in dag_ancestors:
            if pair not in origin_anchors:
                origin_anchors.append(pair)

        is_hook_continuation = bool(
            origin_anchors or turn.get("continuation_source") == "hook_continue"
        )
        if request.user_msg_id and request.user_msg_id != turn_user_id:
            if not any(u_id == request.user_msg_id for u_id, _a_id in origin_anchors):
                raise RuntimeContractError(
                    "checkpoint_schema_invalid",
                    "continuation request has a different user anchor",
                )
            is_hook_continuation = True

        if is_hook_continuation:
            _transition_request_for_stop_hook(
                request,
                user_msg_id=turn_user_id,
                user_text=hook_user_text,
                source=str(turn.get("continuation_source") or "hook_continue"),
            )
        else:
            request.user_msg_id = turn["user_message_id"]
        snapshot = state.snapshot
        if (
            not isinstance(snapshot.get("model"), Mapping)
            or not isinstance(snapshot["model"].get("id"), str)
            or not snapshot["model"]["id"]
            # The prompt's text, or the hash of the prompt recorded on the
            # branch (``loop_runner.prompt_by_reference``).
            or not isinstance(snapshot.get("system_prompt", snapshot.get("system_prompt_sha256")), str)
            or not isinstance(snapshot.get("tools"), list)
        ):
            raise RuntimeContractError("checkpoint_schema_invalid", "resolved snapshot is invalid")
        validate_runtime_contract(snapshot, snapshot)
        try:
            assistant = AssistantMessage.model_validate(decision.message)
            results = [ToolResultMessage.model_validate(item) for item in state.tool_results()]
        except Exception as exc:
            raise RuntimeContractError("checkpoint_schema_invalid", "journal message is invalid") from exc
        interrupted, display = None, state.display_blocks()
        unfinished = state.interrupted_step()
        if unfinished is not None and interrupted_outcome(unfinished[1]) == "report":
            interrupted = _interrupted_result(unfinished[1])
            results.append(interrupted)
            for card in display:
                if card.get("tool_call_id") == interrupted.tool_call_id:
                    card.update(result=INTERRUPTED_TOOL_TEXT, is_error=True, outcome="interrupted")
        return cls(
            request=request, checkpoint=checkpoint, journal=state, pointer=dict(pointer),
            user_message_id=str(turn["user_message_id"]),
            assistant_message_id=str(turn["assistant_message_id"]),
            assistant_message=assistant, tool_results=tuple(results),
            resolved_snapshot=dict(snapshot),
            display=tuple(display),
            interrupted_result=interrupted,
            origin_anchors=tuple(origin_anchors),
            execution_store=store,
        )

    @property
    def phase(self) -> str:
        return "after_tool" if self.tool_results else "after_provider"

    @property
    def provider_action_id(self) -> str:
        return self.journal.last.action_id

    @property
    def next_tool_index(self) -> int:
        return len(self.tool_results)

    @property
    def repeat_failures(self) -> dict[str, int]:
        return dict(self.journal.repeat_failures)

    @property
    def failure_results(self) -> dict[str, dict[str, str]]:
        return dict(self.journal.failure_results)

    @property
    def loaded_deferred_tools(self) -> list[str]:
        return list(self.journal.loaded_deferred_tools)

    def prior_messages(self) -> list[Any]:
        """Everything this turn said before its current decision, in order."""
        messages: list[Any] = [_steer_message(item) for item in self.journal.steers_before]
        for decision in self.journal.decisions[:-1]:
            messages.append(AssistantMessage.model_validate(decision.message))
            for call in decision.tool_calls:
                step = decision.steps.get(str(call.get("id")))
                if step is not None and step.result is not None:
                    messages.append(ToolResultMessage.model_validate(step.result))
            messages.extend(_steer_message(item) for item in decision.steers_after)
        return messages

    def steer_messages(self) -> list[Any]:
        """Steering delivered after the current decision's tools."""
        return [_steer_message(item) for item in self.journal.last.steers_after]


def _steer_message(record: Mapping[str, Any]) -> UserMessage:
    return UserMessage.model_validate(record["message"])
