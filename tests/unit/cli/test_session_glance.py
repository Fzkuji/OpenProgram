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


def _reference_turn_count(store, session_id: str) -> int:
    """Exact legacy semantics: full-DAG scan over db.graph(session_id).messages()."""
    on_branch = set(store.get_branch_ids(session_id))
    return sum(
        node.is_user() and (node.metadata or {}).get("display") != "runtime"
        for node in store.graph(session_id).messages()
        if node.id in on_branch
    )


def test_session_glance_real_store_parity_across_linear_branched_rewound_and_compacted(tmp_path, monkeypatch):
    import time

    from openprogram.state.store.session.conversation import Conversation
    from openprogram.state.store.session.nodes import Call
    from openprogram.state.store.session.session_node_writer import SessionNodeWriter
    from openprogram.state.store.session.session_store import SessionStore

    monkeypatch.setattr(glance, "_question", lambda _session: "")
    monkeypatch.setattr(glance, "_steps", lambda _session, _reply: None)

    store = SessionStore(tmp_path / "projects")
    sid = "s_glance_parity"
    store.create_session(sid, agent_id="main", title="parity")

    # 1. Linear history: normal user turns, runtime notice, tool call, and user metadata mentioning "runtime".
    store.append_message(sid, {"id": "u1", "role": "user", "content": "first question"})
    store.append_message(sid, {"id": "a1", "role": "assistant", "content": "first answer", "predecessor": "u1"})
    SessionNodeWriter(store, sid, advance_head=False).append(Call(
        id="c1", role="code", name="bash", caller="a1", output="ok",
    ))
    store.append_message(sid, {
        "id": "u_rt", "role": "user", "content": "bg finished", "predecessor": "a1", "display": "runtime",
    })
    store.append_message(sid, {"id": "a_rt", "role": "assistant", "content": "noted", "predecessor": "u_rt"})
    # Large metadata containing the literal word "runtime" (compressed blob or text), but NOT display="runtime".
    store.append_message(sid, {
        "id": "u2", "role": "user", "content": "second question", "predecessor": "a_rt",
        "note": 'mentions "runtime" in note ' + ("x" * 2048),
    })
    store.append_message(sid, {"id": "a2", "role": "assistant", "content": "second answer", "predecessor": "u2"})

    # 2. Branched history: fork off a1 with two extra user turns on the sibling branch.
    store.append_message(sid, {"id": "u_alt1", "role": "user", "content": "alt 1", "predecessor": "a1"})
    store.append_message(sid, {"id": "a_alt1", "role": "assistant", "content": "alt ans 1", "predecessor": "u_alt1"})
    store.append_message(sid, {"id": "u_alt2", "role": "user", "content": "alt 2", "predecessor": "a_alt1"})
    store.append_message(sid, {"id": "a_alt2", "role": "assistant", "content": "alt ans 2", "predecessor": "u_alt2"})

    # Check main branch first (head is still a2: u1, u2 = 2 user turns; u_rt excluded).
    expected_main = _reference_turn_count(store, sid)
    assert expected_main == 2

    # Switch to alt branch (u1, u_alt1, u_alt2 = 3 user turns).
    store.set_head(sid, "a_alt2")
    expected_alt = _reference_turn_count(store, sid)
    assert expected_alt == 3

    # Switch back to a2 before compaction check.
    store.set_head(sid, "a2")

    # 3. Compacted history: attach a compaction summary covering u1..a1.
    SessionNodeWriter(store, sid, advance_head=False).append(Call(
        id="summary_1", role="llm", name="context/summary", output="summary",
        predecessor=None, metadata={"covers_ids": ["u1", "a1"]},
    ))
    expected_compacted = _reference_turn_count(store, sid)

    # 4. Assert session_glance NEVER hydrates the full DAG (beside_calls / graph.messages).
    def _forbid_full_scan(*_args, **_kwargs):
        raise AssertionError("session_glance must not trigger a full DAG scan")

    monkeypatch.setattr(Conversation, "beside_calls", _forbid_full_scan)
    monkeypatch.setattr(store, "graph", _forbid_full_scan)

    assert glance.session_glance(store, sid)["turns"] == expected_compacted == 2

    store.set_head(sid, "a_alt2")
    assert glance.session_glance(store, sid)["turns"] == expected_alt == 3

    # 5. Rewound history: withdraw u_alt2..a_alt2 back to a_alt1.
    assert store.compare_and_set_head(sid, "a_alt2", "a_alt1", withdraw=True)
    # Restore graph/beside_calls temporarily to compute reference count on rewound state.
    monkeypatch.undo()
    monkeypatch.setattr(glance, "_question", lambda _session: "")
    monkeypatch.setattr(glance, "_steps", lambda _session, _reply: None)
    expected_rewound = _reference_turn_count(store, sid)
    assert expected_rewound == 2

    monkeypatch.setattr(Conversation, "beside_calls", _forbid_full_scan)
    monkeypatch.setattr(store, "graph", _forbid_full_scan)
    assert glance.session_glance(store, sid)["turns"] == expected_rewound

    # 6. Larger linear session benchmark: count remains exact and fast without full DAG scan.
    sid_big = "s_glance_big"
    store.create_session(sid_big, agent_id="main", title="big")
    prev = None
    writer = SessionNodeWriter(store, sid_big, advance_head=False)
    for i in range(60):
        uid = f"u_{i}"
        aid = f"a_{i}"
        store.append_message(sid_big, {
            "id": uid, "role": "user", "content": f"prompt {i}",
            **({"predecessor": prev} if prev else {}),
        })
        store.append_message(sid_big, {
            "id": aid, "role": "assistant", "content": f"reply {i} " + ("z" * 512),
            "predecessor": uid,
        })
        writer.append(Call(id=f"c_{i}", role="code", name="read", caller=aid, output="data" * 100))
        prev = aid
    t0 = time.monotonic()
    big_glance = glance.session_glance(store, sid_big)
    elapsed_s = time.monotonic() - t0
    assert big_glance["turns"] == 60
    assert big_glance["prompt"] == "prompt 59"
    assert elapsed_s < 2.0
