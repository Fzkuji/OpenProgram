"""The hover card's facts: words out of markdown, the end of an answer, the call that runs now."""
import json

from openprogram.host.language import speaking
from openprogram.interfaces.server.websocket_actions.session import glance
from tests.support.conversations import HeldStore


class Store(HeldStore):
    def __init__(self, rows, calls):
        self.rows, self.calls = {r["id"]: r for r in rows}, calls

    def get_branch_ids(self, _session):
        return list(self.rows)

    def get_messages_by_id(self, _session, ids):
        return [self.rows[i] for i in ids]

    def transcript_children(self, _session, _parent):
        return self.calls

    def get_nodes(self, _session):
        return [{"id": id, "role": "user" if row["role"] == "user" else "llm"} for id, row in self.rows.items()]


def call(name, status, at, **arguments):
    return {"role": "tool", "function": name, "status": status, "timestamp": at,
            "extra": json.dumps({"tool_use": {"name": name, "arguments": arguments}})}


def read(monkeypatch, rows, calls=()):
    monkeypatch.setattr(glance, "_question", lambda _session: "")
    return glance.session_glance(Store(rows, list(calls)), "no-such-session")


def test_latest_prompt_answer_and_running_call(monkeypatch):
    rows = [{"id": "1", "role": "user", "content": "old"}, {"id": "2", "role": "assistant", "content": "old answer"},
            {"id": "3", "role": "user", "content": '[attachment: a.png (png, 1 KB) @json "/x/a.png"] fix  it'},
            {"id": "4", "role": "assistant", "started_at": 5.0, "content": "# Plan\n\n**Done** with `x`, see [docs](http://a)"}]
    data = read(monkeypatch, rows, [
        call("read", "running", 10.0, path="left/over"), call("bash", "completed", 50.0, command="ls"),
        call("todo_write", "completed", 60.0, todos=[{"content": "A", "status": "completed"}, {"content": "B", "status": "in_progress"}]),
        call("bash", "running", 60.5, command="make", blob=["not", "shown"])])
    assert data["turns"] == 2 and data["prompt"] == "a.png fix it"
    assert data["reply"] == "Plan\nDone with x, see docs"
    assert data["tool"] == {"name": "bash", "input": '{"command": "make"}'}
    assert data["steps"] == {"title": "", "done": 1, "total": 2, "current": "B"}


def test_a_table_reads_as_its_cells():
    assert glance._plain("| a | b |\n|---|---|\n| 1 |  |\n\nend") == "a · b\n1\nend"


def test_a_failed_reply_says_its_sentence_in_the_language_of_the_reader(monkeypatch):
    raw = "[error] LLMError: code: 401 - {'error': {'message': 'Incorrect API key'}}"
    rows = [{"id": "1", "role": "user", "content": "hi"},
            {"id": "2", "role": "assistant", "status": "error", "content": raw, "error_detail": raw, "error_reason": "auth"}]
    assert read(monkeypatch, rows)["reply"] == "The sign-in was refused or has expired. Sign in again."
    with speaking("zh"):
        assert read(monkeypatch, rows)["reply"] == "登录被拒绝或已过期。请重新登录。"


def test_an_unanswered_prompt_and_an_empty_conversation(monkeypatch):
    rows = [{"id": "1", "role": "assistant", "content": "earlier"}, {"id": "2", "role": "user", "content": "now?"}]
    assert read(monkeypatch, rows)["reply"] == ""
    # A call left marked running long before the newest one does not run.
    rows.append({"id": "3", "role": "assistant", "content": "x" * 900})
    data = read(monkeypatch, rows, [call("read", "running", 1.0), call("bash", "completed", 9.0)])
    assert data["tool"] is None and len(data["reply"]) <= glance.REPLY_CHARS + 1
    assert read(monkeypatch, [])["turns"] == 0
