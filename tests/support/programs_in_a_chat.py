"""A chat whose Agent uses Programs, each in its real process, with a model that plays a script.

usage: programs_in_a_chat.py <case> <way>

``way`` is how a Program is started: ``direct`` (the model calls it),
``program`` (through the ``program`` tool), ``code`` (the model's code, three
side by side) or ``form`` (the user, without a model).

``case`` is

- ``stop_deaf`` or ``stop_listening``: the user stops the turn while the
  Programs work, which look at the stop or do not;
- ``crash_deaf`` or ``crash_stepped``: the Worker and the Program die while
  the Program works, which keeps a record of its steps or does not. Run a
  second time on the same folder, the script is the Worker that starts next;
- ``pause_stepped``: the user pauses the turn while the Program works between
  its two steps, then lets it go on;
- what the user has said about the Program: ``plain``, ``plan``, ``deny``,
  ``declined``, ``allowed``.

Run as a file, because a Program's process imports the file again to find the
Program. The last line it prints is a JSON object with what happened.
"""
import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

from openprogram import Agent
from openprogram.host._platform.processes import process_alive
from openprogram.host.cancellation import check_cancelled
from openprogram.runtime.agent.durable_steps import step

# Windows knows no SIGKILL: os.kill ends a process there at once with any other signal.
KILL = getattr(signal, "SIGKILL", signal.SIGTERM)
END_IN_ORDER = """import contextlib, os, sys
for pid in sys.argv[2:]:
    with contextlib.suppress(OSError):
        os.kill(int(pid), int(sys.argv[1]))
"""

FOLDER = os.environ["PROGRAMS_IN_A_CHAT"]
PROGRAMS = ["deaf_report", "listening_report", "stepped_report", "short_report"]


def _note(tag: str, what: str) -> str:
    """Add ``what`` to the lines of the Program called with ``tag``, and the process it ran in."""
    with Path(FOLDER, f"{tag}.lines").open("a") as lines:
        lines.write(f"{what} {os.getpid()}\n")
    return what


def _lines(tag: str) -> list[tuple[str, int]]:
    """What the Program called with ``tag`` did, each with its process."""
    try:
        written = Path(FOLDER, f"{tag}.lines").read_text()
    except FileNotFoundError:
        return []
    return [(what, int(pid)) for what, pid in map(str.split, written.splitlines())]


class Reports(Agent):
    method_options = {
        "deaf_report": {"tool": True, "name": "deaf_report"},
        "listening_report": {"tool": True, "name": "listening_report"},
        "stepped_report": {"tool": True, "name": "stepped_report", "resumable": True},
        "short_report": {"tool": True, "name": "short_report", "unsafe_in": ("plan",)},
    }

    def deaf_report(self, tag: str) -> str:
        """Works for a minute and looks at no signal."""
        _note(tag, "started")
        for _ in range(600):
            time.sleep(0.1)
        return f"finished {tag}"

    def stepped_report(self, tag: str) -> str:
        """Two steps with some work between them."""
        step("first", _note, tag, "first")
        total = 0
        for _number in range(40_000_000):
            total = total + 1
        step("second", _note, tag, "second")
        return "both steps are done"

    def listening_report(self, tag: str) -> str:
        """Works for a minute and asks whether it was stopped."""
        _note(tag, "started")
        try:
            for _ in range(600):
                time.sleep(0.1)
                check_cancelled()
        except BaseException:
            _note(tag, "heard")
            raise
        return f"finished {tag}"

    def short_report(self, tag: str) -> str:
        """Writes one line."""
        return f"wrote {_note(tag, 'started')}"


reports = Reports()
for name in PROGRAMS:
    getattr(reports, name)


