"""Terminal chat for bare ``openprogram``.

Welcome banner (tools + skills inventory) followed by a chat loop.
Slash commands (``/help``, ``/web``, ``/quit``, ...) are handled
locally; non-slash input goes through the same chat runtime the Web UI
uses, so behaviour stays aligned.

The bulk of this module's logic — banner inventory, slash-command
handlers, per-turn exec — lives in this application's ``repl`` package and is
re-exported here so existing call sites (``scripts/maintenance/profile_startup.py``,
``openprogram.operations.setup``, ``openprogram.interfaces.cli.commands.conversations.chat``, tests) keep
working unchanged.
"""
from __future__ import annotations

import contextlib
import logging
import os
import sys

from openprogram.host._platform.language import Both, said, tr


# Re-exports — every external caller imports through ``openprogram.interfaces.cli.chat``.
# Resolved lazily via ``__getattr__`` so headless ``--print`` calls never import
# the interactive Rich REPL modules unless the REPL actually runs.
_REPL_EXPORTS: dict[str, tuple[str, str]] = {
    "_get_chat_runtime": ("openprogram.interfaces.cli.repl.setup", "_get_chat_runtime"),
    "_reset_provider_cache": ("openprogram.interfaces.cli.repl.setup", "_reset_provider_cache"),
    "_prompt_first_run_setup": ("openprogram.interfaces.cli.repl.setup", "_prompt_first_run_setup"),
    "_tool_inventory": ("openprogram.interfaces.cli.repl.banner", "_tool_inventory"),
    "_skill_inventory": ("openprogram.interfaces.cli.repl.banner", "_skill_inventory"),
    "_application_inventory": ("openprogram.interfaces.cli.repl.banner", "_application_inventory"),
    "_section_text": ("openprogram.interfaces.cli.repl.banner", "_section_text"),
    "_print_banner": ("openprogram.interfaces.cli.repl.banner", "_print_banner"),
    "register_repl_builtins": ("openprogram.interfaces.cli.repl.handlers", "register_repl_builtins"),
    "_parse_kv_args": ("openprogram.interfaces.cli.repl.handlers", "_parse_kv_args"),
    "_handle_slash": ("openprogram.interfaces.cli.repl.handlers", "_handle_slash"),
    "_handle_login": ("openprogram.interfaces.cli.repl.handlers", "_handle_login"),
    "_handle_model": ("openprogram.interfaces.cli.repl.handlers", "_handle_model"),
    "_handle_agent_switch": ("openprogram.interfaces.cli.repl.handlers", "_handle_agent_switch"),
    "_handle_new_session": ("openprogram.interfaces.cli.repl.handlers", "_handle_new_session"),
    "_handle_copy": ("openprogram.interfaces.cli.repl.handlers", "_handle_copy"),
    "_handle_attach": ("openprogram.interfaces.cli.repl.handlers", "_handle_attach"),
    "_handle_detach": ("openprogram.interfaces.cli.repl.handlers", "_handle_detach"),
    "_handle_connections": ("openprogram.interfaces.cli.repl.handlers", "_handle_connections"),
    "_run_turn_with_history": ("openprogram.interfaces.cli.repl.turn", "_run_turn_with_history"),
}


def _repl_attr(name: str):
    if name in globals():
        return globals()[name]
    target = _REPL_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(target[0]), target[1])
    globals()[name] = value
    return value


def __getattr__(name: str):
    return _repl_attr(name)


_log = logging.getLogger(__name__)


def _write_stdout_utf8(text: str) -> None:
    """Write ``text`` + newline to ``sys.stdout`` safely across POSIX and Windows consoles/pipes."""
    payload = text + "\n"
    out = sys.stdout
    try:
        out.write(payload)
    except UnicodeEncodeError:
        buf = getattr(out, "buffer", None)
        if buf is not None:
            with contextlib.suppress(Exception):
                out.flush()
            buf.write(payload.encode("utf-8", errors="replace"))
            buf.flush()
            return
        enc = getattr(out, "encoding", None) or "ascii"
        out.write(payload.encode(enc, errors="replace").decode(enc, errors="replace"))
    out.flush()


def _say(run, line: str) -> None:
    """Write the reply line on stdout, for ``--output-format text`` only;
    the other formats write their record at the end (``_finish_output``).
    An answer a terminal was shown as it was written is not written twice."""
    if run is None or getattr(run, "output_format", "text") == "text":
        progress = getattr(run, "progress", None)
        if progress is None or not progress.reply(line):
            _write_stdout_utf8(line)


def _tell(run, line: str) -> None:
    """One more line on stderr, above what a terminal shows of the run."""
    progress = getattr(run, "progress", None)
    with contextlib.nullcontext() if progress is None else progress.live.aside():
        print(line, file=sys.stderr)


def _failed(run, message: str) -> None:
    """Say on stderr why the run failed.

    ``message`` is in the reader's language; ``run.error`` stays English, for
    the usage file, the transcript and the JSON record."""
    progress = getattr(run, "progress", None)
    if progress is not None:
        progress.failed(message)
    else:
        label = "[error]"
        print(tr(label, "[错误]") + (message.removeprefix(label) if message.startswith(label) else f" {message}"), file=sys.stderr)
        from openprogram.interfaces.cli.print_mode import print_turn

        limit = print_turn.limit_line(run) if run is not None else ""
        if limit:
            print(limit, file=sys.stderr)


def _cancelled(run, message: str = "") -> None:
    """Say on stderr that a signal stopped the run, and what is not certain."""
    progress = getattr(run, "progress", None)
    if progress is not None:
        progress.stopped(message)
    else:
        print(f"{tr('[cancelled]', '[已取消]')} {message}".rstrip(), file=sys.stderr)


