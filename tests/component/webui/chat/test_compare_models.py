"""One message answered by several models: admitted, streamed, stopped, asked again and taken over.

Real chat admission, run slots and branches; only the provider is scripted.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

from openprogram.models.providers.types import Model
from tests.component.agent.execution import test_agent_continuation_real as _real
from tests.component.agent.execution.test_agent_continuation_real import _wait
from tests.support.claims import owners

# Shared pytest fixture, bound at module level so pytest collects it here.
real_agent_chat = _real.real_agent_chat

API = "continuation-real-api"


def _model_named(ref: str, *, pictures: bool = False) -> Model:
    provider, _, model_id = ref.partition("/")
    return Model(id=model_id, name=model_id.title(), api=API, provider=provider, base_url="http://compare.invalid",
                 input=["text", "image"] if pictures else ["text"], thinking_levels=["low", "high"],
                 default_thinking_level="low")


class _Answers:
    """Each model's own answer, by its id; a held one waits for ``release``."""

    requires_credentials = False

    def __init__(self) -> None:
        self.says: dict[str, object] = {}
        self.held: set[str] = set()
        self.release = threading.Event()
        self.entered: list[str] = []
        self.asked: dict[str, str] = {}

    def stream(self, model, context, options=None):
        return self.stream_simple(model, context, options)

    async def stream_simple(self, model, context, options=None):
        from tests.component.providers.scripted_provider import ScriptedError, ScriptedProvider, ScriptedText

        self.entered.append(model.id)
        self.asked[model.id] = str(context.messages[-1].content)
        while model.id in self.held and not self.release.is_set():
            await asyncio.sleep(0.005)
        said = self.says.get(model.id, f"{model.id} answers")
        scripted = ScriptedProvider()
        scripted.add_response(said if isinstance(said, ScriptedError) else ScriptedText(said))
        async for event in scripted.stream_simple(model, context, options):
            yield event


@pytest.fixture
def chat(real_agent_chat, monkeypatch):
    import openprogram.runtime.conversation.turn_runtime as dispatcher
    from openprogram.models.providers.catalog.api_registry import register_api_provider
    from openprogram.runtime.conversation import comparison
    from openprogram.runtime.permissions import approvals  # noqa: F401 - loaded before the turns' threads

    h = real_agent_chat
    h.answers = _Answers()
    register_api_provider(API, h.answers)
    named = {ref: _model_named(ref, pictures=ref.endswith("sees")) for ref in ("p/one", "p/two", "q/three", "p/sees")}
    monkeypatch.setattr(comparison, "_model", named.get)
    monkeypatch.setattr(dispatcher, "_resolve_model", lambda _profile, override: named.get(override) or h.model)
    h.kept = []
    monkeypatch.setattr(comparison, "remember", lambda chosen: h.kept.append(chosen))
    h.sent = []
    monkeypatch.setattr(h.server, "_broadcast", lambda text, **_kw: h.sent.append(text))
    yield h
    h.answers.release.set()
    _wait(lambda: not owners(h.session_id))


def _ask(h, *models, text="which is larger?", **extra):
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    ws = _real._WebSocket()
    columns = [{"model": model, "effort": "high"} for model in models]
    asyncio.run(handle_chat(ws, {
        "text": text, "session_id": h.session_id, "permission_mode": "bypass",
        "compare": {"columns": columns, "tools": "none"}, **extra,
    }))
    return ws.frames


def _act(h, action, message_id, **fields):
    from openprogram.interfaces.server.websocket_actions.compare import ACTIONS

    ws = _real._WebSocket()
    asyncio.run(ACTIONS[action](ws, {"action": action, "session_id": h.session_id, "message_id": message_id,
                                     "request_id": "r1", **fields}))
    return ws.frames[-1]["data"]


def _columns(h, message_id):
    return _act(h, "compare_state", message_id, texts=True)["comparison"]["columns"]


def _asked(h, *models, **extra):
    frames = _ask(h, *models, **extra)
    ack = next((frame for frame in frames if frame["type"] == "chat_ack"), None)
    assert ack is not None, frames
    return ack["data"]["msg_id"]


def _ended(h, message_id):
    def ended():
        columns = _columns(h, message_id)
        return None if any(column["status"] == "running" for column in columns) else columns

    return _wait(ended)


