"""The agent's commands and subtasks on another computer (``device`` of ``bash`` and ``agent``)."""
from __future__ import annotations

import os
import threading
from types import SimpleNamespace

import httpx
import pytest

from openprogram.host.cancellation import Cancelled, cancel_scope
from openprogram.operations.own_computers.computer import Away
from openprogram.programs.tools import paired_computer
from tests.support.own_computers import computers, pair


def there(calls: list[dict]) -> list[dict]:
    """``bash`` and ``write_stdin`` of one conversation, with what they answered."""
    from openprogram.programs.tools.files.bash.bash import _run_there
    from openprogram.programs.tools.files.write_stdin import DESCRIPTION  # noqa: F401 -- the tool is loaded
    from openprogram.programs._host import runtime
    from openprogram.runtime.execution.run_control import as_conversation

    answers: list[dict] = []

    def work() -> None:
        for call in calls:
            if "command" in call:
                found = _run_there(call["device"], call["command"], call.get("workdir"), call.get("yield", 20_000), False, None, None)
            else:
                from openprogram.programs.tools.files.bash.bash import session_result
                found = session_result(paired_computer.write(answers[-1]["id"], call["chars"], 250))
            answers.append({"text": found.content[0].text, "error": bool(found.is_error), "id": found.details.get("session_id")})

    as_conversation("here", work)
    return answers


def cancelled(device: str, command: str) -> str:
    stop = threading.Event()
    threading.Timer(1.0, stop.set).start()
    with cancel_scope(stop):
        return paired_computer.run_command(device, command, workdir=None, tty=False, title=None, yield_time_ms=30_000).text()


def rule(text: str) -> None:
    from openprogram.state.user import config
    config.update_config(lambda raw: raw.setdefault("tools", {}).update(permission_rules={"deny": [text]}))


def offered() -> dict:
    from openprogram.programs._host.runtime import current_tool, get
    return {name: [current_tool(get(name)).description.count("Laptop"), "device" in current_tool(get(name)).parameters["properties"]]
            for name in ("bash", "agent")}


@pytest.mark.skipif(os.name == "nt", reason="the commands are for a POSIX shell")
def test_a_command_runs_there_goes_on_there_and_ends_with_the_turn(tmp_path):
    with computers(tmp_path, "Studio", "Laptop") as (studio, laptop):
        assert studio.call(offered) == {"bash": [0, False], "agent": [0, False]}
        # Connected with this computer only: commands need the pairing, not that it is the person's own.
        other = pair(studio, laptop, mine=False, there=False)
        assert studio.call(offered) == {"bash": [1, True], "agent": [1, True]}
        (laptop.home / "work").mkdir()

        done, failed, denied = studio.call(there, [
            {"device": "laptop", "command": "printf '%s' \"$HOME\"; pwd"},
            {"device": other, "command": "pwd; exit 3", "workdir": "~/work"},
            {"device": "elsewhere", "command": "true"}])
        assert str(laptop.home) in done["text"] and "exited with code 0" in done["text"] and not done["error"]
        assert str(laptop.home / "work") in failed["text"] and "exited with code 3" in failed["text"] and failed["error"]
        assert denied["error"] and "Laptop" in denied["text"]

        running, ended = studio.call(there, [
            {"device": other, "command": "echo up; while :; do sleep 1; done", "yield": 1000}, {"chars": "\x03"}])
        assert running["id"].startswith(f"{other}/") and "up" in running["text"]
        assert ended["id"] == running["id"]

        assert "the command was stopped" in studio.call(cancelled, other, "sleep 60")

        laptop.call(rule, "Bash(touch:*)")
        refused, = studio.call(there, [{"device": other, "command": "touch made"}])
        assert refused["error"] and "Bash(touch:*)" in refused["text"] and not (laptop.home / "made").exists()


class _Laptop:
    """What the other computer answers to the requests of a subtask."""

    id, name = "laptop", "Laptop"

    def __init__(self, watched: list) -> None:
        self.asked: list[tuple[str, dict]] = []
        self.watched = watched

    def ask(self, _method: str, path: str, body: dict) -> dict:
        action = path.rpartition("/")[2]
        self.asked.append((action, body))
        if action == "watch":
            said = self.watched.pop(0)
            if isinstance(said, Exception):
                raise said
            return said
        return {"new": {"id": "conv"}, "send": {"execution_id": "job"}, "stop": {}}[action]


