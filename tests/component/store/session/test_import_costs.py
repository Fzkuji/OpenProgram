"""What it costs to follow another agent's reply as it is written: what was added to it, whatever it holds already.

The limits are those of docs/reference/design/runtime/session/external-import.html."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from openprogram.state.store import SessionStore
from openprogram.state.store.record import close_all
from openprogram.state.store.record import record as records
from openprogram.state.store.session.external_import import bring, claude_code, codex
from openprogram.state.store.session.external_import.claude_live import LiveTranscripts
from openprogram.state.store.session.external_import.codex_live import LiveRollouts
from openprogram.state.store.session.external_import.followed import Followed
from openprogram.state.store.session.external_import.model import CLAUDE_CODE, CODEX
from tests.support.record_costs import Counted

RESULT = "a line of what the command printed\n" * 30


class Claude:
    """A Claude Code transcript with one turn, whose calls are added a few at a time. One that is there already
    goes on."""
    agent = CLAUDE_CODE

    def __init__(self, folder: Path) -> None:
        self.path, self.live = folder / "one.jsonl", LiveTranscripts()
        self.calls = self._there('"tool_result"')
        self._last = f"r{self.calls - 1}" if self.calls else "u"
        if not self.calls:
            self.path.write_text("", encoding="utf-8")
            self._write([self._record("u", None, "user", [{"type": "text", "text": "do all of it"}])])

    def _there(self, result: str) -> int:
        """How many calls the file has. What was written of another one is taken off."""
        lines = self.path.read_text(encoding="utf-8").splitlines(keepends=True) if self.path.exists() else []
        while lines and not (result in lines[-1] and lines[-1].endswith("\n")):
            lines.pop()
        if lines:
            self._cut_to("".join(lines))
        return sum(result in line for line in lines)

    def _cut_to(self, text: str) -> None:
        end = time.monotonic() + 10
        while True:
            try:
                self.path.write_text(text, encoding="utf-8")
                return
            except OSError:     # Windows cuts no file short that a virus scan has mapped
                if os.name != "nt" or time.monotonic() > end:
                    raise
                time.sleep(0.02)

    @staticmethod
    def _record(uuid: str, parent: str | None, kind: str, content: list) -> dict[str, Any]:
        return {"type": kind, "uuid": uuid, "parentUuid": parent, "sessionId": "one", "cwd": None,
                "timestamp": "2026-10-01T10:00:00Z", "message": {"role": kind, "content": content, "model": "m"}}

    def _write(self, lines: list[dict[str, Any]]) -> None:
        with open(self.path, "a", encoding="utf-8") as file:
            file.write("".join(json.dumps(line) + "\n" for line in lines))

    def add(self, count: int) -> None:
        lines = []
        for n in range(self.calls, self.calls + count):
            lines += [self._record(f"c{n}", self._last, "assistant", [{
                          "type": "tool_use", "id": f"t{n}", "name": "Bash", "input": {"command": f"make part-{n}"}}]),
                      self._record(f"r{n}", f"c{n}", "user", [{
                          "type": "tool_result", "tool_use_id": f"t{n}", "content": f"{n}\n{RESULT}"}])]
            self._last = f"r{n}"
        self.calls += count
        self._write(lines)

    def read(self) -> Any:
        return claude_code.parse(self.path)

    def grown(self, position: dict[str, Any]) -> Any:
        return self.live.read(self.path, position)


class Codex(Claude):
    """A Codex rollout of the same."""
    agent = CODEX

    def __init__(self, folder: Path) -> None:
        self.path, self.live = folder / "rollout-one.jsonl", LiveRollouts()
        self.calls = self._there('"function_call_output"')
        if self.calls:
            return
        self.path.write_text("", encoding="utf-8")
        self._write([self._line("session_meta", {"id": "one", "cwd": None}),
                     self._line("event_msg", {"type": "task_started", "turn_id": "turn"}),
                     self._line("response_item", {"type": "message", "role": "user", "content": [
                         {"type": "input_text", "text": "do all of it"}]})])

    @staticmethod
    def _line(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"type": kind, "timestamp": "2026-10-01T10:00:00Z", "payload": payload}

    def add(self, count: int) -> None:
        lines = []
        for n in range(self.calls, self.calls + count):
            lines += [self._line("response_item", {"type": "function_call", "call_id": f"t{n}", "name": "exec_command",
                                                   "arguments": json.dumps({"cmd": f"make part-{n}"})}),
                      self._line("response_item", {"type": "function_call_output", "call_id": f"t{n}",
                                                   "output": f"{n}\n{RESULT}"})]
        self.calls += count
        self._write(lines)

    def read(self) -> Any:
        return codex.parse(self.path)


class Following:
    """What the follower does for one conversation each time it is written."""

    def __init__(self, store: SessionStore, source: Claude) -> None:
        self.store, self.source, self.session_id = store, source, ""
        self.followed = Followed(store)

    def step(self) -> None:
        source = self.source
        item = bring.Item(source.agent, "one", "all of it", None, time.time(), source.read, log=source.path,
                         engine=False, grown=source.grown)
        entry = self.followed.entry(source.agent, "one")
        item.reading = bring.read_item(item, entry, live=True)
        [row] = bring.sync([item], store=self.store, agent_id="main", live={(source.agent, "one"): None})
        assert row["status"] in ("created", "unchanged"), row
        self.session_id = row["session_id"]

    @property
    def record(self) -> Any:
        return self.store._open(self.session_id)[0].record


@pytest.fixture(params=[Claude, Codex])
def following(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Following]:
    monkeypatch.setattr(records, "Record", Counted)
    store = SessionStore(tmp_path / "sessions")
    yield Following(store, request.param(tmp_path))
    store.close()


def _said(following: Following) -> list[tuple[str, str]]:
    return [(json.loads(node.input)["command"], node.output)
            for node in following.store.get_nodes(following.session_id) if node.role == "code"]


def _expected(count: int) -> list[tuple[str, str]]:
    return [(f"make part-{n}", f"{n}\n{RESULT}") for n in range(count)]


# -- 1,500 calls, two at a time ---------------------------------------------------------


def follow_1500(kind: str, folder: Path) -> dict[str, float]:
    """The processor time of all steps, the bytes the journal got, and the size of the file.

    The time is that of the quarter other processes disturbed least: one step costs what another does."""
    following = Following(SessionStore(folder / "sessions"), globals()[kind](folder))
    following.source.add(2)
    following.step()
    journal = Path(following.record._journal)
    cpu, written, was = [], 0, journal.stat().st_size
    for _ in range(749):
        following.source.add(2)
        begun = time.thread_time()
        following.step()
        cpu.append(time.thread_time() - begun)
        size = journal.stat().st_size
        written += size - was if size >= was else size      # it begins anew once it was folded
        was = size
    assert _said(following) == _expected(1500)
    following.store.close()
    close_all()
    quarter = sorted(cpu)[:len(cpu) // 4]
    return {"cpu": sum(quarter) / len(quarter) * 750, "all": sum(cpu), "journal": written, "file": Path(following.record.path).stat().st_size}


@pytest.mark.slow       # a machine busy with much else shows no time; the counts below hold on any
@pytest.mark.parametrize("kind", ["Claude", "Codex"])
def test_a_reply_of_1500_calls_followed_two_at_a_time(kind: str, tmp_path: Path) -> None:
    """In a process of its own: what this one watches for its tests makes each opened file dearer."""
    script = ("import json, sys; from pathlib import Path; from tests.component.store.session import test_import_costs as costs; "
              "print(json.dumps(costs.follow_1500(sys.argv[1], Path(sys.argv[2]))))")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[4]), "PYTHONDONTWRITEBYTECODE": "1"}
    found = []
    for attempt in range(6):        # the other work of the machine makes one dearer, never cheaper
        folder = tmp_path / str(attempt)
        folder.mkdir()
        ran = subprocess.run([sys.executable, "-c", script, kind, str(folder)], env=env, capture_output=True, text=True, timeout=100)
        assert ran.returncode == 0, ran.stderr[-3000:]
        found.append(json.loads(ran.stdout))
        if found[-1]["cpu"] < 1.0:
            break
    assert found[-1]["file"] < 5_000_000 and found[-1]["journal"] < 1500 * 15_000, found
    assert min(run["cpu"] for run in found) < 1.0, found


# -- One more call, whatever the reply holds --------------------------------------------


def _work(use: Callable[[], None]) -> int:
    """How many calls of functions ``use`` makes in this thread."""
    calls = 0

    def one(_frame: Any, event: str, _arg: Any) -> None:
        nonlocal calls
        calls += event in ("call", "c_call")
    sys.setprofile(one)
    try:
        use()
    finally:
        sys.setprofile(None)
    return calls


def test_one_more_call_costs_the_same_in_a_reply_of_100_and_of_8000_calls(following: Following) -> None:
    costs = []
    for calls in (100, 8000):
        while following.source.calls < calls - 2:
            following.source.add(min(2000, calls - 2 - following.source.calls))
            following.step()
        for _ in range(2):          # the first of them settles what the many before left
            following.source.add(1)
            following.step()
        following.source.add(1)
        costs.append((_work(following.step), *following.record.count(lambda: None)))
        following.source.add(1)
        costs[-1] = (costs[-1][0], *following.record.count(following.step))
    (work, steps, statements), (work_long, steps_long, statements_long) = costs
    assert work_long <= work * 1.05 and steps_long <= steps * 1.05 and statements_long <= statements, costs
    assert work < 3300 and steps < 1000 and statements < 40, costs
    assert len(_said(following)) == 8002