def test_every_model_answers_on_its_own_branch_and_one_is_taken_over(chat):
    h = chat
    first = _asked(h, "p/one", "p/two", "q/three")
    columns = _ended(h, first)

    assert [(c["status"], c.get("text"), c["effort"]) for c in columns] == [
        ("done", "one answers", "high"), ("done", "two answers", "high"), ("done", "three answers", "high")]
    assert all(asked == h.answers.asked["one"] for asked in h.answers.asked.values())
    requests = [h.store.get_agent_turn_input(c["execution_id"])["request"] for c in columns]
    assert [r["tools_override"] for r in requests] == [{"mode": "none", "web_search": False, "web": False}] * 3
    assert [r["compare"] for r in requests] == [{"id": first}] * 3
    # The message stands once on the branch shown, the first model's answer after it.
    assert [m["id"] for m in h.sessions.get_branch(h.session_id)] == [first, f"{first}_reply"]
    assert [c["selected"] for c in columns] == [True, False, False]
    assert len({c["branch_id"] for c in columns}) == 3

    taken = _act(h, "compare_take", columns[2]["msg_id"], column=2)
    assert taken["ok"] and taken["head_id"] == columns[2]["reply_id"]
    row = h.sessions.get_session(h.session_id)
    assert (row["provider_override"], row["model_override"], row["thinking_effort"]) == ("q", "three", "high")
    assert [m["content"] for m in h.sessions.get_branch(h.session_id)] == ["which is larger?", "three answers"]

    # The choice is changed the same way: the first column's branch takes its model then.
    assert _act(h, "compare_take", first, column=0)["ok"]
    row = h.sessions.get_session(h.session_id)
    assert (row["head_id"], row["provider_override"], row["model_override"]) == (f"{first}_reply", "p", "one")
    state = _act(h, "compare_state", first)["comparison"]
    assert state["taken"] == 0 and [c["selected"] for c in state["columns"]] == [True, False, False]


def test_a_model_that_fails_leaves_the_others_and_is_asked_again(chat):
    from tests.component.providers.scripted_provider import ScriptedError

    h = chat
    h.answers.says["two"] = ScriptedError("the key was refused", error_reason="auth", retryable=False)
    first = _asked(h, "p/one", "p/two")
    columns = _ended(h, first)
    assert [c["status"] for c in columns] == ["done", "failed"]
    assert (columns[1]["error"], columns[1]["error_zh"]) == (
        "The sign-in was refused or has expired. Sign in again.", "登录被拒绝或已过期。请重新登录。")
    refused = _act(h, "compare_take", first, column=1)
    assert (refused["ok"], refused["code"]) == (False, "compare_no_reply")

    failed = columns[1]["msg_id"]
    h.answers.says["two"] = "two answers now"
    assert _act(h, "compare_retry", first, column=1)["ok"]
    columns = _ended(h, first)
    assert (columns[1]["status"], columns[1]["text"]) == ("done", "two answers now")
    # The failed attempt is no branch to go back to.
    assert not h.sessions.message_exists(h.session_id, failed)

    # Another model in its place.
    assert _act(h, "compare_retry", first, column=1, model="q/three", effort="low")["ok"]
    assert [(c["model"], c["effort"]) for c in _ended(h, first)] == [("p/one", "high"), ("q/three", "low")]


def test_a_limited_caller_asks_again_with_its_own_rights(chat):
    from openprogram.interfaces.server.websocket_actions.compare import handle_compare_retry

    h = chat
    first = _asked(h, "p/one", "p/two")
    _ended(h, first)
    ws = _real._WebSocket()
    ws.scope["state"]["authority"].update(
        speaker_kind="api_key", speaker_id="key/1", speaker_display="A script", principal_id="user/script",
        authority_tier="paired", interaction="non-interactive")
    asyncio.run(handle_compare_retry(ws, {
        "action": "compare_retry", "session_id": h.session_id, "message_id": first, "column": 1}))
    again = ws.frames[-1]["data"]
    assert again["ok"], again
    _ended(h, first)
    asked = h.sessions.transcript_rows(h.session_id, [again["message_id"]])[0]
    assert (asked["speaker_kind"], asked["authority_tier"], asked["principal_id"]) == ("api_key", "paired", "user/script")


def test_one_or_all_are_stopped(chat):
    h = chat
    h.answers.held.update({"one", "two", "three"})
    first = _asked(h, "p/one", "p/two", "q/three")
    _wait(lambda: len(h.answers.entered) == 3)
    assert [c["status"] for c in _columns(h, first)] == ["running"] * 3

    assert _act(h, "compare_stop", first, column=1)["stopped"] == 1
    _wait(lambda: _columns(h, first)[1]["status"] == "stopped")
    assert [c["status"] for c in _columns(h, first)] == ["running", "stopped", "running"]
    assert _act(h, "compare_stop", first)["stopped"] == 2
    assert [c["status"] for c in _ended(h, first)] == ["stopped"] * 3
    assert _act(h, "compare_stop", first)["stopped"] == 0


