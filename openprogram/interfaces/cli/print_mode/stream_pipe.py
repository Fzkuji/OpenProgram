"""Bidirectional NDJSON headless pipe (``--print --input-format stream-json``).

Reads one JSON request envelope per line from stdin and emits paired
``stream-json`` NDJSON events on stdout across a persistent multi-turn
conversation in a single process.

Supported stdin envelopes:

* ``{"type": "user_message", "text": "..."}`` (alias ``"user"``) — run one
  turn on the persistent session and emit paired ``init`` / live events /
  stored events / ``result`` records (carrying ``turn_index`` and optional
  ``request_id``).
* ``{"type": "cancel"}`` — cancel the in-flight turn (if any) without exiting
  the pipe process, emitting ``cancel_ack``.
* ``{"type": "shutdown"}`` — finish the active turn (or cancel immediately
  when ``"force": true``), emit ``shutdown_ack``, and exit cleanly.

Malformed JSON, non-object envelopes, empty messages, or unknown types emit an
``input_error`` record and keep the pipe open for subsequent requests. EOF on
stdin drains all already-queued turns in order and exits cleanly (code 0).

With ``--standalone``, turns run strictly in-process without importing or
contacting any Worker/WebSocket transport. Without ``--standalone``, turns
route to the running Worker when one is available, and fall back in-process
otherwise.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import sys
import threading
from dataclasses import dataclass, field
from typing import Any, IO

from openprogram.host._platform.language import Both, said, tr
from openprogram.interfaces.cli.print_mode import print_events
from openprogram.interfaces.cli.print_mode import print_turn as _print_turn
from openprogram.interfaces.cli.print_mode.print_input import _FAST_MAX_USER_INPUT_CHARS

_log = logging.getLogger(__name__)

_VALID_EFFORTS = frozenset({
    "off", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent",
})
_VALID_PERMISSION_MODES = frozenset({"ask", "acceptEdits", "plan", "auto", "bypass"})


class PipeInputError(ValueError):
    """A malformed or invalid NDJSON request line on stdin."""

    def __init__(self, code: str, message: str, *, request_id: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.request_id = request_id


@dataclass(frozen=True)
class PipeEnvelope:
    """One parsed control or turn request from stdin."""

    kind: str  # "user_message" | "cancel" | "shutdown"
    text: str = ""
    request_id: str | None = None
    execution_id: str | None = None
    force: bool = False
    options: dict[str, Any] = field(default_factory=dict)


def _extract_message_text(obj: dict[str, Any]) -> str:
    """Extract user prompt text from ``user_message`` or Claude-style ``user`` envelopes."""
    for key in ("text", "prompt"):
        val = obj.get(key)
        if isinstance(val, str):
            return val
    raw_content = obj.get("content")
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        parts = [
            str(part.get("text") or "")
            for part in raw_content
            if isinstance(part, dict) and part.get("type") in (None, "text", "input_text")
        ]
        if parts:
            return "".join(parts)
    raw_msg = obj.get("message")
    if isinstance(raw_msg, str):
        return raw_msg
    if isinstance(raw_msg, dict):
        inner = raw_msg.get("content")
        if isinstance(inner, str):
            return inner
        if isinstance(inner, list):
            parts = [
                str(part.get("text") or "")
                for part in inner
                if isinstance(part, dict) and part.get("type") in (None, "text", "input_text")
            ]
            if parts:
                return "".join(parts)
        if isinstance(raw_msg.get("text"), str):
            return raw_msg["text"]
    return ""


def _validate_str_or_str_list(value: Any, *, field_name: str) -> str | list[str]:
    """Accept only ``str`` or ``list[str]`` (rejecting ints, dicts, booleans, etc.)."""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise ValueError(f"{field_name} must be a string or list of strings")


def _parse_turn_options(obj: dict[str, Any], *, request_id: str | None) -> dict[str, Any]:
    """Validate optional per-turn overrides inside a ``user_message`` envelope."""
    opts: dict[str, Any] = {}
    try:
        if obj.get("model") is not None:
            if not isinstance(obj["model"], str):
                raise ValueError("model must be a string in PROVIDER/MODEL_ID format")
            prov, mid = _print_turn.parse_model(obj["model"])
            opts["model"] = f"{prov}/{mid}"
        if obj.get("effort") is not None:
            if not isinstance(obj["effort"], str):
                raise ValueError("effort must be a string")
            eff = obj["effort"].strip().lower()
            if eff not in _VALID_EFFORTS:
                raise ValueError(f"unsupported effort {obj['effort']!r}")
            opts["effort"] = eff
        if obj.get("permission_mode") is not None:
            if not isinstance(obj["permission_mode"], str):
                raise ValueError("permission_mode must be a string")
            pm = obj["permission_mode"].strip()
            if pm not in _VALID_PERMISSION_MODES:
                raise ValueError(f"unsupported permission_mode {pm!r}")
            opts["permission_mode"] = pm
        if obj.get("no_web") is not None:
            if not isinstance(obj["no_web"], bool):
                raise ValueError("no_web must be a boolean")
            opts["no_web"] = obj["no_web"]
        if obj.get("max_turns") is not None:
            opts["max_turns"] = _print_turn.validate_max_turns(obj["max_turns"])
        if obj.get("max_budget_usd") is not None:
            opts["max_budget_usd"] = _print_turn.validate_max_budget_usd(obj["max_budget_usd"])
        if obj.get("fallback_models") is not None:
            raw_fb = _validate_str_or_str_list(obj["fallback_models"], field_name="fallback_models")
            opts["fallback_models"] = _print_turn.parse_fallback_models(raw_fb)
        if obj.get("allowed_tools") is not None:
            raw_allow = _validate_str_or_str_list(obj["allowed_tools"], field_name="allowed_tools")
            opts["allowed_tools"] = _print_turn.parse_tool_list(raw_allow, flag="allowed_tools")
        if obj.get("disallowed_tools") is not None:
            raw_deny = _validate_str_or_str_list(obj["disallowed_tools"], field_name="disallowed_tools")
            opts["disallowed_tools"] = _print_turn.parse_tool_list(raw_deny, flag="disallowed_tools")
        if obj.get("append_system_prompt") is not None:
            opts["append_system_prompt"] = _print_turn.validate_append_system_prompt(obj["append_system_prompt"])
    except (ValueError, TypeError) as exc:
        raise PipeInputError("invalid_options", str(exc), request_id=request_id) from exc
    return opts


def parse_pipe_line(raw_line: str) -> PipeEnvelope | None:
    """Parse one NDJSON line into a :class:`PipeEnvelope`, or ``None`` for blank lines.

    Raises :class:`PipeInputError` for malformed JSON, non-object values,
    missing/unknown ``type``, empty ``user_message`` text, or invalid options.
    """
    stripped = raw_line.strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
    except (TypeError, ValueError) as exc:
        raise PipeInputError("invalid_json", f"malformed JSON input: {exc}") from exc
    if not isinstance(obj, dict):
        raise PipeInputError("invalid_envelope", "expected a JSON object per line")

    raw_req_id = obj.get("request_id") if obj.get("request_id") is not None else obj.get("id")
    request_id = str(raw_req_id).strip() if raw_req_id is not None and str(raw_req_id).strip() else None

    raw_type = obj.get("type")
    if not isinstance(raw_type, str) or not raw_type.strip():
        raise PipeInputError("unknown_type", "missing required 'type' field", request_id=request_id)
    kind = raw_type.strip().lower()

    if kind in ("user_message", "user"):
        text = _extract_message_text(obj)
        if not text.strip():
            raise PipeInputError("empty_message", "user_message requires non-empty text", request_id=request_id)
        if len(text) > _FAST_MAX_USER_INPUT_CHARS:
            from openprogram.runtime.conversation.turn_admission.turn_input import input_too_large

            too_large = input_too_large(text)
            if too_large:
                raise PipeInputError("input_too_large", str(too_large), request_id=request_id)
        turn_opts = _parse_turn_options(obj, request_id=request_id)
        return PipeEnvelope(kind="user_message", text=text, request_id=request_id, options=turn_opts)

    if kind == "cancel":
        raw_exec = obj.get("execution_id")
        exec_id = str(raw_exec).strip() if isinstance(raw_exec, str) and raw_exec.strip() else None
        return PipeEnvelope(kind="cancel", request_id=request_id, execution_id=exec_id)

    if kind == "shutdown":
        return PipeEnvelope(kind="shutdown", request_id=request_id, force=bool(obj.get("force")))

    raise PipeInputError(
        "unknown_type",
        f"unsupported envelope type {raw_type!r}; expected 'user_message', 'cancel', or 'shutdown'",
        request_id=request_id,
    )


class PipeWriter:
    """Thread-safe NDJSON emitter sharing one monotonic ``seq`` across turns and control acks."""

    def __init__(self, out: IO[str] | None = None) -> None:
        if out is None:
            out = sys.stdout
            enc = str(getattr(out, "encoding", "") or "").lower().replace("-", "")
            if enc != "utf8" and hasattr(out, "reconfigure"):
                with contextlib.suppress(AttributeError, OSError, ValueError):
                    out.reconfigure(encoding="utf-8", errors="replace")
        self.out = out
        self._lock = threading.Lock()
        self.seq = 0

    def write(
        self,
        kind: str,
        data: dict[str, Any],
        execution_id: str | None = None,
        parent: str | None = None,
    ) -> int:
        with self._lock:
            self.seq += 1
            seq = self.seq
            line = json.dumps(
                {
                    "schema_version": print_events.SCHEMA_VERSION,
                    "seq": seq,
                    "execution_id": execution_id,
                    "parent_execution_id": parent,
                    "type": kind,
                    "data": data,
                },
                ensure_ascii=False,
                default=str,
            ) + "\n"
            try:
                self.out.write(line)
            except UnicodeEncodeError:
                buf = getattr(self.out, "buffer", None)
                if buf is not None:
                    with contextlib.suppress(AttributeError, OSError, ValueError, UnicodeEncodeError):
                        self.out.flush()
                    buf.write(line.encode("utf-8", errors="replace"))
                    buf.flush()
                    return seq
                enc = getattr(self.out, "encoding", None) or "ascii"
                self.out.write(line.encode(enc, errors="replace").decode(enc, errors="replace"))
            self.out.flush()
            buf = getattr(self.out, "buffer", None)
            if buf is not None:
                with contextlib.suppress(AttributeError, OSError, ValueError):
                    buf.flush()
            return seq


_EOF_SENTINEL = object()


def _finish_pipe_turn(run: _print_turn.PrintRun, stream: print_events.Stream) -> None:
    """Emit stored events and the closing ``result`` line for one pipe turn."""
    events: list[dict[str, Any]] = []
    if run.execution_id:
        try:
            events = print_events.run_events(run)
        except Exception as exc:  # noqa: BLE001 - best-effort stored events
            _log.warning("events of pipe run %s unreadable", run.execution_id, exc_info=True)
            print(tr(f"[warning] the run's events could not be read: {exc}", f"[警告] 无法读取这次运行的事件：{exc}"),
                  file=sys.stderr)
    run.permission_denials = print_events.permission_denials(events)
    try:
        record = {
            **_print_turn.usage_summary(run),
            "reply": run.reply,
            "structured_output": run.structured_output,
        }
    except Exception as exc:  # noqa: BLE001
        record = {
            "ended": run.ended,
            "error": run.error or str(exc),
            **_print_turn.run_outcome(run),
            "session_id": run.session_id,
            "reply": run.reply,
            "structured_output": run.structured_output,
        }
    stream.finish(run, events, record)


def _run_pipe_turn_in_process(
    session_id: str,
    text: str,
    *,
    run: _print_turn.PrintRun,
    stream: print_events.Stream,
    target: Any,
    project_binding: bool,
    response_format: Any,
    cancel_event: threading.Event,
    on_execution_bound: Any,
) -> None:
    """Execute one pipe turn in-process without exiting the process on turn failure/cancel."""
    from openprogram.runtime.agent_registry.builtin_agents import ensure_default_agent
    from openprogram.runtime.conversation.turn_admission import local_commands

    agent = ensure_default_agent()
    command = local_commands.resolve(
        text,
        session_id,
        project=_print_turn.folder_to_bind() if target.new and project_binding else None,
    )
    starts_goal = False
    if command is not None:
        outcome = local_commands.run(command, session_id)
        if outcome.refused:
            run.ended = _print_turn.ENDED_FAILED
            run.error = outcome.text
            run.error_kind = "command_untrusted"
            return
        if outcome.invoke is not None:
            run.ended = _print_turn.ENDED_FAILED
            run.error = f"/{outcome.command} runs on the App's Worker; start the App, or run it there"
            return
        if outcome.send_text:
            text = outcome.send_text
            starts_goal = outcome.starts_goal
        else:
            run.local_command = outcome.command
            run.ended = _print_turn.ENDED_COMPLETED
            run.reply = outcome.text
            return

    if _print_turn.chosen_model(agent.id, run.model) is None:
        run.ended = _print_turn.ENDED_FAILED
        run.error = "no model is configured"
        return

    def _on_event(envelope: Any) -> None:
        if not isinstance(envelope, dict):
            return
        ftype = envelope.get("type")
        data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
        if ftype == "execution.updated":
            execution = envelope.get("execution") or data.get("execution")
            if isinstance(execution, dict):
                st = str(execution.get("status") or "")
                rc = execution.get("reason_code")
                if st in ("paused", "waiting"):
                    stream.status(run, "waiting", reason=str(rc) if rc else None, waiting_on=str(rc or "approval"))
                elif st in ("cancelling", "reconciliation_required"):
                    stream.status(run, st, reason=str(rc) if rc else None)
            return
        if data.get("type") == "stream_event":
            event = data.get("event")
            if isinstance(event, dict):
                stream.stream_event(run, event)
        elif data.get("type") in ("approval_request", "wait", "ask_user"):
            stream.status(
                run,
                "waiting",
                reason=str(data.get("reason") or data.get("type")),
                waiting_on=str(data.get("reason") or "approval"),
            )

    def _on_admitted(admitted_run: _print_turn.PrintRun) -> None:
        on_execution_bound(admitted_run.execution_id)
        stream.init(admitted_run)

    extra: dict[str, Any] = {}
    if run.max_turns is not None:
        extra["max_turns"] = run.max_turns
    if run.max_budget_usd is not None:
        extra["max_budget_usd"] = run.max_budget_usd
    if run.fallback_models:
        extra["fallback_models"] = list(run.fallback_models)
    if run.allowed_tools is not None:
        extra["allowed_tools"] = list(run.allowed_tools)
    if run.disallowed_tools is not None:
        extra["disallowed_tools"] = list(run.disallowed_tools)
    if run.append_system_prompt:
        extra["append_system_prompt"] = run.append_system_prompt
    if run.effort:
        extra["effort"] = run.effort

    try:
        with _print_turn.recording_requests(run):
            _print_turn.run_in_process(
                session_id,
                text,
                agent_id=agent.id,
                model=run.model,
                response_format=response_format,
                run=run,
                permission_mode=run.permission_mode,
                target=target,
                project_binding=project_binding,
                no_web=run.no_web,
                on_event=_on_event,
                on_admitted=_on_admitted,
                starts_goal=starts_goal,
                cancel_event=cancel_event,
                **extra,
            )
    except _print_turn.PrintTurnError as exc:
        run.ended = _print_turn.ENDED_FAILED
        run.error = str(exc)
        stream.status(run, "failed", reason=run.error_reason, detail=run.error, kind=run.error_kind)
        return

    if run.ended == _print_turn.ENDED_FAILED:
        stream.status(
            run,
            "failed",
            reason=run.error_reason,
            detail=run.error,
            retryable=run.error_retryable,
            kind=run.error_kind,
        )
    elif run.ended == _print_turn.ENDED_COMPLETED and response_format is not None and run.structured_output is None:
        run.ended = _print_turn.ENDED_FAILED
        run.error = "the turn returned no structured output"
        run.error_kind = "structured_output"
        run.error_reason = "generation_failed"


def _run_pipe_turn_via_worker(
    endpoint: Any,
    session_id: str,
    text: str,
    *,
    run: _print_turn.PrintRun,
    stream: print_events.Stream,
    target: Any,
    project_binding: bool,
    response_format: Any,
    cancel_event: threading.Event,
    on_execution_bound: Any,
) -> None:
    """Execute one pipe turn through the running Worker without exiting on failure/cancel."""
    from openprogram.interfaces.cli.print_mode.worker_turn import (
        WorkerTurnCancelled,
        WorkerTurnError,
        run_turn_via_worker,
    )

    project_id = None
    if target.new and project_binding:
        from openprogram.state.store.project.project_store import working_directory_project

        project_id = working_directory_project(os.getcwd())

    def _on_event(event: dict[str, Any]) -> None:
        stream.stream_event(run, event)

    def _on_request(request_id: str) -> None:
        run.client_request_id = request_id

    def _on_execution(execution_id: str) -> None:
        run.execution_id = execution_id
        on_execution_bound(execution_id)
        stream.init(run)

    def _on_server(server: dict[str, Any]) -> None:
        run.worker_version = server.get("version")

    def _on_ack(ack: dict[str, Any]) -> None:
        if isinstance(ack.get("permission_mode"), str):
            run.permission_mode = ack["permission_mode"]

    def _on_status(state: str, reason_code: str | None, _detail: dict[str, Any]) -> None:
        if state in ("waiting", "paused"):
            stream.status(run, "waiting", reason=reason_code, waiting_on=reason_code or "approval")
        elif state in ("restarted", "cancelling", "reconciliation_required"):
            stream.status(run, state, reason=reason_code)

    extra: dict[str, Any] = {}
    if run.max_turns is not None:
        extra["max_turns"] = run.max_turns
    if run.max_budget_usd is not None:
        extra["max_budget_usd"] = run.max_budget_usd
    if run.fallback_models:
        extra["fallback_models"] = list(run.fallback_models)
    if run.allowed_tools is not None:
        extra["allowed_tools"] = list(run.allowed_tools)
    if run.disallowed_tools is not None:
        extra["disallowed_tools"] = list(run.disallowed_tools)
    if run.append_system_prompt:
        extra["append_system_prompt"] = run.append_system_prompt

    try:
        turn = run_turn_via_worker(
            endpoint,
            session_id,
            text,
            response_format=response_format,
            reply_deadline=run.reply_deadline,
            model=run.model,
            project_id=project_id,
            effort=run.effort,
            permission_mode=run.permission_mode,
            branch_id=target.branch_id,
            no_web=run.no_web,
            non_interactive=True,
            ask=None,
            on_text=None,
            on_stream_event=_on_event,
            on_status=_on_status,
            on_request=_on_request,
            on_execution=_on_execution,
            on_ack=_on_ack,
            on_server=_on_server,
            private=run.private,
            cancel_event=cancel_event,
            **extra,
        )
    except WorkerTurnCancelled:
        run.ended = _print_turn.ENDED_CANCELLED
        return
    except WorkerTurnError as exc:
        run.ended = _print_turn.ENDED_FAILED
        run.error = str(exc)
        run.error_reason = exc.reason
        run.error_retryable = exc.retryable
        run.error_kind = exc.kind
        run.error_headline = exc.headline
        stream.status(
            run,
            "failed",
            reason=exc.reason or exc.code,
            detail=str(exc),
            retryable=exc.retryable,
            kind=exc.kind,
        )
        return

    run.ended = _print_turn.ENDED_COMPLETED
    run.tool_calls = turn.tool_calls
    run.restarted = turn.restarted
    run.reply = turn.reply
    run.local_command = turn.local_command
    if turn.wire_facts:
        run.sent = [fact for fact in turn.wire_facts if isinstance(fact, dict)]
    if response_format is not None:
        value = turn.structured_output
        if value is None and turn.reply:
            with contextlib.suppress(TypeError, ValueError):
                value = json.loads(turn.reply)
        if value is None:
            run.ended = _print_turn.ENDED_FAILED
            run.error = "the worker returned no structured output"
            run.error_kind = "structured_output"
            run.error_reason = "generation_failed"
            return
        run.structured_output = value


def run_stream_pipe(
    session_id: str | None = None,
    *,
    initial_prompt: str | None = None,
    new_session: bool = True,
    response_format: Any = None,
    model: str | None = None,
    usage_file: str | None = None,
    transcript_file: str | None = None,
    effort: str | None = None,
    standalone: bool = False,
    output_format: str | None = None,
    include_partial_messages: bool = False,
    permission_mode: str | None = None,
    continue_last: bool = False,
    new_session_id: str | None = None,
    at: str | None = None,
    no_project_binding: bool = False,
    no_web: bool = False,
    wait_timeout: float | None = None,
    private: bool = False,
    max_turns: int | None = None,
    max_budget_usd: float | None = None,
    fallback_models: list[str] | str | None = None,
    allowed_tools: list[str] | str | None = None,
    disallowed_tools: list[str] | str | None = None,
    append_system_prompt: str | None = None,
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
) -> int:
    """Run a persistent multi-turn bidirectional NDJSON pipe over ``stdin``/``stdout``.

    Returns the process exit code (0 on normal EOF or ``shutdown``).
    """
    from openprogram.interfaces.cli.print_mode.print_session import (
        PrintSessionError,
        PrintTarget,
        resolve_target,
    )

    _ = output_format  # Always emits stream-json NDJSON
    max_turns = _print_turn.validate_max_turns(max_turns)
    max_budget_usd = _print_turn.validate_max_budget_usd(max_budget_usd)
    parsed_fallbacks = (
        _print_turn.parse_fallback_models(fallback_models)
        if fallback_models is not None else None
    )
    parsed_allowed = (
        _print_turn.parse_tool_list(allowed_tools, flag="--allowed-tools")
        if allowed_tools is not None else None
    )
    parsed_disallowed = (
        _print_turn.parse_tool_list(disallowed_tools, flag="--disallowed-tools")
        if disallowed_tools is not None else None
    )
    append_system_prompt = _print_turn.validate_append_system_prompt(append_system_prompt)

    writer = PipeWriter(stdout)
    in_stream = sys.stdin if stdin is None else stdin

    try:
        target = resolve_target(
            resume=None if new_session else session_id,
            continue_last=continue_last,
            new_session_id=new_session_id,
            at=at,
        )
    except PrintSessionError as exc:
        writer.write("input_error", {"code": "invalid_session", "error": str(exc)})
        print(tr("[error] ", "[错误] ") + said(exc), file=sys.stderr)
        return 1

    resolved_session_id = target.session_id

    for requested_model in (
        *([model] if model else ()),
        *(parsed_fallbacks or ()),
    ):
        try:
            _print_turn.use_model(requested_model)
        except _print_turn.ModelUnavailableError as exc:
            writer.write("input_error", {"code": exc.kind, "error": str(exc)})
            print(tr("[error] ", "[错误] ") + said(exc), file=sys.stderr)
            return 1

    endpoint = None
    if not standalone:
        from openprogram.host.security.backend_endpoint import OwnerAuthError
        from openprogram.interfaces.cli.print_mode.worker_turn import resolve_worker

        try:
            endpoint = resolve_worker()
        except OwnerAuthError:
            err = "Could not verify this profile's Worker. No turn was submitted."
            writer.write("input_error", {"code": "worker_unverified", "error": err})
            print(tr("[error] ", "[错误] ") + err, file=sys.stderr)
            return 1

    if endpoint is not None and target.branch_from:
        endpoint = None

    turn_queue: queue.Queue[Any] = queue.Queue()
    state_lock = threading.Lock()
    active_cancel: list[threading.Event | None] = [None]
    active_exec_id: list[str | None] = [None]
    force_shutdown_env: list[PipeEnvelope | None] = [None]
    reader_stop = threading.Event()

    def _set_active_exec(exec_id: str | None) -> None:
        with state_lock:
            active_exec_id[0] = exec_id

    def _drain_pending_turns() -> None:
        while True:
            try:
                turn_queue.get_nowait()
            except queue.Empty:
                break

    def _stdin_reader() -> None:
        posted_terminal = False
        try:
            while not reader_stop.is_set():
                try:
                    line = in_stream.readline()
                except (OSError, ValueError):
                    break
                if not line:
                    break
                try:
                    envelope = parse_pipe_line(line)
                except PipeInputError as exc:
                    payload: dict[str, Any] = {"code": exc.code, "error": str(exc)}
                    if exc.request_id:
                        payload["request_id"] = exc.request_id
                    writer.write("input_error", payload)
                    continue
                if envelope is None:
                    continue
                if envelope.kind == "cancel":
                    with state_lock:
                        cur_cancel = active_cancel[0]
                        cur_exec = active_exec_id[0]
                        matches = (
                            cur_cancel is not None
                            and (envelope.execution_id is None or cur_exec == envelope.execution_id)
                        )
                        if matches and cur_cancel is not None:
                            cur_cancel.set()
                    ack: dict[str, Any] = {
                        "status": "cancelling" if matches else "idle",
                        "execution_id": cur_exec if matches else None,
                        "session_id": resolved_session_id,
                    }
                    if envelope.request_id:
                        ack["request_id"] = envelope.request_id
                    writer.write("cancel_ack", ack, cur_exec if matches else None)
                    continue
                if envelope.kind == "shutdown":
                    if envelope.force:
                        with state_lock:
                            force_shutdown_env[0] = envelope
                            if active_cancel[0] is not None:
                                active_cancel[0].set()
                        _drain_pending_turns()
                    turn_queue.put(envelope)
                    posted_terminal = True
                    return
                turn_queue.put(envelope)
        except Exception as exc:  # noqa: BLE001 - never let stdin reader crash deadlock consumer
            _log.warning("stream-json stdin reader failed unexpectedly: %s", exc, exc_info=True)
            writer.write("input_error", {"code": "reader_error", "error": f"{type(exc).__name__}: {exc}"})
        finally:
            if not posted_terminal:
                turn_queue.put(_EOF_SENTINEL)

    if initial_prompt is not None and initial_prompt.strip():
        turn_queue.put(PipeEnvelope(kind="user_message", text=initial_prompt))

    reader = threading.Thread(
        target=_stdin_reader,
        daemon=True,
        name=f"openprogram-pipe-stdin-{resolved_session_id}",
    )
    reader.start()

    turns_completed = 0
    last_run: _print_turn.PrintRun | None = None
    first_turn = True

    def _run_loop() -> int:
        nonlocal turns_completed, last_run, first_turn, target
        while True:
            with state_lock:
                forced = force_shutdown_env[0]
            if forced is not None:
                ack_data: dict[str, Any] = {
                    "session_id": resolved_session_id,
                    "turns": turns_completed,
                }
                if forced.request_id:
                    ack_data["request_id"] = forced.request_id
                writer.write("shutdown_ack", ack_data)
                return 0
            item = turn_queue.get()
            with state_lock:
                forced = force_shutdown_env[0]
            if forced is not None and not (isinstance(item, PipeEnvelope) and item.kind == "shutdown"):
                ack_data = {
                    "session_id": resolved_session_id,
                    "turns": turns_completed,
                }
                if forced.request_id:
                    ack_data["request_id"] = forced.request_id
                writer.write("shutdown_ack", ack_data)
                return 0
            if item is _EOF_SENTINEL:
                return 0
            if isinstance(item, PipeEnvelope) and item.kind == "shutdown":
                ack_data = {
                    "session_id": resolved_session_id,
                    "turns": turns_completed,
                }
                if item.request_id:
                    ack_data["request_id"] = item.request_id
                writer.write("shutdown_ack", ack_data)
                return 0
            assert isinstance(item, PipeEnvelope) and item.kind == "user_message"

            turn_index = turns_completed + 1
            t_opts = item.options
            turn_model = t_opts.get("model", model)
            turn_fallbacks = t_opts.get("fallback_models", parsed_fallbacks)
            turn_effort = t_opts.get("effort", effort)
            turn_permission = t_opts.get("permission_mode", permission_mode)
            turn_no_web = t_opts.get("no_web", no_web)
            turn_max_turns = t_opts.get("max_turns", max_turns)
            turn_max_budget = t_opts.get("max_budget_usd", max_budget_usd)
            turn_allowed = t_opts.get("allowed_tools", parsed_allowed)
            turn_disallowed = t_opts.get("disallowed_tools", parsed_disallowed)
            turn_append = t_opts.get("append_system_prompt", append_system_prompt)

            extra_meta: dict[str, Any] = {"turn_index": turn_index}
            if item.request_id:
                extra_meta["request_id"] = item.request_id

            run = _print_turn.PrintRun(
                session_id=resolved_session_id,
                model=turn_model,
                effort=turn_effort,
                permission_mode=turn_permission,
                output_format="stream-json",
                no_web=turn_no_web,
                private=private,
                max_turns=turn_max_turns,
                max_budget_usd=turn_max_budget,
                fallback_models=turn_fallbacks,
                allowed_tools=turn_allowed,
                disallowed_tools=turn_disallowed,
                append_system_prompt=turn_append,
            )
            run.reply_deadline = _print_turn.print_stop.ReplyDeadline(wait_timeout)
            run.transport = (
                _print_turn.TRANSPORT_WORKER
                if endpoint is not None
                else _print_turn.TRANSPORT_IN_PROCESS
            )
            stream = print_events.Stream(
                out=stdout,
                partial=include_partial_messages,
                emit=writer.write,
                extra_init=extra_meta,
                extra_result=extra_meta,
            )

            # Validate any per-turn model override before running.
            model_error = False
            for requested in (
                *([t_opts["model"]] if "model" in t_opts else ()),
                *(t_opts.get("fallback_models") or ()),
            ):
                try:
                    _print_turn.use_model(requested)
                except _print_turn.ModelUnavailableError as exc:
                    run.ended = _print_turn.ENDED_FAILED
                    run.error = str(exc)
                    run.error_kind = exc.kind
                    model_error = True
                    break

            turn_cancel = threading.Event()
            with state_lock:
                active_cancel[0] = turn_cancel
                active_exec_id[0] = None
            try:
                if not model_error:
                    turn_target = (
                        target
                        if first_turn
                        else PrintTarget(
                            resolved_session_id,
                            new=False,
                            branch_id=target.branch_id,
                            selected=target.selected,
                        )
                    )
                    if endpoint is not None:
                        _run_pipe_turn_via_worker(
                            endpoint,
                            resolved_session_id,
                            item.text,
                            run=run,
                            stream=stream,
                            target=turn_target,
                            project_binding=not no_project_binding,
                            response_format=response_format,
                            cancel_event=turn_cancel,
                            on_execution_bound=_set_active_exec,
                        )
                    else:
                        _run_pipe_turn_in_process(
                            resolved_session_id,
                            item.text,
                            run=run,
                            stream=stream,
                            target=turn_target,
                            project_binding=not no_project_binding,
                            response_format=response_format,
                            cancel_event=turn_cancel,
                            on_execution_bound=_set_active_exec,
                        )
                    first_turn = False
            finally:
                with state_lock:
                    active_cancel[0] = None
                    active_exec_id[0] = None
                _finish_pipe_turn(run, stream)
                last_run = run
                turns_completed += 1

    try:
        with _print_turn.interrupt_on_terminate():
            if endpoint is None:
                from openprogram.runtime.conversation import side_work

                with side_work.held():
                    return _run_loop()
            return _run_loop()
    except KeyboardInterrupt:
        with state_lock:
            if active_cancel[0] is not None:
                active_cancel[0].set()
        return _print_turn.print_stop.stopped_exit_code(_print_turn.stop_signal())
    finally:
        reader_stop.set()
        reader.join(timeout=0.5)
        if last_run is not None:
            if usage_file:
                with contextlib.suppress(Exception):
                    _print_turn.write_usage_file(usage_file, last_run)
            if transcript_file:
                with contextlib.suppress(Exception):
                    _print_turn.write_transcript_file(transcript_file, last_run)
            if private:
                from openprogram.interfaces.cli.print_mode import print_private

                print_private.end(last_run)


__all__ = [
    "PipeEnvelope",
    "PipeInputError",
    "PipeWriter",
    "parse_pipe_line",
    "run_stream_pipe",
]