def _version_warning(server: dict, run=None) -> None:
    """Say once on stderr when the Worker runs another release than this CLI."""
    from openprogram.host._platform.environment import package_version

    mine, theirs = package_version(), server.get("version")
    if mine and isinstance(theirs, str) and theirs != mine and not getattr(
            _version_warning, "said", False):
        _version_warning.said = True
        _tell(run, tr(f"[warning] the Worker runs openprogram {theirs}, this command is {mine}",
                      f"[警告] Worker 运行的是 openprogram {theirs}，此命令是 {mine}"))


def _busy(run, exc) -> bool:
    """A refusal because the target branch is running: ``branch_busy``."""
    if getattr(exc, "code", None) not in ("run_active", "branch_busy"):
        return False
    if run is not None:
        run.error_kind = "branch_busy"
        if getattr(run, "progress", None) is not None:
            run.progress.refuse_start(tr("Not sent: this conversation is still running.", "没有发送：这个对话仍在运行。"),
                                      f"openprogram sessions watch {run.session_id}")
            return True
    print(tr("[error] the branch is running another turn; pass --at with a message "
             "to start another branch, or wait for it",
             "[错误] 此分支正在运行另一轮；用 --at 指定一条消息来开始另一个分支，或等它结束"), file=sys.stderr)
    return True