def test_a_column_that_did_not_start_says_so_and_is_started_later(chat, monkeypatch):
    from openprogram.interfaces.server.websocket_actions import compare

    h = chat
    start = compare._start_column
    monkeypatch.setattr(compare, "_start_column", lambda *_a: (_ for _ in ()).throw(RuntimeError("no room")))
    first = _asked(h, "p/one", "p/two")
    columns = _ended(h, first)
    assert [(c["status"], c.get("error")) for c in columns][1] == ("not_started", "no room")
    monkeypatch.setattr(compare, "_start_column", start)
    assert _act(h, "compare_retry", first, column=1)["ok"]
    assert _ended(h, first)[1]["status"] == "done"


@pytest.mark.parametrize("columns, text, code", [
    (["p/one"], "hi", "compare_count"),
    (["p/one", "p/one"], "hi", "compare_duplicate"),
    (["p/one", "p/none"], "hi", "compare_unknown_model"),
    (["p/one", "auto/auto"], "hi", "compare_auto"),
    (["p/one", "p/two"], "/compact", "compare_command"),
])
def test_what_cannot_be_compared_is_refused_before_anything_is_written(chat, columns, text, code):
    frames = _ask(chat, *columns, text=text)
    assert [(f["data"]["type"], f["data"]["code"]) for f in frames] == [("error", code)]
    assert chat.sessions.get_branch(chat.session_id) in (None, [])


def test_the_models_are_offered_again_but_not_from_a_private_chat(chat):
    _ended(chat, _asked(chat, "p/one", "p/two"))
    assert [c.model for c in chat.kept[0].columns] == ["p/one", "p/two"]
    chat.kept.clear()
    chat.sessions.update_session(chat.session_id, private=True)
    _ended(chat, _asked(chat, "p/one", "p/two"))
    assert chat.kept == []


def test_the_models_a_limited_caller_compares_are_not_offered_to_the_owner(chat, monkeypatch):
    from tests.support.owner_client import OWNER_SCOPE

    key = {**OWNER_SCOPE["state"]["authority"], "speaker_kind": "api_key", "principal_id": "user/script",
           "authority_tier": "paired", "interaction": "non-interactive"}
    new = _real._WebSocket

    def of_a_key():
        ws = new()
        ws.scope = {"state": {"authority": key}}
        return ws

    monkeypatch.setattr(_real, "_WebSocket", of_a_key)
    _ended(chat, _asked(chat, "p/one", "p/two"))
    assert chat.kept == []


def test_a_model_about_to_be_asked_reads_as_answering_and_can_be_stopped(chat, monkeypatch):
    """The reader of the acknowledgement asks for the state before the other turns began."""
    from openprogram.interfaces.server.websocket_actions import compare

    h, seen = chat, []
    begin = compare._start_column

    def start(_s, session_id, comparison_id, index, *rest):
        if index == 1:
            seen.append(_columns(h, comparison_id))
            seen.append(_act(h, "compare_stop", comparison_id, column=2)["stopped"])
        return begin(_s, session_id, comparison_id, index, *rest)

    monkeypatch.setattr(compare, "_start_column", start)
    first = _asked(h, "p/one", "p/two", "q/three")
    assert [c["status"] for c in seen[0]][1:] == ["running", "running"] and seen[1] == 1
    assert [c["status"] for c in _ended(h, first)] == ["done", "done", "stopped"]
    assert "three" not in h.answers.entered
    assert not compare.parse_comparison(None, "") and _act(h, "compare_retry", first, column=2)["ok"]
    assert _ended(h, first)[2]["text"] == "three answers"


def test_the_first_reply_asked_again_stays_the_one_the_conversation_goes_on_from(chat):
    from tests.component.providers.scripted_provider import ScriptedError

    h = chat
    h.answers.says["one"] = ScriptedError("overloaded", error_reason="overloaded", retryable=False)
    first = _asked(h, "p/one", "p/two")
    assert [c["status"] for c in _ended(h, first)] == ["failed", "done"]
    h.answers.says["one"] = "one answers now"
    again = _act(h, "compare_retry", first, column=0)
    assert again["ok"] and again["active_branch_id"]
    columns = _ended(h, first)
    assert [(c["status"], c["selected"]) for c in columns] == [("done", True), ("done", False)]
    assert [m["content"] for m in h.sessions.get_branch(h.session_id)] == ["which is larger?", "one answers now"]
    assert h.sessions.message_exists(h.session_id, first), "the comparison is kept on its first message"

    # Another column does not move it, and neither does one whose conversation went on.
    assert "active_branch_id" not in _act(h, "compare_retry", first, column=1)
    _ended(h, first)
    h.sessions.append_message(h.session_id, {"id": "next", "role": "user", "content": "go on", "predecessor": columns[0]["reply_id"]})
    head = h.sessions.get_session(h.session_id)["head_id"]
    assert _act(h, "compare_retry", first, column=0)["ok"]
    _ended(h, first)
    assert h.sessions.get_session(h.session_id)["head_id"] == head


