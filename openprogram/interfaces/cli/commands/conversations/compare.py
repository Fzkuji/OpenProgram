"""``openprogram compare``: one message to two to four models.

The Worker runs the turns, as it does for the Web composer: this command
sends the ``chat`` command with ``compare``, then asks for the state of the
comparison until no model is answering. The state is stored, so a Worker that
restarts meanwhile is only asked again. One reply is taken over with
``--take``; the others stay as branches of the conversation.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import time
import uuid
from typing import Any

from openprogram.host._platform.language import read, said, tr
from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json

#: How often the state is asked for while models answer.
_POLL_S = 1.0
#: How long one question to the Worker may take.
_REPLY_S = 60.0
#: How long the Worker may stay away before the command gives up on it.
_AWAY_S = 120.0
#: How long a stop waits for the models to end.
_STOP_S = 15.0
#: How long a stop looks for a message the Worker had not confirmed yet.
_UNCONFIRMED_S = 5.0


class _Refused(Exception):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


class _Worker:
    """One connection, made again when it closes."""

    def __init__(self) -> None:
        self.ws: Any = None

    def close(self) -> None:
        if self.ws is not None:
            with contextlib.suppress(Exception):
                self.ws.close()
            self.ws = None

    def connect(self) -> Any:
        from openprogram.interfaces.cli.print_mode.worker_turn import _open, resolve_worker

        if self.ws is None:
            endpoint = resolve_worker()
            if endpoint is None:
                raise ConnectionError(tr("OpenProgram is not running.", "OpenProgram 未运行。"))
            self.ws = _open(endpoint)
        return self.ws

    def frames(self, seconds: float):
        """The frames that come within ``seconds``."""
        until = time.monotonic() + seconds
        while (left := until - time.monotonic()) > 0:
            try:
                raw = self.ws.recv(timeout=min(left, 0.5))
            except TimeoutError:
                continue
            with contextlib.suppress(ValueError):
                frame = json.loads(raw)
                if isinstance(frame, dict):
                    yield frame, frame["data"] if isinstance(frame.get("data"), dict) else {}

    def ask(self, action: str, reply: str, **fields: Any) -> dict[str, Any]:
        """The answer to one question; :class:`_Refused` with its reason."""
        ws, request_id = self.connect(), uuid.uuid4().hex
        ws.send(json.dumps({"action": action, "request_id": request_id, **fields}))
        for frame, data in self.frames(_REPLY_S):
            if (data.get("request_id") or frame.get("request_id")) != request_id:
                continue
            if frame.get("type") == reply and data.get("ok"):
                return data
            why = data.get("error") or data.get("message") or frame.get("error")
            raise _Refused(str(tr(why or "The Worker refused it.",
                                  data.get("message_zh") or data.get("error_zh") or why or "Worker 拒绝了请求。")),
                           str(data.get("code") or ""))
        raise _Refused(tr("The Worker did not answer in time.", "Worker 没有及时响应。"), "timeout")

    def send(self, session_id: str, text: str, compare: dict[str, Any], new: bool) -> str:
        """Send the message; the id it is stored with."""
        from openprogram.interfaces.cli.print_mode.worker_turn import _client_identity
        from openprogram.interfaces.send_refusal import send_answer

        request_id = uuid.uuid4().hex
        command: dict[str, Any] = {
            "action": "chat", "text": text, "session_id": session_id, "client_request_id": request_id,
            "request_id": request_id, "client": _client_identity(), "compare": compare,
            # Nobody is asked: the tools are off or only read.
            "interaction": "non-interactive",
        }
        if new:
            from openprogram.state.store.project.project_store import working_directory_project

            command["project_id"] = working_directory_project(os.getcwd())
        self.connect().send(json.dumps(command))
        for frame, data in self.frames(_REPLY_S):
            if frame.get("type") == "chat_ack" and data.get("client_request_id") == request_id:
                return str(data.get("msg_id"))
            answer = send_answer(frame, session_id=session_id, request_id=request_id, client_request_id=request_id)
            if answer is not None:
                raise _Refused(tr(getattr(answer, "message", ""), getattr(answer, "message_zh", ""))
                               or tr(f"The message was not sent ({answer.code}).", f"消息未发送（{answer.code}）。"), answer.code)
            if frame.get("type") == "chat_response" and data.get("type") == "error" and data.get("session_id") == session_id:
                raise _Refused(str(read(data, "content") or read(data, "error") or tr("The message was not sent.", "消息未发送。")),
                               str(data.get("code") or ""))
        raise _Refused(tr("The Worker did not confirm the message; it may still have it.",
                          "Worker 没有确认收到消息；消息可能已经送达。"), "timeout")


def _column(text: str) -> dict[str, str]:
    """``provider/model`` or ``provider/model=effort``."""
    model, _, effort = text.partition("=")
    return {"model": model.strip(), **({"effort": effort.strip()} if effort.strip() else {})}


def _estimate_line(options: dict[str, Any], columns: list[dict[str, Any]], text: str) -> tuple[dict[str, Any], str]:
    from openprogram.runtime.context.token_accounting.tokens import estimate_message_tokens
    from openprogram.runtime.conversation.comparison import estimate

    read = int(options.get("context_tokens") or 0) + estimate_message_tokens({"role": "user", "content": text})
    found = estimate(options.get("models") or [], columns, read)
    charged = len(columns) - found["included"] - found["unknown"]
    parts = [tr(f"about {_usd(found['usd'])}", f"约 {_usd(found['usd'])}") if charged else "",
             tr(f"{found['included']} covered by a plan", f"{found['included']} 个在套餐内") if found["included"] else "",
             tr(f"{found['unknown']} without a known price", f"{found['unknown']} 个价格未知") if found["unknown"] else ""]
    return found, tr(", ", "，").join(part for part in parts if part)


def _usd(cost: float) -> str:
    return "$0" if not cost else f"${cost:.{4 if cost < 0.01 else 3 if cost < 1 else 2}f}" if cost >= 0.0001 else "<$0.0001"


def _name(column: dict[str, Any]) -> str:
    return f"{column.get('name') or column['model']}{' (' + column['effort'] + ')' if column.get('effort') else ''}"


def _problem(columns: list[dict[str, Any]], models: list[dict[str, Any]], *, named: bool) -> str | None:
    """Why these models cannot be compared, said before anything is sent or estimated."""
    if not models:
        return tr("No model is enabled.", "没有启用的模型。")
    if named and not 2 <= len(columns) <= 4:
        return tr("Name two to four models: --model PROVIDER/MODEL, once for each.",
                  "请指定两到四个模型：每个模型使用一次 --model PROVIDER/MODEL。")
    if len(columns) < 2:
        return tr("Only one model is enabled, and it has one thinking effort. Enable another one to compare.",
                  "只启用了一个模型，而且它只有一种思考强度。请再启用一个模型以便比较。")
    return None


_WORDS = {"done": ("", ""), "running": ("answering", "正在回答"), "failed": ("failed", "失败"), "stopped": ("stopped", "已停止"),
          "interrupted": ("interrupted", "已中断"), "not_started": ("not started", "未开始"),
          "gone": ("no longer in this conversation", "已不在此对话中")}


def _facts(column: dict[str, Any]) -> str:
    from openprogram.interfaces.cli.print_mode.print_progress import _tokens as count

    tokens = column.get("tokens")
    seconds = (column.get("finished_at") or time.time()) - column["started_at"] if column.get("started_at") else None
    cost = (tr("covered by your plan", "在套餐内") if column.get("included")
            else tr("price unknown", "价格未知") if column.get("cost_usd") is None else _usd(column["cost_usd"])) if tokens else ""
    return " · ".join(part for part in (
        tr(*_WORDS.get(column["status"], (column["status"], column["status"]))),
        terminal.clock(seconds) if seconds is not None else "",
        tr(f"{count(tokens['input'])} in, {count(tokens['output'])} out",
           f"输入 {count(tokens['input'])}，输出 {count(tokens['output'])}") if tokens else "", cost,
    ) if part)


def _write_column(column: dict[str, Any], place: int) -> None:
    from openprogram.interfaces.cli.chat import _write_stdout_utf8

    pen = terminal.style()
    _write_stdout_utf8(f"{pen.bold(f'[{place}] {_name(column)}')}  {pen.dim(pen.plain(_facts(column)))}")
    text = str(column.get("text") or "").strip()
    if text:
        _write_stdout_utf8(text)
    if column.get("error"):
        _write_stdout_utf8(f"{pen.mark('failed')} {read(column, 'error')}")
    _write_stdout_utf8("")


def _state(worker: _Worker, session_id: str, message_id: str | None) -> dict[str, Any]:
    """The comparison now, waiting for a Worker that is away."""
    from websockets.exceptions import ConnectionClosed

    from openprogram.interfaces.cli.print_mode.worker_turn import WorkerTurnError

    until = time.monotonic() + _AWAY_S
    while True:
        try:
            fields = {"message_id": message_id} if message_id else {}
            return worker.ask("compare_state", "compare_state", session_id=session_id, texts=True, **fields)["comparison"]
        except (ConnectionClosed, OSError, WorkerTurnError) as exc:
            worker.close()
            if time.monotonic() >= until:
                raise _Refused(tr(f"The connection to OpenProgram was lost: {exc}", f"与 OpenProgram 的连接已断开：{exc}"),
                               "disconnected") from exc
            time.sleep(_POLL_S)


def _follow(worker: _Worker, session_id: str, message_id: str, write, only: int | None = None) -> dict[str, Any]:
    """Wait for every model, or for column ``only``; ``write`` is given each as it ends."""
    written: set[int] = set()
    with terminal.Live() as live:
        while True:
            comparison = _state(worker, session_id, message_id)
            followed = [index for index in range(len(comparison["columns"])) if only in (None, index)]
            ended = [index for index in followed if comparison["columns"][index]["status"] != "running"]
            for index in ended:
                if index not in written:
                    written.add(index)
                    with live.aside():
                        write(comparison["columns"][index], index + 1)
            waiting = [comparison["columns"][index] for index in followed if index not in ended]
            if not waiting:
                return comparison
            live.show(tr("Waiting for ", "正在等待 ") + tr(", ", "、").join(_name(column) for column in waiting))
            time.sleep(_POLL_S)


def _sent(worker: _Worker, session_id: str, before: str | None) -> str | None:
    """The comparison the Worker began for a message whose confirmation was not
    waited for; ``before`` was the newest one until then."""
    until = time.monotonic() + _UNCONFIRMED_S
    while time.monotonic() < until:
        with contextlib.suppress(_Refused):
            found = _state(worker, session_id, None)["id"]
            if found != before:
                return found
        time.sleep(0.2)
    return None


def _stop(worker: _Worker, session_id: str, message_id: str) -> dict[str, Any] | None:
    """Stop what still runs, and the state once it has ended."""
    with contextlib.suppress(_Refused, OSError):
        worker.ask("compare_stop", "compare_stopped", session_id=session_id, message_id=message_id)
        until = time.monotonic() + _STOP_S
        while True:
            comparison = _state(worker, session_id, message_id)
            if time.monotonic() >= until or all(column["status"] != "running" for column in comparison["columns"]):
                return comparison
            time.sleep(0.3)
    return None


def _again(worker: _Worker, session_id: str, place: int, models: list[str] | None, as_json: bool) -> int:
    """Ask one model again, or another one in its place, and wait for it."""
    comparison = _state(worker, session_id, None)
    if not 1 <= place <= len(comparison["columns"]):
        return emit_error(tr(f"--again is 1 to {len(comparison['columns'])}.",
                             f"--again 的取值范围是 1 到 {len(comparison['columns'])}。"), as_json=as_json, code=2)
    if len(models or ()) > 1:
        return emit_error(tr("--again takes at most one --model.", "--again 最多接受一个 --model。"), as_json=as_json, code=2)
    worker.ask("compare_retry", "compare_retried", session_id=session_id, message_id=comparison["id"], column=place - 1,
               **(_column(models[0]) if models else {}))
    return _wait_for(worker, session_id, comparison["id"], as_json, only=place - 1)


def _wait_for(worker: _Worker, session_id: str, message_id: str | None, as_json: bool, *, only: int | None = None,
              in_chat: bool = False, before: str | None = None) -> int:
    """Print the replies as they end; Ctrl+C stops the models first. Without
    ``message_id`` the message was sent and the stop came before its confirmation."""
    write = (lambda *_: None) if as_json else _write_column
    try:
        if message_id is None:
            raise KeyboardInterrupt
        comparison = _follow(worker, session_id, message_id, write, only)
    except KeyboardInterrupt:
        with contextlib.suppress(_Refused, OSError):
            message_id = message_id or _sent(worker, session_id, before)
        stopped = _stop(worker, session_id, message_id) if message_id else None
        if as_json and stopped is not None:
            emit_json({"session_id": session_id, **stopped})
        else:
            terminal.say("idle" if stopped else "failed", tr("Stopped.", "已停止。") if stopped
                         else tr("The stop is not confirmed; the models may still be answering.", "未能确认停止；模型可能仍在回答。"),
                         hint="" if in_chat else f"openprogram compare --session {session_id}", stream=sys.stderr)
        raise
    if as_json:
        emit_json({"session_id": session_id, **comparison})
    elif any(column["status"] not in ("failed", "not_started") for column in comparison["columns"]):
        terminal.say("idle", tr("Go on from one reply:", "选择一个回复继续："),
                     hint="/compare take N" if in_chat else f"openprogram compare --session {session_id} --take N", stream=sys.stderr)
    return _exit_code(comparison if only is None else {"columns": [comparison["columns"][only]]})


def _exit_code(comparison: dict[str, Any]) -> int:
    """0 when every model replied, 1 when one did not."""
    return 0 if all(column["status"] == "done" for column in comparison["columns"]) else 1


def _take(worker: _Worker, session_id: str, place: int, as_json: bool) -> int:
    comparison = _state(worker, session_id, None)
    if not 1 <= place <= len(comparison["columns"]):
        return emit_error(tr(f"--take is 1 to {len(comparison['columns'])}.",
                             f"--take 的取值范围是 1 到 {len(comparison['columns'])}。"), as_json=as_json, code=2)
    column = comparison["columns"][place - 1]
    worker.ask("compare_take", "compare_taken", session_id=session_id, message_id=comparison["id"], column=place - 1)
    if as_json:
        emit_json({"session_id": session_id, "taken": place, "model": column["model"], "effort": column.get("effort")})
    else:
        terminal.say("done", tr(f"The conversation goes on from the reply of {_name(column)}. The others stay as branches.",
                                f"对话将从 {_name(column)} 的回复继续。其他回复保留为分支。"),
                     hint=f"openprogram --resume {session_id}")
    return 0


def dispatch_compare(args, _parser) -> int:
    from openprogram.interfaces.cli.print_mode import print_stop

    worker = _Worker()
    try:
        with print_stop.interrupt_on_terminate():
            return _run(worker, args)
    except KeyboardInterrupt:
        return print_stop.stopped_exit_code(print_stop.stop_signal())
    except (_Refused, ConnectionError) as exc:
        return emit_error(said(exc), as_json=args.json)
    except Exception as exc:  # noqa: BLE001 - said like any other failure
        from websockets.exceptions import ConnectionClosed

        from openprogram.interfaces.cli.print_mode.worker_turn import WorkerTurnError

        if not isinstance(exc, (WorkerTurnError, ConnectionClosed)):
            raise
        return emit_error(said(exc), as_json=args.json)
    finally:
        worker.close()


def _run(worker: _Worker, args) -> int:
    from openprogram.interfaces.cli.print_mode.print_input import PromptInputError, resolve_prompt
    from openprogram.interfaces.cli.print_mode.worker_turn import resolve_worker

    as_json, session_id = args.json, args.session
    in_chat, again = getattr(args, "in_chat", False), getattr(args, "again", None)
    if again is not None:
        if not session_id or args.message is not None or args.take is not None:
            return emit_error(tr("--again needs --session ID, and neither a message nor --take.",
                                 "--again 需要 --session ID，且不能同时给出消息或 --take。"), as_json=as_json, code=2)
        if resolve_worker() is None:
            return emit_error(tr("OpenProgram is not running.", "OpenProgram 未运行。"), as_json=as_json, hint="openprogram restart")
        return _again(worker, session_id, again, args.models, as_json)
    if (args.take is not None or args.message is None) and session_id and not args.models:
        if resolve_worker() is None:
            return emit_error(tr("OpenProgram is not running.", "OpenProgram 未运行。"), as_json=as_json, hint="openprogram restart")
        if args.take is not None:
            return _take(worker, session_id, args.take, as_json)
        # Without a message: what became of the newest comparison.
        comparison = _state(worker, session_id, None)
        if as_json:
            emit_json({"session_id": session_id, **comparison})
        else:
            for place, column in enumerate(comparison["columns"], 1):
                _write_column(column, place)
        return _exit_code(comparison)
    if args.take is not None:
        return emit_error(tr("--take needs the conversation: --session ID", "--take 需要指定对话：--session ID"), as_json=as_json, code=2)
    try:
        text = resolve_prompt(args.message)
    except PromptInputError as exc:
        # What misses is a message here, not the prompt of --print.
        chinese = "compare 需要一条消息：请直接写出，或通过管道传入" if "--print" in str(exc) else said(exc)
        return emit_error(tr(str(exc).replace("--print needs a prompt", "compare needs a message"), chinese),
                          as_json=as_json, code=2)
    if resolve_worker() is None:
        return emit_error(tr("OpenProgram is not running.", "OpenProgram 未运行。"), as_json=as_json, hint="openprogram restart")

    named = [_column(item) for item in args.models or ()]
    # A model named here need not be enabled; one that is not there is refused with its reason.
    options = worker.ask("compare_options", "compare_options", **({"session_id": session_id} if session_id else {}),
                         **({"columns": named} if named else {}))
    if session_id and not in_chat and not options.get("stored", True):
        return emit_error(tr(f"No conversation {session_id}.", f"没有对话 {session_id}。"), as_json=as_json, code=2, hint="openprogram sessions list")
    columns = named or options["columns"]
    problem = _problem(columns, options.get("models") or [], named=bool(named))
    if problem:
        return emit_error(problem, as_json=as_json, code=2 if named else 1,
                          hint="openprogram providers list" if options.get("models") else "openprogram providers setup")
    tools = {"none": "none", "read-only": "read_only", None: options["tools"]}[args.tools]
    found, line = _estimate_line(options, columns, text)
    called = {row["model"]: row["name"] for row in options.get("models") or []}
    names = tr(", ", "、").join(_name({**column, "name": called.get(column["model"])}) for column in columns)
    if args.estimate:
        if as_json:
            emit_json({"columns": columns, "tools": tools, "estimate": found})
        else:
            print(tr(f"{names}: {line}", f"{names}：{line}"))
        return 0
    if not as_json:
        terminal.say("idle", tr(f"{names}: {line}; {'read-only tools' if tools == 'read_only' else 'no tools'}",
                                f"{names}：{line}；{'只读工具' if tools == 'read_only' else '不使用工具'}"), stream=sys.stderr)

    new = not session_id or not options.get("stored", True)
    session_id = session_id or f"local_{uuid.uuid4().hex[:10]}"
    before = None
    if not new:
        # So that a stop before the confirmation finds this message and not the one before.
        with contextlib.suppress(_Refused):
            before = _state(worker, session_id, None)["id"]
    try:
        message_id = worker.send(session_id, text, {"columns": columns, "tools": tools}, new)
    except KeyboardInterrupt:
        message_id = None
    return _wait_for(worker, session_id, message_id, as_json, in_chat=in_chat, before=before)


__all__ = ["dispatch_compare"]