def _print_oneshot_via_worker(endpoint, session_id: str, text: str, *,
                              response_format=None, model: str | None = None,
                              project_id: str | None = None,
                              run=None, effort: str | None = None,
                              permission_mode: str | None = None,
                              branch_id: str | None = None, stream=None,
                              no_web: bool = False, private: bool = False,
                              max_turns: int | None = None,
                              max_budget_usd: float | None = None,
                              fallback_models: list[str] | None = None,
                              allowed_tools: list[str] | None = None,
                              disallowed_tools: list[str] | None = None,
                              append_system_prompt: str | None = None) -> None:
    """Run one ``--print`` turn on the worker and print what came back.

    The reply prints as text, or as one JSON line when a response format
    was given (with ``--output-format text``). ``model``, ``effort`` and
    ``permission_mode`` are this turn's own (``turn_*`` in the command). No
    one can answer an approval, so the Worker refuses a call that would ask
    at once. A worker-side error prints to stderr and exits 1; a
    structured-output failure raises the matching ``StructuredOutputError``
    so the command exits with the same code as the in-process path.
    ``run`` (a :class:`~openprogram.interfaces.cli.print_mode.print_turn.PrintRun`)
    records how the turn ended for the usage summary.
    """
    import json as _json
    from openprogram.interfaces.cli.print_mode import print_turn as _print_turn
    from openprogram.interfaces.cli.print_mode.worker_turn import (
        WorkerTurnCancelled,
        WorkerTurnError,
        WorkerTurnStopped,
        run_turn_via_worker,
        structured_output_error,
    )

    progress = getattr(run, "progress", None)

    def _on_event(event: dict) -> None:
        if stream is not None:
            stream.stream_event(run, event)
        if progress is not None:
            progress.event(event)

    def _on_stop():
        if progress is not None:
            progress.stopping()
        # A further Ctrl-C or SIGTERM while the stop waits for the worker is
        # noted, and shortens the wait.
        return _print_turn.hold_signals()

    def _on_request(request_id: str) -> None:
        if run is not None:
            run.client_request_id = request_id

    def _on_execution(execution_id: str) -> None:
        if run is not None:
            run.execution_id = execution_id
            if stream is not None:
                stream.init(run)

    def _on_server(server: dict) -> None:
        if run is not None:
            run.worker_version = server.get("version")
        _version_warning(server, run)

    def _on_notice(switch: dict) -> None:
        # Another of the provider's credentials took over: one line on
        # stderr (a stream carries it as a ``credential_switch`` event).
        from openprogram.interfaces.cli.print_mode.print_events import credential_switch_line
        print(f"{tr('[notice]', '[提示]')} {credential_switch_line(switch)}", file=sys.stderr)

    def _on_ack(ack: dict) -> None:
        # The mode the Worker admitted the turn with: ``--permission-mode``,
        # else the branch's own.
        if run is not None and isinstance(ack.get("permission_mode"), str):
            run.permission_mode = ack["permission_mode"]

    def _on_worker_status(state: str, reason_code: str | None, detail: dict) -> None:
        if progress is not None and state == "restarted":
            progress.note(tr("OpenProgram restarted; the run goes on", "OpenProgram 已重新启动，运行会继续"))
        if stream is None or run is None:
            return
        if state in ("waiting", "paused"):
            waiting_on = reason_code or "approval"
            stream.status(run, "waiting", reason=reason_code, waiting_on=waiting_on)
        elif state in ("restarted", "cancelling", "reconciliation_required"):
            stream.status(run, state, reason=reason_code)

    try:
        turn = run_turn_via_worker(
            endpoint, session_id, text, response_format=response_format,
            reply_deadline=run.reply_deadline if run is not None else None,
            model=model, project_id=project_id, effort=effort,
            permission_mode=permission_mode, branch_id=branch_id, no_web=no_web,
            **({"max_turns": max_turns} if max_turns is not None else {}),
            **({"max_budget_usd": max_budget_usd} if max_budget_usd is not None else {}),
            **({"fallback_models": fallback_models} if fallback_models else {}),
            **({"allowed_tools": allowed_tools} if allowed_tools is not None else {}),
            **({"disallowed_tools": disallowed_tools} if disallowed_tools is not None else {}),
            **({"append_system_prompt": append_system_prompt} if append_system_prompt else {}),
            # No one answers a --print run, terminal or not: the worker
            # refuses what would ask, as the in-process run does.
            non_interactive=True,
            ask=None,
            on_text=None,
            on_stream_event=_on_event
            if run is not None and (stream is not None or progress is not None) else None,
            on_status=_on_worker_status
            if run is not None and (stream is not None or progress is not None) else None,
            on_stop=_on_stop,
            # The usage and transcript files name the run's execution.
            on_request=_on_request,
            on_execution=_on_execution,
            on_ack=_on_ack,
            on_notice=_on_notice if stream is None and progress is None else None,
            # The record names the Worker's version, whatever then happens.
            on_server=_on_server,
            **({"private": True} if private else {}),
        )
    except WorkerTurnStopped as stop:
        _print_turn.hold_signals()
        if run is not None:
            run.ended = _print_turn.ENDED_CANCELLED
        if not stop.confirmed:
            # Said plainly: the stop was asked for, but the turn may go on.
            message = (f"{stop.detail}; the turn may still be running on the "
                       "worker, and the Web UI shows it")
            message_zh = f"{said(stop.detail)}；这一轮可能仍在 Worker 上运行，可以在网页界面查看"
            if run is not None:
                if run.client_request_id:
                    run.error_kind = "execution_unconfirmed" if run.execution_id else "admission_unknown"
                    run.error_reason, run.error_retryable = "transport", False
                    message += f" (session {session_id}, request {run.client_request_id})"
                    message_zh += f"（对话 {session_id}，请求 {run.client_request_id}）"
                run.error = message
            _cancelled(run, tr(message, message_zh))
        elif stop.status == "completed":
            _cancelled(run, tr("the turn had already finished on the worker; the Web UI shows its reply",
                               "这一轮在 Worker 上已经结束，可以在网页界面查看回复"))
        else:
            _cancelled(run)
        sys.exit(_print_turn.print_stop.stopped_exit_code(_print_turn.stop_signal()))
    except (WorkerTurnCancelled, KeyboardInterrupt):
        _print_turn.hold_signals()
        if run is not None:
            run.ended = _print_turn.ENDED_CANCELLED
        _cancelled(run)
        sys.exit(_print_turn.print_stop.stopped_exit_code(_print_turn.stop_signal()))
    except WorkerTurnError as exc:
        if run is not None:
            run.ended = _print_turn.ENDED_FAILED
            run.error = str(exc)
            run.error_reason, run.error_retryable, run.error_kind, run.error_headline = (
                exc.reason, exc.retryable, exc.kind, exc.headline)
            if stream is not None:
                stream.status(
                    run,
                    "failed",
                    reason=exc.reason or exc.code,
                    detail=str(exc),
                    retryable=exc.retryable,
                    kind=exc.kind,
                )
        if _busy(run, exc):
            sys.exit(1)
        # A schema request can also fail during transport, admission or
        # execution. Only a structured-output error has its own exit code.
        if response_format is not None and (exc.kind == "structured_output" or exc.code in {
            "invalid_schema", "unsupported", "generation_failed", "invalid_json",
            "validation_failed", "incomplete", "missing_submission", "mixed_submission",
        }):
            raise structured_output_error(exc) from exc
        _failed(run, said(exc))
        sys.exit(1)
    if (model or effort or permission_mode) and turn.worker_capabilities and (
            "turn_overrides" not in turn.worker_capabilities):
        _tell(run, tr("[warning] the Worker is older than this command and ran the turn with "
                      "the conversation's own model, effort and permission mode",
                      "[警告] Worker 比此命令旧，这一轮使用了对话自己的模型、思考强度和权限模式"))
    if no_web and turn.worker_capabilities and "no_web" not in turn.worker_capabilities:
        _tell(run, tr("[warning] the Worker is older than this command and ran the turn with "
                      "its web tools; use --standalone for a turn without them",
                      "[警告] Worker 比此命令旧，这一轮仍带有网页工具；用 --standalone 可以不带网页工具运行"))
    if (any((max_turns is not None, max_budget_usd is not None, bool(fallback_models),
             allowed_tools is not None, disallowed_tools is not None,
             bool(append_system_prompt)))
            and turn.worker_capabilities
            and "turn_print_controls" not in turn.worker_capabilities):
        _tell(run, tr("[warning] the Worker is older than this command and ignored the per-turn "
                      "limits/filters; use --standalone to enforce them locally",
                      "[警告] Worker 比此命令旧，忽略了本轮的限制和过滤选项；用 --standalone 可在本机强制执行"))
    if run is not None:
        run.ended = _print_turn.ENDED_COMPLETED
        run.tool_calls = turn.tool_calls
        run.restarted = turn.restarted
        run.reply = turn.reply
        run.local_command = turn.local_command
        if turn.wire_facts:
            run.sent = [fact for fact in turn.wire_facts if isinstance(fact, dict)]
    if response_format is None:
        _say(run, turn.reply)
        return
    value = turn.structured_output
    if turn.from_session:
        from openprogram.models.providers.structured_output import (
            StructuredOutputError,
            normalize_response_format,
            parse_and_validate_json,
        )
        try:
            value = parse_and_validate_json(turn.reply, normalize_response_format(response_format))
        except StructuredOutputError as exc:
            if run is not None:
                run.ended, run.error = _print_turn.ENDED_FAILED, str(exc)
                run.error_kind, run.error_reason = "structured_output", exc.code
            raise
    elif value is None and "structured_output" in turn.worker_capabilities:
        # The Worker puts a structured reply in its field: none came.
        from openprogram.models.providers.structured_output import (
            StructuredOutputGenerationError,
        )
        if run is not None:
            run.ended = _print_turn.ENDED_FAILED
            run.error = "the worker returned no structured output"
            run.error_kind = "structured_output"
            run.error_reason = "generation_failed"
        raise StructuredOutputGenerationError(
            "the worker returned no structured output", code="generation_failed",
        )
    elif value is None:
        # A worker that predates the structured_output field in the result
        # frame still returns the JSON as the reply text.
        try:
            value = _json.loads(turn.reply)
        except (TypeError, ValueError):
            from openprogram.models.providers.structured_output import (
                StructuredOutputGenerationError,
            )
            if run is not None:
                run.ended = _print_turn.ENDED_FAILED
                run.error = "the worker returned no structured output"
                run.error_kind = "structured_output"
                run.error_reason = "generation_failed"
            raise StructuredOutputGenerationError(
                "the worker returned no structured output", code="generation_failed",
            ) from None
    if run is not None:
        run.structured_output = value
    _say(run, _json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _compact(run, session_id: str, args: dict, *, endpoint=None, agent_id: str | None = None) -> None:
    """``--print "/compact"``: compact the conversation on the Worker, or
    here without one, as the Web UI's ``/compact`` does. Stopped, it reads
    as stopped (exit by signal); failed, exit 1."""
    import threading
    from openprogram.interfaces.cli.print_mode import print_turn as _print_turn
    from openprogram.runtime.conversation.turn_admission import local_commands

    run.local_command = "compact"
    if run.progress is not None:
        run.progress.live.show(tr("Compacting the conversation", "正在压缩对话"))
    if endpoint is not None:
        from openprogram.interfaces.cli.print_mode.worker_turn import WorkerTurnError, compact_via_worker
        try:
            text = compact_via_worker(endpoint, session_id, reply_deadline=run.reply_deadline, **args)
        except KeyboardInterrupt:
            _print_turn.hold_signals()
            run.ended = _print_turn.ENDED_CANCELLED
            _cancelled(run, tr("the compaction may still be running on the worker", "压缩可能仍在 Worker 上进行"))
            sys.exit(_print_turn.print_stop.stopped_exit_code(_print_turn.stop_signal()))
        except WorkerTurnError as exc:
            run.ended, run.error = _print_turn.ENDED_FAILED, str(exc)
            if exc.reason == "timeout":
                run.error_reason, run.error_retryable, run.error_kind = exc.reason, exc.retryable, exc.kind
            if _busy(run, exc):
                sys.exit(1)
            _failed(run, said(exc))
            sys.exit(1)
        shown = text
    else:
        if agent_id is None:
            from openprogram.runtime.agent_registry.builtin_agents import ensure_default_agent
            agent_id = ensure_default_agent().id
        stop = threading.Event()
        box: dict = {}
        done = threading.Event()
        frames: list[str] = []

        def _work() -> None:
            try:
                box["value"] = local_commands.compact(
                    session_id, agent_id=agent_id, cancel_event=stop,
                    on_event=lambda env: frames.append(str(
                        ((env or {}).get("data") or {}).get("content") or ""))
                    if ((env or {}).get("data") or {}).get("type") == "local_command" else None,
                    **args)
            except BaseException as exc:  # noqa: BLE001 - reported on the main thread
                box["error"] = exc
            finally:
                done.set()

        if run.reply_deadline.expired():
            run.timed_out("Timed out before starting local compaction.")
            _failed(run, tr(run.error, "已超时，本机压缩没有开始。"))
            sys.exit(1)
        threading.Thread(target=_work, daemon=True, name="openprogram-print-compact").start()
        try:
            if not run.reply_deadline.wait_for(done):
                stop.set()
                with _print_turn.signals_noted() as noted:
                    run.left_running = not _print_turn.print_stop.StopClock(noted).wait_for(done)
                run.timed_out("Timed out waiting for local compaction." + (
                    " Its outcome is unknown." if run.left_running else ""))
                _failed(run, tr(run.error, "等待本机压缩超时。" + ("结果未知。" if run.left_running else "")))
                sys.exit(1)
        except KeyboardInterrupt:
            stop.set()
            noted = _print_turn.hold_signals()
            _print_turn.print_stop.StopClock(noted).wait_for(done)
            run.ended = _print_turn.ENDED_CANCELLED
            _cancelled(run)
            sys.exit(_print_turn.print_stop.stopped_exit_code(_print_turn.stop_signal()))
        if "error" in box:
            exc = box["error"]
            run.ended, run.error = _print_turn.ENDED_FAILED, f"compact failed: {exc}"
            _failed(run, tr(run.error, f"压缩失败：{said(exc)}"))
            sys.exit(1)
        value = box.get("value") or {}
        covered = value.get("covered_count") if isinstance(value, dict) else None
        if frames and not covered:
            shown = text = frames[-1]
        elif covered:
            text = f"Compacted {covered} turns into a summary."
            shown = tr(text, f"已将 {covered} 轮压缩为摘要。")
        else:
            text = "Compacted."
            shown = tr(text, "已压缩。")
    run.ended = _print_turn.ENDED_COMPLETED
    run.reply = text
    _say(run, shown)


def _print_oneshot_in_process(session_id: str, text: str, *, response_format=None,
                              model: str | None = None, run,
                              effort: str | None = None,
                              permission_mode: str | None = None,
                              target=None, project_binding: bool = True,
                              no_web: bool = False, stream=None,
                              max_turns: int | None = None,
                              max_budget_usd: float | None = None,
                              fallback_models: list[str] | None = None,
                              allowed_tools: list[str] | None = None,
                              disallowed_tools: list[str] | None = None,
                              append_system_prompt: str | None = None) -> None:
    """Run one ``--print`` turn in this process and print its reply.

    A slash command is taken as the Worker takes it
    (``runtime/conversation/turn_admission/local_commands.py``): a registered command
    answers here and no model turn runs; one that hands back text goes on
    with it; one of the project that is not trusted fails; ``/task`` and
    ``/merge`` mark the turn; any other text, an
    unknown ``/name`` included, goes to the model as written.

    Success prints the reply (or the structured output as one JSON line) on
    stdout. A failed turn prints ``[error] ...`` on stderr and exits 1, a
    cancelled one exits by its signal; a structured-output failure raises
    the matching ``StructuredOutputError`` for the command's exit code. With
    no model chosen yet, the command says what to run and exits 1.
    """
    import json as _json
    from openprogram.interfaces.cli.print_mode import print_turn as _print_turn
    from openprogram.runtime.agent_registry.builtin_agents import ensure_default_agent
    from openprogram.runtime.conversation.turn_admission import local_commands

    agent = ensure_default_agent()
    new = target is not None and target.new
    command = local_commands.resolve(
        text, session_id, project=_print_turn.folder_to_bind() if new and project_binding else None)
    starts_goal = False
    if command is not None:
        outcome = local_commands.run(command, session_id)
        if outcome.refused:
            run.ended, run.error, run.error_kind = _print_turn.ENDED_FAILED, outcome.text, "command_untrusted"
            _failed(run, run.error)
            sys.exit(1)
        if outcome.invoke is not None:
            run.ended, run.error = _print_turn.ENDED_FAILED, (
                f"/{outcome.command} runs on the App's Worker; start the App, or run it there")
            _failed(run, tr(run.error, f"/{outcome.command} 在 App 的 Worker 上运行；请启动 App，或在 App 中运行它"))
            sys.exit(1)
        if outcome.send_text:
            text = outcome.send_text
            starts_goal = outcome.starts_goal
        else:
            run.local_command = outcome.command
            run.ended = _print_turn.ENDED_COMPLETED
            run.reply = outcome.text
            _say(run, outcome.text)
            return
    if _print_turn.chosen_model(agent.id, model) is None:
        # No one answers a --print run, so the setup wizard is never offered.
        run.error = "no model is configured"
        if run.progress is not None:
            run.progress.no_model()
            sys.exit(1)
        print(
            tr("[error] No model is configured. Run `openprogram setup`, or connect a "
               "provider with `openprogram providers login <provider> --api-key-stdin` "
               "and pass `--model <provider>/<model>`.",
               "[错误] 还没有设置模型。请运行 `openprogram setup`，或用 "
               "`openprogram providers login <provider> --api-key-stdin` 连接服务商，"
               "并传入 `--model <provider>/<model>`。"),
            file=sys.stderr,
        )
        sys.exit(1)

    progress = run.progress

    def _on_event(envelope) -> None:
        if not isinstance(envelope, dict):
            return
        ftype = envelope.get("type")
        data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
        if (progress is not None and data.get("type") == "stream_event"
                and data.get("session_id") in (None, session_id)):
            progress.event(data.get("event"))
        if stream is None:
            return
        if ftype == "execution.updated":
            execution = envelope.get("execution") or data.get("execution")
            if isinstance(execution, dict):
                st = str(execution.get("status") or "")
                rc = execution.get("reason_code")
                if st in ("paused", "waiting"):
                    stream.status(run, "waiting", reason=str(rc) if rc else None,
                                  waiting_on=str(rc or "approval"))
                elif st in ("cancelling", "reconciliation_required"):
                    stream.status(run, st, reason=str(rc) if rc else None)
            return
        if data.get("type") == "stream_event":
            event = data.get("event")
            if isinstance(event, dict):
                stream.stream_event(run, event)
        elif data.get("type") in ("approval_request", "wait", "ask_user"):
            stream.status(run, "waiting",
                          reason=str(data.get("reason") or data.get("type")),
                          waiting_on=str(data.get("reason") or "approval"))

    try:
        _print_turn.run_in_process(
            session_id, text, agent_id=agent.id, model=model,
            response_format=response_format, run=run,
            permission_mode=permission_mode, target=target,
            project_binding=project_binding, no_web=no_web,
            **({"max_turns": max_turns} if max_turns is not None else {}),
            **({"max_budget_usd": max_budget_usd} if max_budget_usd is not None else {}),
            **({"fallback_models": fallback_models} if fallback_models else {}),
            **({"allowed_tools": allowed_tools} if allowed_tools is not None else {}),
            **({"disallowed_tools": disallowed_tools} if disallowed_tools is not None else {}),
            **({"append_system_prompt": append_system_prompt} if append_system_prompt else {}),
            on_event=_on_event if stream is not None or progress is not None else None,
            on_stop=progress.stopping if progress is not None else None,
            on_admitted=stream.init if stream is not None else None,
            starts_goal=starts_goal,
            **({"effort": effort} if effort else {}),
        )
    except KeyboardInterrupt:
        _cancelled(run)
        sys.exit(_print_turn.print_stop.stopped_exit_code(_print_turn.stop_signal()))
    except _print_turn.PrintTurnError as exc:
        run.error = str(exc)
        _failed(run, said(exc))
        sys.exit(1)
    if run.ended == _print_turn.ENDED_CANCELLED:
        _cancelled(run)
        sys.exit(_print_turn.print_stop.stopped_exit_code(_print_turn.stop_signal()))
    if run.ended == _print_turn.ENDED_FAILED:
        result = run.result
        code = getattr(result, "structured_error_code", None)
        if stream is not None:
            stream.status(
                run,
                "failed",
                reason=run.error_reason or code,
                detail=run.error,
                retryable=run.error_retryable,
                kind=run.error_kind,
            )
        if response_format is not None and code:
            from openprogram.interfaces.cli.print_mode.worker_turn import (
                WorkerTurnError,
                structured_output_error,
            )
            raise structured_output_error(WorkerTurnError(
                run.error or "", code=code,
                issues=getattr(result, "structured_output_issues", None),
            ))
        _failed(run, said(run.error or Both("the turn failed", "这一轮失败了")))
        sys.exit(1)
    if response_format is None:
        _say(run, run.reply)
        return
    value = run.structured_output
    if value is None:
        from openprogram.models.providers.structured_output import (
            StructuredOutputGenerationError,
        )
        run.ended = _print_turn.ENDED_FAILED
        run.error = "the turn returned no structured output"
        run.error_kind = "structured_output"
        run.error_reason = "generation_failed"
        raise StructuredOutputGenerationError(
            "the turn returned no structured output", code="generation_failed",
        )
    _say(run, _json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _run_oneshot(session_id: str | None, text: str, *, new_session: bool,
                 response_format=None, model: str | None = None,
                 usage_file: str | None = None,
                 transcript_file: str | None = None,
                 effort: str | None = None, **options) -> None:
    """One ``--print`` turn: on the running worker when there is one (and
    ``--standalone`` is not given), otherwise in this process; then the
    output record and files, if asked for.

    The command exits when its turn ends, so no side work (a title, a
    branch name, topic sorting) starts in it when running in-process: see ``side_work``.
    """
    _run_oneshot_held(session_id, text, new_session=new_session,
                      response_format=response_format, model=model,
                      usage_file=usage_file, transcript_file=transcript_file,
                      effort=effort, **options)


def _run_oneshot_held(session_id: str | None, text: str, *, new_session: bool,
                      response_format, model: str | None, usage_file: str | None,
                      transcript_file: str | None, effort: str | None = None,
                      standalone: bool = False, output_format: str | None = None,
                      include_partial_messages: bool = False,
                      permission_mode: str | None = None, continue_last: bool = False,
                      new_session_id: str | None = None, at: str | None = None,
                      no_project_binding: bool = False, no_web: bool = False,
                      wait_timeout: float | None = None, private: bool = False,
                      max_turns: int | None = None,
                      max_budget_usd: float | None = None,
                      fallback_models: list[str] | str | None = None,
                      allowed_tools: list[str] | str | None = None,
                      disallowed_tools: list[str] | str | None = None,
                      append_system_prompt: str | None = None) -> None:
    from openprogram.interfaces.cli.print_mode import print_events, print_progress
    from openprogram.interfaces.cli.print_mode import print_turn as _print_turn
    from openprogram.interfaces.cli.print_mode.print_session import PrintSessionError, resolve_target
    from openprogram.interfaces.cli.print_mode.worker_turn import resolve_worker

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
    fmt = output_format or "text"
    run = _print_turn.PrintRun(session_id=session_id or "", model=model, effort=effort,
                               permission_mode=permission_mode,
                               output_format=fmt, no_web=no_web, private=private,
                               max_turns=max_turns, max_budget_usd=max_budget_usd,
                               fallback_models=parsed_fallbacks,
                               allowed_tools=parsed_allowed,
                               disallowed_tools=parsed_disallowed,
                               append_system_prompt=append_system_prompt)
    stream = (print_events.Stream(partial=include_partial_messages)
              if fmt == "stream-json" else None)
    run.progress = print_progress.for_run(run, answer=response_format is None)
    try:
        with _print_turn.interrupt_on_terminate():
            try:
                target = resolve_target(
                    resume=None if new_session else session_id, continue_last=continue_last,
                    new_session_id=new_session_id, at=at)
            except PrintSessionError as exc:
                run.error = str(exc)
                if run.progress is not None:
                    run.progress.refuse_start(said(exc) + tr(".", "。"), "openprogram sessions list")
                else:
                    print(tr("[error] ", "[错误] ") + said(exc), file=sys.stderr)
                sys.exit(1)
            session_id = run.session_id = target.session_id
            if run.progress is not None:
                run.progress.start(project=print_progress.project_name(
                    target, bound=not no_project_binding))
            for requested_model in (
                *([model] if model else ()),
                *(parsed_fallbacks or ()),
            ):
                try:
                    _print_turn.use_model(requested_model)
                except _print_turn.ModelUnavailableError as exc:
                    provider = requested_model.partition("/")[0]
                    run.error = str(exc)
                    run.error_kind = exc.kind
                    if run.progress is not None:
                        run.progress.refuse_start(said(exc) + tr(".", "。"), f"openprogram providers status {provider}")
                        sys.exit(1)
                    print(
                        tr(f"[error] {exc}. Check the provider's credential "
                           f"(`openprogram providers status {provider}`) and the model id.",
                           f"[错误] {said(exc)}。请检查服务商的凭据"
                           f"（`openprogram providers status {provider}`）和模型 ID。"),
                        file=sys.stderr,
                    )
                    sys.exit(1)
            # A one-shot turn goes to the running worker when there is one:
            # the worker holds the App's browser, the channels and the
            # sessions the Web UI shows, none of which a runtime in this
            # process can reach. ``--standalone`` keeps it here.
            from openprogram.host.security.backend_endpoint import OwnerAuthError

            run.reply_deadline = _print_turn.print_stop.ReplyDeadline(wait_timeout)
            try:
                endpoint = None if standalone else resolve_worker()
            except OwnerAuthError:
                run.ended = _print_turn.ENDED_FAILED
                run.error_kind = "worker_unverified"
                run.error = "Could not verify this profile's Worker. No turn was submitted."
                _failed(run, tr(run.error, "无法验证此 profile 的 Worker，没有提交任何内容。"))
                sys.exit(1)
            if run.reply_deadline.expired():
                run.timed_out("Timed out before sending the request.")
                _failed(run, tr(run.error, "已超时，请求没有发送。"))
                sys.exit(1)
            if endpoint is not None and target.branch_from:
                _tell(run, tr("[note] a new branch from a message runs in this process (--standalone)",
                              "[说明] 从一条消息开始的新分支在当前进程中运行（--standalone）"))
                endpoint = None
            compact = None
            if text.lstrip().startswith("/"):
                from openprogram.runtime.conversation.turn_admission import local_commands

                compact = local_commands.compact_args(text)
            if compact is not None:
                run.transport = (_print_turn.TRANSPORT_WORKER if endpoint is not None
                                 else _print_turn.TRANSPORT_IN_PROCESS)
                if endpoint is not None:
                    _compact(run, session_id, compact, endpoint=endpoint)
                else:
                    from openprogram.runtime.conversation import side_work

                    with side_work.held():
                        _compact(run, session_id, compact, endpoint=None)
                return
            extra_controls = {
                **({"max_turns": max_turns} if max_turns is not None else {}),
                **({"max_budget_usd": max_budget_usd} if max_budget_usd is not None else {}),
                **({"fallback_models": parsed_fallbacks} if parsed_fallbacks else {}),
                **({"allowed_tools": parsed_allowed} if parsed_allowed is not None else {}),
                **({"disallowed_tools": parsed_disallowed} if parsed_disallowed is not None else {}),
                **({"append_system_prompt": append_system_prompt} if append_system_prompt else {}),
            }
            if endpoint is not None:
                run.transport = _print_turn.TRANSPORT_WORKER
                project_id = None
                if target.new and not no_project_binding:
                    from openprogram.state.store.project.project_store import working_directory_project

                    project_id = working_directory_project(os.getcwd())
                _print_oneshot_via_worker(
                    endpoint, session_id, text, response_format=response_format,
                    model=model, project_id=project_id, run=run, effort=effort,
                    permission_mode=permission_mode, branch_id=target.branch_id,
                    stream=stream, no_web=no_web, **({"private": True} if private else {}),
                    **extra_controls,
                )
                return
            run.transport = _print_turn.TRANSPORT_IN_PROCESS
            from openprogram.runtime.conversation import side_work

            with side_work.held(), _print_turn.recording_requests(run):
                _print_oneshot_in_process(
                    session_id, text, response_format=response_format, model=model,
                    run=run, effort=effort, permission_mode=permission_mode,
                    target=target, project_binding=not no_project_binding,
                    no_web=no_web, stream=stream, **extra_controls,
                )
    finally:
        # A stopped run's command is on its way out: from here until the
        # process ends a further signal is noted (``hold_signals``), and acted
        # on once the files are written (``leave_stopped``).
        run.stopped_by = _print_turn.stop_signal()
        stopped = run.ended == _print_turn.ENDED_CANCELLED or _print_turn.stopping()
        # A turn whose end the store refuses is still busy too: an ordinary
        # exit would wait for its thread.
        leaving = stopped or run.left_running
        if leaving:
            _print_turn.hold_signals()
        with contextlib.nullcontext() if leaving else _print_turn.signals_noted():
            _finish_output(run, stream, usage_file=usage_file,
                           transcript_file=transcript_file)
            if private:
                from openprogram.interfaces.cli.print_mode import print_private
                print_private.end(run)
        if leaving:
            _print_turn.leave_stopped(
                run, _print_turn.print_stop.stopped_exit_code(run.stopped_by) if stopped else 1)


def _finish_output(run, stream, *, usage_file: str | None,
                   transcript_file: str | None) -> None:
    """After the turn: the refused calls on stderr, the files, and the
    ``json`` record or the rest of the ``stream-json`` events on stdout."""
    import json as _json
    from openprogram.interfaces.cli.print_mode import print_events
    from openprogram.interfaces.cli.print_mode import print_turn as _print_turn

    events: list = []
    need_events = (
        bool(run.execution_id)
        and not (
            run.output_format == "text"
            and not usage_file
            and not transcript_file
            and run.tool_calls == 0
        )
    )
    if need_events:
        try:
            events = print_events.run_events(run)
        except Exception as exc:  # noqa: BLE001 - the reply is already out
            _log.warning("events of run %s unreadable", run.execution_id, exc_info=True)
            _tell(run, tr(f"[warning] the run's events could not be read: {exc}", f"[警告] 无法读取这次运行的事件：{exc}"))
    run.permission_denials = print_events.permission_denials(events)
    if run.progress is not None:
        run.progress.denials(events)
        run.progress.finish()
    else:
        for event in events:
            if event.get("type") == "permission_denied":
                print(print_events.denial_line(event), file=sys.stderr)
    if usage_file:
        try:
            _print_turn.write_usage_file(usage_file, run)
        except Exception as exc:  # noqa: BLE001 - the reply is already out
            print(tr(f"[warning] usage file not written: {exc}", f"[警告] 没有写入用量文件：{exc}"), file=sys.stderr)
    if transcript_file:
        try:
            _print_turn.write_transcript_file(transcript_file, run,
                                              events if run.execution_id else None)
        except Exception as exc:  # noqa: BLE001 - the reply is already out
            print(tr(f"[warning] transcript file not written: {exc}", f"[警告] 没有写入运行记录文件：{exc}"), file=sys.stderr)
    if run.output_format == "text":
        return
    try:
        record = {**_print_turn.usage_summary(run), "reply": run.reply,
                  "structured_output": run.structured_output}
    except Exception as exc:  # noqa: BLE001 - the record names what it could not read
        record = {"ended": run.ended, "error": run.error or str(exc),
                  **_print_turn.run_outcome(run), "session_id": run.session_id,
                  "reply": run.reply, "structured_output": run.structured_output}
    if stream is not None:
        stream.finish(run, events, record)
    else:
        _write_stdout_utf8(_json.dumps(record, ensure_ascii=False, default=str))


def run_cli_chat(oneshot: str | None = None,
                 resume: str | None = None,
                 tui: bool = True,
                 response_format=None,
                 no_alt_screen: bool = False,
                 screen_reader: bool = False,
                 private: bool = False,
                 model: str | None = None,
                 usage_file: str | None = None,
                 transcript_file: str | None = None,
                 effort: str | None = None,
                 **print_options) -> None:
    """Launch the terminal chat.

    ``oneshot`` runs one turn and exits (still persisted so it shows
    up in the sidebar of a later Web UI session). ``model``
    (``provider/id``) pins a new conversation's model for it, and
    ``usage_file`` receives the run's usage summary as JSON, and
    ``transcript_file`` its turn as JSON lines.

    ``resume`` picks up a prior session id under the current default
    agent instead of starting a fresh one. ``print_options`` are the other
    ``--print`` options (``_run_oneshot_held``). ``private`` starts the TUI
    with a private chat; a ``--print`` call deletes its conversation at its end.

    ``tui`` defaults True on every platform. Ink performs a real raw-input
    capability check at startup; unsupported terminals fall back to Rich.
    ``oneshot`` always uses the Rich path (one-shot doesn't render
    a TUI).
    """
    if print_options.get("input_format") == "stream-json":
        from openprogram.interfaces.cli.print_mode.stream_pipe import run_stream_pipe

        pipe_opts = {k: v for k, v in print_options.items() if k != "input_format"}
        code = run_stream_pipe(
            resume,
            initial_prompt=oneshot,
            new_session=not resume,
            response_format=response_format,
            model=model,
            usage_file=usage_file,
            transcript_file=transcript_file,
            effort=effort,
            **({"private": True} if private else {}),
            **pipe_opts,
        )
        if code:
            sys.exit(code)
        return

    if oneshot:
        pipe_opts = {k: v for k, v in print_options.items() if k != "input_format"}
        _run_oneshot(
            resume, oneshot, new_session=not resume,
            response_format=response_format, model=model, usage_file=usage_file,
            transcript_file=transcript_file, effort=effort,
            **({"private": True} if private else {}), **pipe_opts,
        )
        return

    import uuid as _uuid

    if resume:
        session_id = resume
    else:
        session_id = "local_" + _uuid.uuid4().hex[:10]

    # The Ink client talks to the worker over WebSocket and discovers the
    # default agent/model there.  Initialising a second provider runtime in
    # this short-lived launcher makes a Windows cold start do the expensive
    # work twice and delays worker startup long enough to look hung.
    # Initialise the in-process runtime only for one-shot/Rich execution, or
    # after Ink has genuinely failed and needs the fallback.
    console = None
    if tui:
        try:
            from openprogram.interfaces.cli.ink import run_ink_tui
            # A new conversation has nothing to load: the client names it with
            # its first message, as after /new.
            run_ink_tui(
                session_id=resume,
                no_alt_screen=no_alt_screen,
                screen_reader=screen_reader,
                private=private,
            )
            return
        except Exception as e:  # noqa: BLE001
            # cli.py:_maybe_redirect_for_tui() may have dup2'd stdout/stderr
            # to the profile's logs/ink-startup.log on POSIX. The fallback
            # REPL must restore them before it prints or prompts.
            from openprogram.interfaces.cli import application as _cli
            for std_fd, saved_attr in ((1, "_TUI_TTY_OUT"), (2, "_TUI_TTY_ERR")):
                saved = getattr(_cli, saved_attr, None)
                if saved is not None:
                    try:
                        os.dup2(saved, std_fd)
                    except OSError:
                        pass
            from openprogram.interfaces.cli.repl.console import ChatConsole
            console = ChatConsole()
            reason = f"{type(e).__name__}: {e}"
            console.print(
                tr(f"[yellow]TUI failed to start ({reason}); ", f"[yellow]终端界面未能启动（{reason}）；")
                + (tr("a private chat needs it.[/]", "私密对话需要它。[/]") if private
                   else tr("falling back to REPL.[/]", "改用纯文本聊天。[/]"))
            )
            if private:
                # The plain chat writes its conversation to disk.
                sys.exit(1)

    if console is None:
        from openprogram.interfaces.cli.repl.console import ChatConsole
        console = ChatConsole()

    # Provider detection probes 5+ providers (CLI binaries + API hosts)
    # on cold cache; that takes several seconds. Tell the user something
    # is happening so the TUI launch doesn't look frozen.
    with console.status(tr("Detecting providers…", "正在检测服务商…"), spinner="dots"):
        provider, rt = _repl_attr("_get_chat_runtime")()
    if rt is None:
        if not _repl_attr("_prompt_first_run_setup")(console):
            sys.exit(1)
        provider, rt = _repl_attr("_get_chat_runtime")()
        if rt is None:
            sys.exit(1)
    model_name = getattr(rt, "model", "?")

    from openprogram.runtime.agent_registry.builtin_agents import ensure_default_agent
    agent = ensure_default_agent()

    if resume:
        console.print(tr("[dim]↪ Resuming previous session.[/]", "[dim]↪ 继续之前的对话。[/]"))

    # Show the channels worker status without asking the user to start
    # anything: the primary thing this REPL does is chat. Channels are
    # an opt-in feature; we surface the status only if a worker is
    # already running so the user knows their bindings are live.
    try:
        from openprogram.operations.worker import current_worker_pid
        pid = current_worker_pid()
        if pid:
            console.print(
                tr(f"[dim]↪ channels worker running (PID {pid})  "
                   f"— bindings active (attach/detach in the Web UI)[/]",
                   f"[dim]↪ 渠道 worker 正在运行（PID {pid}），绑定有效（在网页界面中绑定或解除）[/]")
            )
    except Exception:
        # Informational banner only.
        _log.debug("channels worker status unavailable", exc_info=True)

    _repl_attr("_print_banner")(
        console, provider, model_name,
        agent_id=getattr(agent, "id", "") or "",
        session_id=session_id,
    )
    from openprogram.interfaces.cli.commands.conversations.project_folder import notice
    from openprogram.interfaces.cli.repl.handlers import _project_folder

    if left_out := notice(str(_project_folder(session_id)), "/trust"):
        console.print(left_out, style="yellow", markup=False)

    while True:
        try:
            user_input = console.input("\n[bold bright_blue]❯[/] ").strip()
        except (EOFError, KeyboardInterrupt):
            console.print(tr("\n[dim]Goodbye.[/]", "\n[dim]再见。[/]"))
            return
        if not user_input:
            continue
        if user_input.startswith("/"):
            if _repl_attr("_handle_slash")(
                user_input, console, rt,
                agent=agent, session_id=session_id,
            ):
                return
            continue
        # Stream the reply token-by-token to the terminal. The turn
        # function writes directly to stdout via ``rt.on_stream``; we
        # don't print again after it returns or the text would
        # duplicate. The returned ``reply`` is the canonical full
        # string — passed to TTS which needs the whole utterance.
        reply = _repl_attr("_run_turn_with_history")(
            agent, session_id, user_input, console=console,
        )
        # Fire-and-forget TTS; no-ops unless tts.provider is set.
        try:
            from openprogram.interfaces.speech.text_to_speech import speak
            speak(reply)
        except Exception:
            # TTS is optional; the reply is already printed.
            _log.debug("TTS failed for session %s", session_id, exc_info=True)