def test_two_windows_ask_again_once(chat, monkeypatch):
    from openprogram.interfaces.server.websocket_actions import compare

    h, second = chat, []
    first = _asked(h, "p/one", "p/two")
    _ended(h, first)
    begin = compare._start_column

    def start(*args):
        second.append(_act(h, "compare_retry", first, column=1))
        return begin(*args)

    monkeypatch.setattr(compare, "_start_column", start)
    assert _act(h, "compare_retry", first, column=1)["ok"]
    assert [(r["ok"], r["code"]) for r in second] == [(False, "run_active")]
    assert [c["status"] for c in _ended(h, first)] == ["done", "done"]


def test_a_deleted_reply_is_told_from_one_never_asked(chat):
    h = chat
    first = _asked(h, "p/one", "p/two")
    gone = _ended(h, first)[1]["msg_id"]
    h.sessions.delete_branch_tail(h.session_id, gone)
    assert [c["status"] for c in _columns(h, first)] == ["done", "gone"]
    assert _act(h, "compare_take", first, column=1)["code"] == "compare_no_reply"
    assert _act(h, "compare_retry", first, column=1)["ok"]
    assert _ended(h, first)[1]["status"] == "done"


PIXEL = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def test_a_message_with_pictures_goes_only_to_models_that_read_them(chat):
    h = chat
    picture = [{"type": "image", "media_type": "image/png", "data": PIXEL, "name": "a.png"}]
    frames = _ask(h, "p/sees", "p/one", attachments=picture)
    assert [(f["data"]["code"], f["data"]["content"]) for f in frames] == [
        ("compare_pictures", "One · high reads no pictures. Choose another model for this message.")]
    assert h.sessions.get_branch(h.session_id) in (None, [])


def test_every_model_is_asked_with_what_the_message_was_sent_with(chat):
    h = chat
    first = _asked(h, "p/one", "p/two", application_note="Row 4 is selected.", service_tier="priority")
    _ended(h, first)
    assert _act(h, "compare_retry", first, column=1)["ok"]
    requests = [h.store.get_agent_turn_input(c["execution_id"])["request"] for c in _ended(h, first)]
    assert [(r["application_note"], r["service_tier"], r["surface_context"]) for r in requests] == [
        ("Row 4 is selected.", "priority", None)] * 2


def _cut_off(h, first, index, model, *, unknown_tool_result=False):
    """Column ``index`` answers with ``model`` when the Worker ends."""
    from openprogram.runtime.conversation import comparison
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.runtime.execution.recovery.effects import EffectClassification, EffectStatus, EffectStore
    from openprogram.runtime.permissions.authority import local_owner_authority

    db = h.sessions
    message_id = f"cut{index}"
    asked = db.transcript_rows(h.session_id, [first])[0]
    request, write, branch = comparison.column_request(
        db, h.session_id, asked, column=comparison.Column(model, "high"), tools="none", message_id=message_id,
        parent_branch_id=db.get_session(h.session_id)["active_branch_id"], authority=local_owner_authority())
    adapter = CanonicalAgentAdapter(store=h.store)
    admission = adapter.admit(request, trusted_actor=local_owner_authority(), user_message_id=message_id,
                              assistant_message_id=f"{message_id}_reply", config_snapshot_ref="session:x", write_message=write)
    comparison.change_column(db, h.session_id, first, index, {"msg_id": message_id, "branch_id": branch})
    attempts, effects = AttemptStore(h.store), EffectStore(h.store)
    leased, reserved = attempts.lease(admission.execution_id, expected_version=admission.status_version, owner_id="gone")
    active, _ = attempts.activate(leased.attempt_id, generation=leased.generation,
                                  expected_execution_version=reserved.status_version)
    if unknown_tool_result:
        effect = effects.register(
            effect_id=f"e{index}", execution_id=admission.execution_id, attempt_id=active.attempt_id, action_id="a",
            classification=EffectClassification.NONREPEATABLE, idempotency_key=None,
            metadata={"kind": "tool.before", "payload": {"tool_name": "read", "tool_call_id": "a"}})
        effects.mark_dispatched(effect.effect_id, expected_status=EffectStatus.PLANNED)
    adapter.entry.control.recover_owner_loss(admission.execution_id, continuable=True)
    return admission.execution_id