def _wait(condition, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


class Chat:
    """The conversation, its scripted model, and the turn or run under way."""

    def __init__(self, name: str, way: str, tags: list[str]) -> None:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.execution import default_control_service, default_store

        self.name, self.way, self.tags = name, way, tags
        self.db, self.store, self.control = default_db(), default_store(), default_control_service()
        self.read: list[str] = []
        self.next_request: dict | None = None
        self.execution_id = None
        self._play()

    def _call(self):
        from openprogram.models.providers.types import ToolCall

        if self.way == "direct":
            return ToolCall(id="t1", name=self.name, arguments={"tag": self.tags[0]})
        if self.way == "program":
            return ToolCall(id="t1", name="program", arguments={"program": self.name, "args": {"tag": self.tags[0]}})
        calls = ", ".join(f"({self.name!r}, {{'tag': {tag!r}}})" for tag in self.tags)
        return ToolCall(id="t1", name="ptc_execute", arguments={
            "code": f"print(await tools.batch([{calls}]))", "timeout_s": 60,
        })

    def _play(self) -> None:
        """Give every turn a model that calls the Programs, then says it is done."""
        from openprogram.models.providers.types import (
            AssistantMessage, EventDone, EventStart, Model, TextContent, Usage,
        )
        from openprogram.programs.tools.code import ptc_execute  # noqa: F401 - registers the tool
        from openprogram.runtime.conversation import turn_runtime

        model = Model(id="scripted", name="scripted", api="completion", provider="openai",
                      base_url="https://invalid.test/v1")
        turn_runtime._resolve_model = lambda profile, override=None: model
        turn_runtime._load_agent_profile = lambda agent_id: {
            "id": agent_id, "system_prompt": "be brief", "tools": [*PROGRAMS, "ptc_execute", "program"]}

        async def answer(_model, context, _options=None):
            read = {message.tool_call_id: "".join(getattr(part, "text", "") for part in message.content)
                    for message in context.messages if getattr(message, "role", "") == "toolResult"}
            if self.next_request is None:
                self.read = list(read.values())
            else:
                calls = [part for message in context.messages if getattr(message, "role", "") == "assistant"
                         for part in message.content if getattr(part, "type", "") == "toolCall"]
                self.next_request.update(calls=[[call.id, call.name, call.arguments] for call in calls], read=read)
            over = bool(read) or self.next_request is not None
            content, why = ([TextContent(text="done")], "stop") if over else ([self._call()], "toolUse")
            message = AssistantMessage(content=content, api="completion", provider="openai", model="scripted",
                                       stop_reason=why, usage=Usage(input=5, output=2), timestamp=0)
            yield EventStart(partial=message)
            yield EventDone(reason=why, message=message)

        run = turn_runtime._run_loop_blocking
        turn_runtime._run_loop_blocking = lambda **kw: run(**{**kw, "stream_fn": answer})

    def send(self, mode: str) -> None:
        """Send the message the model answers."""
        from openprogram.runtime.conversation.turn_admission import owner_turn

        self.db.create_session("chat", "main", title="Programs", permission_mode=mode)
        self.execution_id = owner_turn.start_owner_turn(
            "chat", "main", "go", on_event=lambda _frame: None, on_done=lambda _result: None)

    def start_from_form(self) -> None:
        from openprogram.interfaces.server import server
        from openprogram.interfaces.server.routes import chat

        server._broadcast = lambda _payload: None
        server.runtime_management._enabled_model_keys = lambda *a, **k: ["openai/scripted"]
        server.runtime_management._resolve_session_provider_model = lambda _conv: ("openai", "scripted")
        self.db.create_session("chat", "main", title="Programs", permission_mode="bypass")
        self.execution_id = chat.run_agent_method_call(self.name, {"tag": self.tags[0]}, "chat")["execution_id"]

    def ask_again(self) -> dict:
        """Send one more message; returns the calls in its request, and what the model reads of each."""
        from openprogram.runtime.conversation.turn_admission import owner_turn

        before, self.next_request = self.execution_id, {}
        self.execution_id = owner_turn.start_owner_turn(
            "chat", "main", "and now?", on_event=lambda _frame: None, on_done=lambda _result: None)
        assert _wait(self.over, 60), self.status()
        self.execution_id = before
        return self.next_request

    def status(self) -> str:
        return self.store.get_execution(self.execution_id).status.value

    def over(self) -> bool:
        return self.status() in {"completed", "failed", "cancelled"}

    def stop(self) -> None:
        asyncio.run(self.control.request_cancel(
            command_id="stop", execution_id=self.execution_id, actor={"kind": "user", "id": "local"},
            reason_code="cancel.user"))

    def pause_and_go_on(self) -> str:
        """Pause the turn, then continue it; returns its status in between."""
        def command(name: str) -> dict:
            return {"command_id": name, "execution_id": self.execution_id, "actor": {"kind": "user", "id": "local"},
                    "expected_version": self.store.get_execution(self.execution_id).status_version}

        asyncio.run(self.control.request_pause(**command("pause")))
        _wait(lambda: self.over() or self.status() == "paused", 60)
        between = self.status()
        if not self.over():
            asyncio.run(self.control.request_continue(**command("continue")))
        return between

    def answer_approval(self, allow: bool) -> bool:
        """Answer the approval the turn waits for; False when it asked for none."""
        from openprogram.runtime.execution.waits import DurableWaitStore

        waits = DurableWaitStore(self.store)
        if not _wait(lambda: self.over() or (self.status() == "paused" and waits.list_open(session_id="chat")), 60):
            raise TimeoutError(self.status())
        if self.over():
            return False
        [wait] = waits.list_open(session_id="chat")
        execution = self.store.get_execution(wait.execution_id)
        command = dict(command_id="answer", execution_id=wait.execution_id, expected_version=execution.status_version,
                       actor={"kind": "user", "id": "local", "surface": "web"}, wait_id=wait.wait_id,
                       generation=wait.claim_generation)
        asyncio.run(self.control.request_wait_answer(**command, answer={"answer": "允许", "scope": "once"})
                    if allow else self.control.request_wait_decline(**command))
        return True

    def records(self) -> dict[str, str]:
        """How each Program's record ended, by the Program's tag."""
        self.db.invalidate_cache("chat")
        return {node.input["tag"]: node.metadata.get("status") for node in self.db.get_nodes("chat")
                if node.is_code() and node.name == self.name}


def stopped(name: str, way: str) -> dict:
    tags = ["a", "b", "c"] if way == "code" else ["a"]
    chat = Chat(name, way, tags)
    chat.start_from_form() if way == "form" else chat.send("bypass")
    assert _wait(lambda: all(map(_lines, tags)), 60), chat.status()
    working = [_lines(tag)[0][1] for tag in tags]
    asked_at = time.monotonic()
    chat.stop()
    _wait(lambda: chat.over() and not any(map(process_alive, working)), 15)
    seconds = time.monotonic() - asked_at
    left = [pid for pid in working if process_alive(pid)]
    _wait(lambda: "running" not in chat.records().values(), 10)
    for pid in left:
        os.kill(pid, KILL)
    return {"seconds": seconds, "still working": len(left), "execution": chat.status(), "records": chat.records(),
            "heard": [tag for tag in tags if _lines(tag)[-1][0] == "heard"],
            "next turn": None if way == "form" else chat.ask_again()}


def crashed(name: str, way: str) -> dict:
    """Die while the Program works; or, with a dead Worker's turn in the folder, be the next Worker."""
    from openprogram.runtime.execution.projections.dag import reconcile_interrupted_runs
    from openprogram.runtime.execution.recovery.restart import reconcile

    began = time.time()
    chat, cut_off = Chat(name, way, ["a"]), Path(FOLDER, "cut off")
    if not cut_off.exists():
        chat.send("bypass")
        steps = chat.store.function_steps(chat.execution_id)
        assert _wait(lambda: _lines("a") and not steps.unresolved(), 60), chat.status()
        cut_off.write_text(chat.execution_id)
        # By another process, the Worker first: one that lives a moment longer sees its Program end and goes on.
        subprocess.Popen([sys.executable, "-c", END_IN_ORDER, str(int(KILL)), str(os.getpid()), str(_lines("a")[0][1])],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(60)
    chat.execution_id = cut_off.read_text()
    chat.control.recover_startup()
    reconcile_interrupted_runs(left_before=began)
    left = chat.records()
    reconcile(SimpleNamespace(_execution_store=chat.store, _execution_control=chat.control))
    _wait(lambda: chat.over() or chat.records() == {"a": "running"}, 30)
    # A Worker looks for what was left while the turns that go on are at work.
    reconcile_interrupted_runs(left_before=began)
    _wait(chat.over, 30)
    return {"did": [what for what, _pid in _lines("a")], "execution": chat.status(), "read": chat.read,
            "left": left, "records": chat.records(), "next turn": chat.ask_again()}


def paused(name: str, way: str) -> dict:
    chat = Chat(name, way, ["a"])
    chat.send("bypass")
    steps = chat.store.function_steps(chat.execution_id)
    assert _wait(lambda: _lines("a") and not steps.unresolved(), 60), chat.status()
    between = chat.pause_and_go_on()
    _wait(lambda: chat.over() or chat.records() == {"a": "running"}, 60)
    at_work = chat.records()
    assert _wait(chat.over, 60), chat.status()
    return {"did": [what for what, _pid in _lines("a")], "between": between, "execution": chat.status(),
            "at work": at_work, "records": chat.records(), "read": chat.read, "next turn": chat.ask_again()}


def permitted(case: str, way: str) -> dict:
    from openprogram.runtime.permissions import rule
    from openprogram.runtime.permissions.modes import PermissionRules

    chat = Chat("short_report", way, ["a"])
    if case == "deny":
        rule.load_merged_rules = lambda *a, **k: PermissionRules(allow=[], deny=["short_report"], ask=[])
    chat.send({"plan": "plan", "declined": "ask", "allowed": "ask"}.get(case, "bypass"))
    asked = chat.answer_approval(case == "allowed") if case in {"declined", "allowed"} else False
    assert _wait(chat.over, 60), chat.status()
    return {"ran": bool(_lines("a")), "asked": asked, "execution": chat.status(), "read": chat.read,
            "next turn": chat.ask_again()}


if __name__ == "__main__":
    import openprogram.programs  # noqa: F401 - the registry
    import openprogram.runtime.conversation  # noqa: F401 - the engine

    case, way = sys.argv[1:]
    threading.Timer(100, lambda: os._exit(3)).start()
    what, _, report = case.partition("_")
    happened = {"stop": stopped, "crash": crashed, "pause": paused}.get(what)
    result = happened(f"{report}_report", way) if happened else permitted(case, way)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    os._exit(0)
