"""Channel question commands translate to durable execution wait commands."""
import time

import pytest

import openprogram.runtime.agent.questions as Q
import openprogram.runtime.execution as execution_module
from openprogram.runtime.agent.questions import (
    PendingQuestion, QuestionRegistry, get_question_registry,
)
from openprogram.runtime.execution.run_control import (
    reset_current_execution_id,
    set_current_execution_id,
)
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.interfaces.channels.inbound._question_commands import (
    try_handle_question_command, _map_choice,
)
from openprogram.interfaces.channels.inbound._question_bridge import _render_question
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.waits import DurableWaitStore


_STORE = None
_EXECUTION = None
_ATTEMPT = None
_ACTOR = {
    **owner_authority("owner/install/0123456789abcdef"),
    "project_ids": ["default"],
    "session_ids": ["s1"],
    "execution_actions": ["execution.wait.answer", "execution.wait.decline"],
}


@pytest.fixture(autouse=True)
def _durable_registry(monkeypatch, tmp_path):
    global _STORE, _EXECUTION, _ATTEMPT
    store = ExecutionStore(tmp_path / "channels.db")
    revision = store.create_revision(manifest={"entrypoint": "channel"})
    execution = store.create_execution(
        execution_id="exec_channel", run_id="run_channel", session_id="s1",
        revision_id=revision.revision_id, capabilities=CapabilitySet(pause=True),
    )
    attempts = AttemptStore(store)
    leased, reserved = attempts.lease(
        execution.execution_id, expected_version=execution.status_version,
        owner_id="channel",
    )
    _attempt, _running = attempts.activate(
        leased.attempt_id, generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    monkeypatch.setattr(execution_module, "default_store", lambda: store)
    monkeypatch.setattr(Q, "_registry", QuestionRegistry())
    # The authorization reads the session's project: another test's "s1" may
    # be registered in one that this actor has no access to.
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    _STORE, _EXECUTION, _ATTEMPT = store, execution, _attempt
    token = set_current_execution_id(execution.execution_id)
    yield
    reset_current_execution_id(token)


def _seed(qid, session_id="s1", kind="ask", options=None, multi=False, schema=None, questions=None):
    del session_id
    request = {
        "prompt": "?", "options": options or [], "multi": multi,
        "allow_custom": True, "detail": "", "schema": schema or {},
        "questions": questions or [],
    }
    wait = DurableWaitStore(_STORE).open_wait(
        wait_id=qid, execution_id=_EXECUTION.execution_id,
        attempt_id=_ATTEMPT.attempt_id, generation=_ATTEMPT.generation,
        kind=kind, request=request, policy_snapshot={"version": 1},
        expires_at=time.time() + 60,
    )
    get_question_registry().register(PendingQuestion(
        id=wait.wait_id, session_id=_EXECUTION.session_id, kind=kind,
        prompt="?", execution_id=_EXECUTION.execution_id))


# 命令拦截：归属 + 解析

def test_non_command_falls_through():
    _seed("q1", session_id="s1")
    assert try_handle_question_command("hello there", "s1", actor=_ACTOR) is None


def test_answer_resolves_question_in_session():
    _seed("q1", session_id="s1", options=["dayjs", "luxon"])
    out = try_handle_question_command("/answer q1 2", "s1", actor=_ACTOR)
    assert out and "已记录" in out
    # registry resolved with the mapped option (1-based → luxon)
    assert get_question_registry().consume("q1") == ("answered", "luxon")


def test_answer_free_text_when_not_an_index():
    _seed("q1", session_id="s1", options=["a", "b"])
    try_handle_question_command("/answer q1 something custom", "s1", actor=_ACTOR)
    assert get_question_registry().consume("q1") == ("answered", "something custom")


def test_decline():
    _seed("q1", session_id="s1")
    out = try_handle_question_command("/decline q1", "s1", actor=_ACTOR)
    assert out and "拒绝" in out
    assert get_question_registry().consume("q1") == ("declined", None)


def test_answer_for_other_session_falls_through():
    """归属：q1 属于 s1；s2 的用户 /answer q1 不应 resolve（返回 None →
    当普通消息走 agent，而不是答掉别人会话的问题）。"""
    _seed("q1", session_id="s1")
    out = try_handle_question_command("/answer q1 x", "s2", actor=_ACTOR)
    assert out is None
    # 没被 resolve
    assert get_question_registry().consume("q1") is None


def test_answer_unknown_qid_falls_through():
    out = try_handle_question_command("/answer nope hi", "s1", actor=_ACTOR)
    assert out is None


def test_answer_without_id_falls_through():
    out = try_handle_question_command("/answer", "s1", actor=_ACTOR)
    assert out is None


# 每种等待收的答案形状不同

_QUESTIONS = [{"prompt": "Colour?", "options": ["red", "green"], "multi": False, "allow_custom": True},
              {"prompt": "Sizes?", "options": ["S", "M", "L"], "multi": True, "allow_custom": True}]
_FORM = {"name": {"type": "string", "required": True}, "count": {"type": "integer"}}


@pytest.mark.parametrize(("kind", "extra", "typed", "recorded"), [
    ("approval", {}, "1", {"answer": "allow", "scope": "once"}),
    ("approval", {}, "允许", {"answer": "allow", "scope": "once"}),
    ("approval", {}, "Yes", {"answer": "allow", "scope": "once"}),
    ("form", {"schema": _FORM}, '{"name": "x", "count": 2}', {"name": "x", "count": 2}),
    ("form", {"schema": _FORM}, "{“name”: “x”}", {"name": "x"}),
    ("ask_many", {"questions": _QUESTIONS}, "2；1,3", ["green", ["S", "L"]]),
    ("ask_many", {"questions": _QUESTIONS}, '["blue", ["M"]]', ["blue", ["M"]]),
    ("ask_many", {"questions": _QUESTIONS[:1]}, "none; really", ["none; really"]),
])
def test_an_answer_reaches_each_kind_of_wait_in_its_own_shape(kind, extra, typed, recorded):
    _seed("q1", kind=kind, options=["允许", "拒绝"] if kind == "approval" else None, **extra)
    assert try_handle_question_command(f"/answer q1 {typed}", "s1", actor=_ACTOR) == "✓ 已记录你的回答。"
    assert get_question_registry().consume("q1") == ("answered", recorded)


@pytest.mark.parametrize("typed", ["2", "拒绝", "no"])
def test_an_approval_can_be_refused_with_answer(typed):
    _seed("q1", kind="approval", options=["允许", "拒绝"])
    assert try_handle_question_command(f"/answer q1 {typed}", "s1", actor=_ACTOR) == "✓ 已拒绝该问题。"
    assert get_question_registry().consume("q1") == ("declined", None)


@pytest.mark.parametrize(("kind", "extra", "typed"), [
    ("approval", {}, "maybe"),
    ("form", {"schema": _FORM}, "just text"),
    ("form", {"schema": _FORM}, '{"count": "two"}'),
    ("ask_many", {"questions": _QUESTIONS}, "1"),
    ("confirm", {}, "perhaps"),
])
def test_an_answer_that_does_not_fit_is_not_called_expired(kind, extra, typed):
    _seed("q1", kind=kind, **extra)
    receipt = try_handle_question_command(f"/answer q1 {typed}", "s1", actor=_ACTOR)
    assert "问题还在等待" in receipt and "/answer q1" in receipt
    assert get_question_registry().consume("q1") is None


def test_a_protected_form_is_not_filled_in_from_a_chat():
    """A chat keeps what is written in it, so the person is sent to the App."""
    form = {"target": "page", "site": "example.org", "address": "https://example.org/login",
            "fields": [{"name": "f1", "label": "Password", "kind": "password"}]}
    text = _render_question({"id": "q1", "kind": "secure_input", "prompt": "Sign in", "secure_form": form})
    assert "https://example.org/login" in text and "OpenProgram" in text and "/decline q1" in text
    assert "/answer" not in text
    _seed("q1", kind="secure_input")
    receipt = try_handle_question_command("/answer q1 hunter2", "s1", actor=_ACTOR)
    assert "不要把密码或验证码发到聊天里" in receipt and "hunter2" not in receipt
    assert get_question_registry().consume("q1") is None
    assert "拒绝" in try_handle_question_command("/decline q1", "s1", actor=_ACTOR)


def test_a_sender_without_the_owners_authority_is_told_so():
    from openprogram.runtime.permissions.authority import paired_channel_authority

    _seed("q1", kind="approval", options=["允许", "拒绝"])
    receipt = try_handle_question_command(
        "/answer q1 1", "s1", actor=paired_channel_authority("telegram", "a", "9", "Bo"))
    assert receipt == "你没有权限回答这个问题。"
    assert get_question_registry().consume("q1") is None


# choice 映射

def test_map_choice_index_1based():
    q = PendingQuestion(id="x", session_id="s", kind="ask", prompt="?",
                        options=["red", "green", "blue"])
    assert _map_choice(q, "1") == "red"
    assert _map_choice(q, "3") == "blue"


def test_map_choice_out_of_range_is_text():
    q = PendingQuestion(id="x", session_id="s", kind="ask", prompt="?",
                        options=["a", "b"])
    assert _map_choice(q, "5") == "5"


def test_map_choice_multi_comma():
    q = PendingQuestion(id="x", session_id="s", kind="ask", prompt="?",
                        options=["a", "b", "c"], multi=True)
    assert _map_choice(q, "1,3") == ["a", "c"]


# 渲染（纯文本，含 /answer 提示）

def test_render_options_includes_answer_command():
    txt = _render_question({"id": "q9", "kind": "ask", "prompt": "Pick",
                            "options": ["x", "y"]})
    assert "/answer q9" in txt
    assert "1) x" in txt and "2) y" in txt
    assert "/decline q9" in txt


def test_render_names_the_sub_agent_that_asks():
    txt = _render_question({"id": "qA", "kind": "approval", "prompt": "允许执行 bash？", "asked_by": "scout"})
    assert txt.splitlines()[0].endswith("· scout")
    own = _render_question({"id": "qB", "kind": "approval", "prompt": "允许执行 bash？"})
    assert "·" not in own.splitlines()[0]


def test_render_form_lists_fields():
    txt = _render_question({"id": "qF", "kind": "form", "prompt": "Config",
                            "schema": {"name": {"title": "名字"},
                                       "mode": {"enum": ["fast", "slow"]}}})
    assert "名字" in txt
    assert "fast/slow" in txt
    assert "/answer qF" in txt


def test_render_lists_every_question_of_a_batch():
    txt = _render_question({"id": "qM", "kind": "ask_many", "prompt": "", "questions": _QUESTIONS})
    assert "1. Colour?" in txt and "2. Sizes?（可多选）" in txt
    assert "  3) L" in txt
    assert "/answer qM 1；1" in txt


def test_render_offers_free_text_only_where_it_is_accepted():
    approval = _render_question({"id": "qA", "kind": "approval", "prompt": "允许执行 bash？",
                                 "options": ["允许", "拒绝"], "allow_custom": False})
    assert "直接输入答案" not in approval