@pytest.fixture
def subtask(monkeypatch):
    monkeypatch.setattr(paired_computer, "_caller", lambda: "auto")
    monkeypatch.setattr(paired_computer, "STEP_SECONDS", 0)

    def run(watched: list, **changed) -> tuple[str, _Laptop]:
        laptop = _Laptop(watched)
        monkeypatch.setattr(paired_computer, "_computer", lambda _device: laptop)
        wanted = dict(title="Tests", agent="", harness="", folder="~/work", conversation="", generations=1)
        return paired_computer.run_subtask("laptop", "Run the tests.", **{**wanted, **changed}), laptop

    return run


def test_a_subtask_is_a_conversation_there_and_its_reply_the_result(subtask):
    away = Away("offline", "away for a moment")
    said, laptop = subtask([{"status": "timeout"}, away, {"status": "idle", "reply": "All pass."}])
    assert said == "[agent on Laptop conversation=conv]\n\nAll pass."
    (_, made), (_, sent), *_ = laptop.asked
    assert made["cwd"] == "~/work" and made["permission_mode"] == "auto", "asked there as often as here"
    assert (sent["to"], sent["message"], sent["wait"], sent["generations"]) == ("conv", "Run the tests.", False, 1)

    said, laptop = subtask([{"status": "idle", "failed": True, "reason": "no sign-in"}], conversation="conv")
    assert said.startswith("[agent error]") and "no sign-in" in said and [name for name, _ in laptop.asked] == ["send", "watch"]


def test_a_worker_answers_the_requests_of_a_subtask(tmp_path, monkeypatch):
    from openprogram.runtime.jobs.runner.shared import shutdown_runner
    from tests.support.live_worker import Say, live_worker

    monkeypatch.setattr("openprogram.host.worker.lock.is_held_by", lambda _pid: True)      # its jobs start
    # The scripted model has no price.
    monkeypatch.setattr("openprogram.state.facts.execution.current_job_resource_context", lambda: None)
    with live_worker(tmp_path) as worker:
        def ask(method: str, path: str, body: dict) -> dict:
            answer = httpx.request(method, worker.url + path, json=body, timeout=30, trust_env=False,
                                   headers={"Authorization": f"Bearer {worker.token}"})
            if answer.status_code != 200:
                raise Away("refused", answer.json()["error"])
            return answer.json()

        monkeypatch.setattr(paired_computer, "_caller", lambda: "auto")
        monkeypatch.setattr(paired_computer, "_computer", lambda _device: SimpleNamespace(name="Laptop", ask=ask))
        wanted = dict(title="Tests", harness="", folder=str(tmp_path), generations=1)
        with pytest.raises(Away, match="Nobody"):
            paired_computer.run_subtask("laptop", "Run the tests.", agent="Nobody", conversation="", **wanted)

        worker.model.reply(Say("All pass."))
        said = paired_computer.run_subtask("laptop", "Run the tests.", agent="Reviewer", conversation="", **wanted)
        head, _, reply = said.partition("\n\n")
        conversation = head.rpartition("=")[2].rstrip("]")
        assert "All pass." in reply, said
        from openprogram.runtime.context.session_database import default_db
        assert default_db().get_session(conversation)["agent_id"] == "reviewer", "found by its name"

        worker.model.reply(Say("Fixed."))
        assert "Fixed." in paired_computer.run_subtask("laptop", "Fix it.", agent="", conversation=conversation, **wanted)

        assert worker.model.calls == 2, "no conversation there is told of it"

        # The model has no answer left: why it failed is said here.
        failed = paired_computer.run_subtask("laptop", "Go on.", agent="", conversation=conversation, **wanted)
        assert failed.startswith("[agent error]") and "unexpected model call" in failed
        shutdown_runner()


def test_stopping_the_turn_stops_the_subtask_there(monkeypatch):
    stop, laptop = threading.Event(), _Laptop([{"status": "timeout"}])
    laptop_ask = laptop.ask
    monkeypatch.setattr(laptop, "ask", lambda *request: (laptop_ask(*request), stop.set())[0])
    with cancel_scope(stop), pytest.raises(Cancelled):
        paired_computer._ended(laptop, "job")
    assert laptop.asked == [("watch", {"target": "job", "timeout": paired_computer.STEP_SECONDS}), ("stop", {"target": "job"})]
