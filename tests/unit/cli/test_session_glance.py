"""The card's facts: words out of markdown, the end of an answer, what an answer that is being written is at."""
import json

from openprogram.host._platform.language import speaking
from openprogram.interfaces.server.websocket_actions.session import glance
from tests.support.conversations import HeldStore


class Store(HeldStore):
    def __init__(self, rows):
        self.rows = {r["id"]: r for r in rows}

    def get_branch_ids(self, _session):
        return list(self.rows)

    def get_messages_by_id(self, _session, ids):
        return [self.rows[i] for i in ids]

    def get_nodes(self, _session):
        return [{"id": id, "role": "user" if row["role"] == "user" else "llm",
                 "metadata": {"display": row.get("display")}} for id, row in self.rows.items()]


def call(name, result=None, **arguments):
    return {"type": "tool", "tool": name, "tool_call_id": name, "input": json.dumps(arguments), "result": result}


def reply(*blocks, **fields):
    return {"id": "4", "role": "assistant", "content": "", "extra": json.dumps({"blocks": blocks}), **fields}


def read(monkeypatch, rows):
    monkeypatch.setattr(glance, "_question", lambda _session: "")
    return glance.session_glance(Store(rows), "no-such-session")


def test_latest_prompt_and_answer_and_what_it_is_at(monkeypatch):
    rows = [{"id": "1", "role": "user", "content": "old"}, {"id": "2", "role": "assistant", "content": "old answer"},
            {"id": "3", "role": "user", "content": '[attachment: a.png (png, 1 KB) @json "/x/a.png"] fix  it'},
            reply(call("bash", "a b", command="ls"),
                  call("todo_write", "ok", todos=[{"content": "A", "status": "completed"}, {"content": "B", "status": "in_progress"}]),
                  call("bash", command="make", blob=["not", "shown"]), {"type": "text", "text": "Now " * 90},
                  status="running", started_at=5.0, content="# Plan\n\n**Done** with `x`, see [docs](http://a)")]
    data = read(monkeypatch, rows)
    assert data["turns"] == 2 and data["prompt"] == "a.png fix it"
    assert data["reply"] == "Plan\nDone with x, see docs"
    assert data["now"] == [{"type": "tool", "tool": "bash", "state": "running", "input": '{"command": "make"}'},
                           {"type": "text", "text": ("Now " * 90)[:glance.NOW_TEXT_CHARS]}]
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
    # An answer that has ended is at nothing: only another branch can be running then.
    rows.append(reply(call("read", path="a"), content="x" * 900, status="completed"))
    data = read(monkeypatch, rows)
    assert data["now"] is None and len(data["reply"]) <= glance.REPLY_CHARS + 1
    assert read(monkeypatch, [])["turns"] == 0


def test_a_notice_of_the_runtime_is_not_the_users_message(monkeypatch):
    """The end of a background command once stood there as what the user had said."""
    rows = [{"id": "1", "role": "user", "content": "build it"}, {"id": "2", "role": "assistant", "content": "building"},
            {"id": "3", "role": "user", "display": "runtime", "content": "A command you left running has ended."},
            {"id": "4", "role": "assistant", "content": "built"}]
    data = read(monkeypatch, rows)
    assert (data["turns"], data["prompt"], data["reply"]) == (1, "build it", "built")
