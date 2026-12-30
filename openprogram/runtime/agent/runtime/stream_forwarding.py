"""Stream event capture, live forwarding, and DAG projection for runtime calls."""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import time
from typing import Any

_log = logging.getLogger(__name__)


def _session_directory():
    """The folder of the session this code records in, where the media of its results are kept."""
    from openprogram.runtime.context.session_dag.render import resolve_session_directory
    from openprogram.state.store import _store

    store = _store.get()
    return resolve_session_directory(store, getattr(store, "session_id", None))


@dataclass
class _StreamCapture:
    """Blocks and counters the stream subscriber accumulates during one call."""

    thinking_buffer: dict = field(default_factory=lambda: {"text": ""})
    tool_index: dict = field(default_factory=dict)
    hidden_tool_occurrences: set = field(default_factory=set)
    iteration_count: dict = field(default_factory=lambda: {"value": 0})


class _StreamForwarder:
    """Relay provider/tool stream events to ``runtime.on_stream`` and persist blocks."""

    def __init__(
        self,
        runtime: Any,
        model_call_budget: dict | None,
        *,
        hidden_tools: frozenset[str] = frozenset(),
    ) -> None:
        from openprogram.runtime.agent.loop.streaming import ToolPreparingTracker

        self.runtime = runtime
        self.model_call_budget = model_call_budget
        self.stream_start = time.time()
        runtime.last_blocks = []
        self.capture = _StreamCapture()
        self.thinking_buf = self.capture.thinking_buffer
        self.tool_index = self.capture.tool_index
        self.hidden_tool_occurrences = self.capture.hidden_tool_occurrences
        self.agent_iteration_count = self.capture.iteration_count
        self._preparing = ToolPreparingTracker(hidden_tools=hidden_tools)

    def _emit_ephemeral(self, event: dict[str, Any] | None, cb: Any) -> None:
        """Emit an ephemeral UI-only stream event without DAG projection or SQLite writes."""
        if event is None or not cb:
            return
        cb({**event, "elapsed": self._elapsed()})

    def _elapsed(self) -> str:
        return f"{time.time() - self.stream_start:.1f}"

    def _store_update(self, node_id: str, **fields: Any) -> None:
        if not node_id:
            return
        try:
            from openprogram.state.store import _store

            store = _store.get()
            if store is not None:
                store.update(node_id, **fields)
        except Exception:
            # Event callback inside the agent loop: a failed write must not stop it.
            _log.warning("node %s not updated", node_id, exc_info=True)

    def _mark_provider_executed(self, node_id: str) -> None:
        # History rendering skips these: the provider's own block in
        # the reply carries the search, not a local ToolCall.
        self._store_update(node_id, metadata={"provider_executed": True})

    def _set_node_input(self, node_id: str, arguments: Any) -> None:
        self._store_update(node_id, input=arguments)

    def _call_stream(self):
        try:
            return getattr(self.runtime._exec_state(), "call_stream", None)
        except Exception:
            return None

    def _project(self, event_dict: dict) -> None:
        st = self._call_stream()
        if st is None:
            return
        try:
            from openprogram.runtime.agent.runtime.execution_stream.adapter import (
                project_provider_event,
            )

            project_provider_event(st, event_dict)
        except Exception:
            # Projection feeds the live view only; the turn continues without it.
            _log.warning("provider event not projected to call stream", exc_info=True)

    def _forward_server_tool(self, inner: Any, inner_type: str, cb: Any) -> None:
        """Project a provider-executed search as a tool step."""
        from openprogram.runtime.agent.runtime import provider_search as ps

        block = ps.server_tool_block_at(inner)
        if block is None:
            return
        call_id = str(ps._get(block, "id") or "")
        if not call_id:
            return
        tool_name = ps.server_tool_name(block)
        input_str = ps.server_tool_input(block)
        arguments = {"query": ps.server_tool_query(block)}
        parent_node_id = getattr(self.runtime, "_active_llm_node_id", None) or ""
        entry = self.tool_index.get(call_id)
        if entry is None:
            ref_node_id = self.runtime._ensure_nested_tool_node(
                parent_node_id=parent_node_id,
                tool_call_id=call_id,
                occurrence_id=call_id,
                tool_name=tool_name,
                arguments=arguments,
                expose="full",
            )
            self._mark_provider_executed(ref_node_id)
            entry = {
                "type": "tool",
                "tool_call_id": call_id,
                "occurrence_id": call_id,
                "tool": tool_name,
                "input": input_str,
                "expose": "full",
                "provider_executed": True,
                "result": "",
                "is_error": False,
                "ref_node_id": ref_node_id,
                "group_id": "",
                "elapsed": self._elapsed(),
            }
            self.tool_index[call_id] = entry
            tool_ev = {
                "type": "tool_use",
                "tool_call_id": call_id,
                "occurrence_id": call_id,
                "tool": tool_name,
                "input": input_str,
                "expose": "full",
                "provider_executed": True,
                "node_id": ref_node_id,
                "ref_node_id": ref_node_id,
                "group_id": "",
                "elapsed": self._elapsed(),
            }
            self._project(tool_ev)
            if cb:
                cb(tool_ev)
        if inner_type != "servertool_end":
            return
        ref_node_id = entry.get("ref_node_id") or ""
        if ps.server_tool_query(block) and entry.get("input") != input_str:
            # The query of a provider search often arrives at its end.
            entry["input"] = input_str
            self._set_node_input(ref_node_id, arguments)
        result_str = ps.server_tool_result(block)
        is_error = ps.server_tool_failed(block)
        outcome = "failed" if is_error else "completed"
        entry["result"] = result_str
        entry["is_error"] = is_error
        entry["elapsed_end"] = self._elapsed()
        self.runtime._finish_nested_tool_node(
            parent_node_id=parent_node_id,
            tool_call_id=call_id,
            occurrence_id=call_id,
            node_id=ref_node_id,
            result=result_str,
            is_error=is_error,
            outcome=outcome,
        )
        result_ev = {
            "type": "tool_result",
            "tool_call_id": call_id,
            "occurrence_id": call_id,
            "tool": tool_name,
            "input": entry["input"],
            "result": result_str,
            "expose": "full",
            "provider_executed": True,
            "is_error": is_error,
            "outcome": outcome,
            "node_id": ref_node_id,
            "ref_node_id": ref_node_id,
            "group_id": "",
            "elapsed": self._elapsed(),
        }
        self._project(result_ev)
        if cb:
            cb(result_ev)

    def _on_turn_end(self, ev: Any, cb: Any = None) -> None:
        self._emit_ephemeral(self._preparing.clear(), cb)
        self.agent_iteration_count["value"] += 1
        tool_results = getattr(ev, "tool_results", None) or []
        st = self._call_stream()
        if st is not None and not tool_results:
            try:
                st.finish_attempt(status="completed", validation="pending")
            except Exception:
                _log.warning("stream attempt not finished", exc_info=True)

    def _on_structured_output_event(self, inner: Any, inner_type: str, cb: Any) -> None:
        forward_structured_event = True
        if inner_type == "structured_output_retry":
            self._emit_ephemeral(self._preparing.clear(), cb)
            if self.model_call_budget is not None:
                deadline = self.model_call_budget["deadline"]
                forward_structured_event = not (
                    deadline is not None and time.monotonic() >= deadline
                )
                if forward_structured_event:
                    from openprogram.host.cancellation import (
                        Cancelled as _CE,
                        check_cancelled,
                    )

                    try:
                        check_cancelled()
                    except _CE:
                        forward_structured_event = False
            if self.model_call_budget is not None and forward_structured_event:
                self.model_call_budget["validation_repairs_used"] += 1
            self.thinking_buf["text"] = ""
            # Preserve completed tool receipts across response-only repairs.
            self.runtime.last_blocks.extend(dict(block) for block in self.tool_index.values())
            self.tool_index.clear()
            self.hidden_tool_occurrences.clear()
        if forward_structured_event:
            dumped = inner.model_dump(exclude_none=True)
            self._project(dumped)
            if cb:
                cb(dumped)

    def _on_message_update(self, ev: Any, cb: Any) -> None:
        inner = getattr(ev, "assistant_message_event", None)
        inner_type = getattr(inner, "type", None)
        if inner_type == "text_delta":
            event: dict[str, Any] = {
                "type": "text",
                "text": getattr(inner, "delta", "") or "",
                "elapsed": self._elapsed(),
            }
            output_attempt = getattr(inner, "output_attempt", None)
            if output_attempt is not None:
                event["output_attempt"] = output_attempt
            self._project(event)
            if cb:
                cb(event)
        elif inner_type in ("toolcall_start", "toolcall_delta", "toolcall_end"):
            self._emit_ephemeral(self._preparing.on_message_update(inner), cb)
        elif inner_type in ("structured_output_retry", "structured_output_end"):
            self._on_structured_output_event(inner, inner_type, cb)
        elif inner_type == "retry" and getattr(inner, "restart", False):
            self.thinking_buf["text"] = ""
            self._emit_ephemeral(self._preparing.clear(), cb)
            try:
                from openprogram.runtime.agent.runtime.execution_stream.adapter import (
                    note_transport_retry,
                )

                note_transport_retry(self.runtime._exec_state(), reason="transport_retry")
            except Exception:
                _log.debug("stream re-send not noted on call stream", exc_info=True)
        elif inner_type == "done":
            self._emit_ephemeral(self._preparing.on_message_update(inner), cb)
            self._project({"type": "done"})
            if cb and getattr(inner.message, "structured_output_mode", None):
                cb({"type": "done"})
        elif inner_type == "error":
            self._emit_ephemeral(self._preparing.clear(), cb)
        elif inner_type in ("servertool_start", "servertool_end"):
            self._forward_server_tool(inner, inner_type, cb)
        elif inner_type == "text_end":
            from openprogram.runtime.agent.runtime.provider_search import text_end_citations

            citations = text_end_citations(inner)
            if citations and cb:
                cb({
                    "type": "text_end",
                    "content_index": getattr(inner, "content_index", None),
                    "citations": citations,
                    "elapsed": self._elapsed(),
                })
        elif inner_type == "thinking_delta":
            delta = getattr(inner, "delta", "") or ""
            self.thinking_buf["text"] += delta
            think_ev = {
                "type": "thinking",
                "text": delta,
                "elapsed": self._elapsed(),
            }
            self._project(think_ev)
            if cb:
                cb(think_ev)

    def _on_tool_execution_start(self, ev: Any, cb: Any) -> None:
        call_id = getattr(ev, "tool_call_id", "") or ""
        was_preparing = self._preparing.on_tool_execution_start(call_id)
        occurrence_id = getattr(ev, "occurrence_id", None) or call_id
        tool_name = getattr(ev, "tool_name", "?") or "?"
        raw_args = getattr(ev, "args", "") or ""
        input_str = str(raw_args)
        group_id = getattr(ev, "group_id", None) or ""
        expose = getattr(ev, "expose", None) or "full"
        # Hidden tools have no user-visible execution row.
        if expose == "hidden":
            self.hidden_tool_occurrences.add(occurrence_id)
            if was_preparing and call_id:
                self._emit_ephemeral(
                    {
                        "type": "tool_preparing",
                        "tool_call_id": call_id,
                        "tool": "",
                        "phase": "clear",
                    },
                    cb,
                )
            return
        parent_node_id = getattr(self.runtime, "_active_llm_node_id", None) or ""
        ref_node_id = self.runtime._ensure_nested_tool_node(
            parent_node_id=parent_node_id,
            tool_call_id=call_id,
            occurrence_id=occurrence_id,
            tool_name=tool_name,
            arguments=raw_args,
            expose=expose,
        )
        self.tool_index[occurrence_id] = {
            "type": "tool",
            "tool_call_id": call_id,
            "occurrence_id": occurrence_id,
            "tool": tool_name,
            "input": "" if expose == "hidden" else input_str,
            "expose": expose,
            "result": "",
            "is_error": False,
            "ref_node_id": ref_node_id,
            "group_id": group_id,
            "elapsed": self._elapsed(),
        }
        tool_ev = {
            "type": "tool_use",
            "tool_call_id": call_id,
            "occurrence_id": occurrence_id,
            "tool": tool_name,
            "input": "" if expose == "hidden" else input_str,
            "expose": expose,
            "node_id": ref_node_id,
            "ref_node_id": ref_node_id,
            "group_id": group_id,
            "elapsed": self._elapsed(),
        }
        self._project(tool_ev)
        if cb:
            cb(tool_ev)

    def _on_tool_execution_end(self, ev: Any, cb: Any) -> None:
        from openprogram.runtime.tool_calls.record import to_keep

        result = getattr(ev, "result", "")
        result_str, media = to_keep(result, _session_directory)
        call_id = getattr(ev, "tool_call_id", "") or ""
        occurrence_id = getattr(ev, "occurrence_id", None) or call_id
        if occurrence_id in self.hidden_tool_occurrences:
            self.hidden_tool_occurrences.discard(occurrence_id)
            return
        is_error = bool(getattr(ev, "is_error", False))
        block = self.tool_index.get(occurrence_id)
        event_expose = (block or {}).get("expose") or getattr(ev, "expose", None) or "full"
        if event_expose == "hidden":
            return
        if block is not None:
            block["result"] = "" if event_expose == "hidden" else result_str
            block["is_error"] = is_error
            block["elapsed_end"] = self._elapsed()
        parent_node_id = getattr(self.runtime, "_active_llm_node_id", None) or ""
        ref_node_id = (block or {}).get("ref_node_id", "")
        if not ref_node_id:
            ref_node_id = self.runtime._ensure_nested_tool_node(
                parent_node_id=parent_node_id,
                tool_call_id=call_id,
                occurrence_id=occurrence_id,
                tool_name=getattr(ev, "tool_name", "?") or "?",
                arguments=None,
                expose=event_expose,
            )
        from openprogram.models.providers.shared.tool_loads import durable_details

        self.runtime._finish_nested_tool_node(
            parent_node_id=parent_node_id,
            tool_call_id=call_id,
            occurrence_id=occurrence_id,
            node_id=ref_node_id,
            result="" if event_expose == "hidden" else result_str,
            is_error=is_error,
            outcome=getattr(ev, "outcome", None),
            details=durable_details(getattr(result, "details", None)),
            media=media,
        )
        group_id = (block or {}).get("group_id", "")
        result_ev = {
            "type": "tool_result",
            "tool_call_id": call_id,
            "occurrence_id": occurrence_id,
            "tool": getattr(ev, "tool_name", "?") or "?",
            "result": "" if event_expose == "hidden" else result_str,
            "expose": event_expose,
            "is_error": is_error,
            "outcome": getattr(ev, "outcome", None),
            "node_id": ref_node_id,
            "ref_node_id": ref_node_id,
            "group_id": group_id,
            "elapsed": self._elapsed(),
        }
        self._project(result_ev)
        if cb:
            cb(result_ev)

    def _resolve_callback(self):
        from .shared import _current_on_stream

        runtime_cb = self.runtime.on_stream
        call_cb = _current_on_stream.get(None)
        if runtime_cb is None:
            return call_cb
        if call_cb is None or call_cb is runtime_cb:
            return runtime_cb

        def _dispatch(event: dict) -> None:
            try:
                runtime_cb(event)
            except Exception:
                _log.warning("runtime on_stream callback failed", exc_info=True)
            try:
                call_cb(event)
            except Exception:
                _log.warning("call on_stream callback failed", exc_info=True)

        return _dispatch

    def forward(self, ev: Any) -> None:
        cb = self._resolve_callback()
        t = getattr(ev, "type", None)
        try:
            if t == "turn_end":
                self._on_turn_end(ev, cb)
            elif t == "agent_end":
                self._emit_ephemeral(self._preparing.clear(), cb)
            elif t == "message_end":
                self._emit_ephemeral(
                    self._preparing.on_message_end(getattr(ev, "message", None)),
                    cb,
                )
            elif t == "tool_preparing":
                self._emit_ephemeral(self._preparing.on_tool_preparing_event(ev), cb)
            elif t == "message_update":
                self._on_message_update(ev, cb)
            elif t == "tool_execution_start":
                self._on_tool_execution_start(ev, cb)
            elif t == "tool_execution_end":
                self._on_tool_execution_end(ev, cb)
        except Exception:
            # Subscriber callback: a forwarding failure must not break the agent loop.
            _log.warning("agent event not forwarded", exc_info=True)


def subscribe_stream_forwarding(runtime: Any, session: Any, model_call_budget: dict | None):
    """Subscribe to ``session.agent`` events: relay live updates and accumulate blocks."""
    agent_tools = getattr(getattr(getattr(session, "agent", None), "state", None), "tools", None) or ()
    hidden_tools = frozenset(
        tool.name for tool in agent_tools
        if getattr(tool, "_dag_expose", None) == "hidden" and getattr(tool, "name", None)
    )
    forwarder = _StreamForwarder(runtime, model_call_budget, hidden_tools=hidden_tools)
    unsub = session.agent.subscribe(forwarder.forward)
    return unsub, forwarder.capture


__all__ = ["_StreamCapture", "_StreamForwarder", "subscribe_stream_forwarding"]
