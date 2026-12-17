"""Wave 4C tests: Causal DAG closure across render_context, active_summary_for_chain, and select_history."""
from __future__ import annotations

from openprogram.runtime.context.content import select_history
from openprogram.runtime.context.model import Context
from openprogram.state.store.session.reading.visibility import render_context
from openprogram.runtime.context.session_dag.render import render_dag_messages
from openprogram.state.store.session.nodes import Call, Graph, ROLE_CODE, ROLE_LLM, ROLE_USER
from openprogram.state.store.session.reading.summaries import active_summary_for_chain


def test_active_summary_respects_head_seq_cap():
    g = Graph()
    u1 = g.add(Call(role=ROLE_USER, output="hi", predecessor=None))
    a1 = g.add(Call(role=ROLE_LLM, output="hello", predecessor=u1.id))
    u2 = g.add(Call(role=ROLE_USER, output="next", predecessor=a1.id))
    # Later summary appended at a higher seq covers u1..a1
    summary = g.add(Call(
        role=ROLE_USER,
        name="compaction_summary",
        output="[summary]",
        predecessor=u2.id,
        metadata={"covers_ids": [u1.id, a1.id]},
    ))
    assert active_summary_for_chain(g, [u1.id, a1.id, u2.id]) is summary
    # Historical snapshot at u2.seq must ignore the future summary written at summary.seq
    assert active_summary_for_chain(g, [u1.id, a1.id, u2.id], max_seq=u2.seq) is None
    reads_hist = render_context(g, head_id=u2.id, head_seq=u2.seq)
    assert reads_hist == [u1.id, a1.id, u2.id]


def test_callers_cap_and_subcalls_cap_never_orphan_code_from_llm_owner():
    g = Graph()
    u0 = g.add(Call(role=ROLE_USER, output="start", predecessor=None))
    m_pre = g.add(Call(
        role=ROLE_LLM,
        output="",
        predecessor=u0.id,
        metadata={"tool_calls": [{"id": "tc1", "name": "read", "arguments": {"path": "x.py"}}]},
    ))
    c_pre = g.add(Call(
        role=ROLE_CODE,
        name="read",
        caller=m_pre.id,
        input={"path": "x.py"},
        output="file contents",
        metadata={"tool_call_id": "tc1"},
    ))
    u1 = g.add(Call(role=ROLE_USER, output="follow-up", predecessor=m_pre.id))
    entry = u1.seq
    m_in = g.add(Call(
        role=ROLE_LLM,
        output="",
        predecessor=u1.id,
        metadata={"tool_calls": [{"id": "tc2", "name": "grep", "arguments": {"pattern": "foo"}}]},
    ))
    c_in1 = g.add(Call(
        role=ROLE_CODE, name="grep", caller=m_in.id,
        input={"pattern": "foo"}, output="hit1", metadata={"tool_call_id": "tc2"},
    ))

    # callers=2 slices [c_pre, u1] without closure -> causal closure retains m_pre
    reads_pre = render_context(
        g,
        head_id=m_in.id,
        frame_entry_seq=entry,
        render_range={"callers": 2, "subcalls": 1},
    )
    assert c_pre.id in reads_pre and m_pre.id in reads_pre
    # subcalls=1 slices [c_in1] -> causal closure retains m_in
    assert c_in1.id in reads_pre and m_in.id in reads_pre

    # Rendered messages preserve AssistantMessage(ToolCall) + ToolResultMessage pairs without empty shells
    msgs = render_dag_messages(g, reads_pre)
    assistant_msgs = [m for m in msgs if m.role == "assistant"]
    assert all(m.content for m in assistant_msgs)


def test_context_select_history_closes_llm_code_and_drops_excluded_children():
    g = Graph()
    u = g.add(Call(role=ROLE_USER, output="hi", predecessor=None))
    m1 = g.add(Call(role=ROLE_LLM, output="call1", predecessor=u.id))
    c1 = g.add(Call(role=ROLE_CODE, name="read", caller=m1.id, output="r1", metadata={"tool_call_id": "t1"}))
    m2 = g.add(Call(role=ROLE_LLM, output="call2", predecessor=m1.id))
    c2 = g.add(Call(role=ROLE_CODE, name="read", caller=m2.id, output="r2", metadata={"tool_call_id": "t2"}))

    read_ids = [u.id, m1.id, c1.id, m2.id, c2.id]
    # Predicate picks only user + code nodes -> closure restores m1 and m2
    ctx = Context(
        history=lambda node, _ctx: node.is_user() or node.is_code(),
        excluded_call_ids=(m2.id,),
    )
    selected = select_history(ctx, g, read_ids)
    assert u.id in selected
    assert m1.id in selected and c1.id in selected
    assert m2.id not in selected and c2.id not in selected


def test_render_context_callers_cap_does_not_leak_io_hidden_llm():
    g = Graph()
    fn_io = g.add(Call(role=ROLE_CODE, name="outer_agent", predecessor=None, metadata={"expose": "io"}))
    llm_hidden = g.add(Call(role=ROLE_LLM, output="secret internal chain", caller=fn_io.id))
    sub_code = g.add(Call(role=ROLE_CODE, name="read", caller=llm_hidden.id, output="r", metadata={"tool_call_id": "tx"}))
    u_after = g.add(Call(role=ROLE_USER, output="later", predecessor=fn_io.id))
    entry = u_after.seq
    m_in = g.add(Call(role=ROLE_LLM, output="in-frame", predecessor=u_after.id))

    # Even with callers=1 / callers=2, io-hidden llm_hidden (and its sub_code) must NEVER leak
    reads = render_context(
        g,
        head_id=m_in.id,
        frame_entry_seq=entry,
        render_range={"callers": 1, "subcalls": -1},
    )
    assert llm_hidden.id not in reads
    assert sub_code.id not in reads
    assert u_after.id in reads and m_in.id in reads