def _restarted(h):
    from openprogram.runtime.execution import default_control_service
    from openprogram.runtime.execution.recovery import restart
    from types import SimpleNamespace

    restart.reconcile(SimpleNamespace(_execution_store=h.store, _execution_control=default_control_service()))


def test_a_reply_a_restart_cut_off_is_followed_to_the_turn_that_continues_it(chat, monkeypatch):
    """The Worker ended while a model answered: the column goes on with the new turn."""
    from openprogram.runtime.execution.recovery import restart

    h = chat
    monkeypatch.setattr(restart, "window_seconds", lambda: -1)
    first = _asked(h, "p/one", "p/two")
    _ended(h, first)
    _cut_off(h, first, 1, "p/two", unknown_tool_result=True)
    assert _columns(h, first)[1]["status"] == "running"

    _restarted(h)
    column = _wait(lambda: (c := _columns(h, first)[1])["status"] == "done" and c)
    assert column["text"] == "two answers" and column["msg_id"] == "cut1" and column["reply_id"] != "cut1_reply"
    assert _act(h, "compare_take", first, column=1)["head_id"] == column["reply_id"]


def test_a_restart_continues_every_model_it_cut_off_at_the_same_time(chat, monkeypatch):
    """One goes on as a new turn, the others from where they stood; none waits for another."""
    from openprogram.runtime.execution.recovery import restart

    h = chat
    monkeypatch.setattr(restart, "window_seconds", lambda: -1)
    first = _asked(h, "p/one", "p/two", "q/three", "p/sees")
    _ended(h, first)
    _cut_off(h, first, 1, "p/two", unknown_tool_result=True)
    _cut_off(h, first, 2, "q/three")
    _cut_off(h, first, 3, "p/sees")
    h.answers.entered.clear()
    h.answers.held = {"two", "three", "sees"}
    assert [c["status"] for c in _columns(h, first)] == ["done", "running", "running", "running"]

    _restarted(h)
    _wait(lambda: sorted(h.answers.entered) == ["sees", "three", "two"])
    h.answers.release.set()
    assert [c["text"] for c in _ended(h, first)] == ["one answers", "two answers", "three answers", "sees answers"]


def test_a_model_no_restart_continues_reads_as_interrupted_and_is_asked_again(chat, monkeypatch):
    from openprogram.runtime.execution.recovery import restart

    h = chat
    monkeypatch.setattr(restart, "window_seconds", lambda: -1)
    first = _asked(h, "p/one", "p/two")
    _ended(h, first)
    execution_id = _cut_off(h, first, 1, "p/two")
    monkeypatch.setattr(restart, "window_seconds", lambda: 0)
    _restarted(h)
    assert h.store.get_execution(execution_id).status.value == "paused"
    assert _columns(h, first)[1]["status"] == "interrupted"

    assert _act(h, "compare_retry", first, column=1)["ok"]
    assert _ended(h, first)[1]["text"] == "two answers"
    # The replaced turn cannot be continued beside the new one.
    assert h.store.get_execution(execution_id).status.value == "cancelled"


def test_a_copied_conversation_shows_the_reply_it_holds_and_asks_the_others_again(chat):
    """Fork from here: the copy has ids of its own and none of the other branches."""
    from openprogram.runtime.context.session_dag.branch_session import branch_session

    h, source = chat, chat.session_id
    first = _asked(h, "p/one", "p/two")
    _ended(h, first)
    h.session_id = branch_session(source, f"{first}_reply")
    try:
        shown = _act(h, "compare_state", None, texts=True)["comparison"]
        assert shown["id"] != first
        assert [(c["status"], c.get("text")) for c in shown["columns"]] == [("done", "one answers"), ("gone", None)]
        assert _act(h, "compare_retry", shown["id"], column=1)["ok"]
        assert _ended(h, shown["id"])[1]["text"] == "two answers"
    finally:
        h.session_id = source
    assert [c["status"] for c in _columns(h, first)] == ["done", "done"], "the original is as it was"


def test_a_conversation_without_a_comparison_says_so(chat):
    assert _act(chat, "compare_state", None)["code"] == "compare_none"
