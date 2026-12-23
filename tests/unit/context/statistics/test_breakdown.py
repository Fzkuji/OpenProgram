from __future__ import annotations

from openprogram.runtime.context.token_accounting.breakdown import compute_call_breakdown


class _FakeTool:
    def __init__(self, name, defer=False):
        self.name = name
        self.schema = {"name": name, "description": "d" * 30, "parameters": {}}
        self._defer = defer


def test_breakdown_shape_and_self_consistency():
    tools = [_FakeTool("bash"), _FakeTool("web_search", defer=True)]
    b = compute_call_breakdown(
        system_prompt="You are a helpful agent.",
        history=[{"role": "user", "content": "hello world"}],
        tools=tools,
        context_window=200_000,
    )
    # 分类和自洽：messages + system_prompt + tools_schema == input_used
    assert b["messages"] + b["system_prompt"] + b["tools_schema"] == b["input_used"]
    assert b["source"] == "local_tiktoken"
    names = {t["name"] for t in b["tools"]}
    assert names == {"bash", "web_search"}


def test_toolset_none_zero_tools():
    b = compute_call_breakdown(
        system_prompt="sys",
        history=[{"role": "user", "content": "hi"}],
        tools=[],
        context_window=200_000,
    )
    assert b["tools_schema"] == 0
    assert b["tools"] == []


def test_recompute_from_node_matches_direct():
    """从节点里存的工具名重算，应与直接用工具对象算的一致。"""
    from openprogram.runtime.context.token_accounting.breakdown import (
        compute_call_breakdown,
        compute_breakdown_from_node,
    )

    class _T:
        def __init__(self, n):
            self.name = n
            self.schema = {"name": n, "description": "d" * 20, "parameters": {}}
            self._defer = False

    tools = [_T("bash"), _T("read")]
    sys = "You are an agent."
    hist = [{"role": "user", "content": "do the thing"}]

    direct = compute_call_breakdown(
        system_prompt=sys, history=hist, tools=tools, context_window=128_000
    )
    node = {"metadata": {"tools_available": ["bash", "read"]}}
    recomputed = compute_breakdown_from_node(
        node, history=hist, system_prompt=sys, context_window=128_000,
        tool_resolver=lambda names: [_T(n) for n in names],
    )
    assert recomputed["tools_schema"] == direct["tools_schema"]


def test_history_by_role_partitions_one_tokenizer_pass(monkeypatch):
    from openprogram.runtime.context.token_accounting import tokens
    from openprogram.runtime.context.token_accounting.budget import output_reserve_for

    history = [{"role": role, "content": "sample " * weight} for role, weight in (
        ("user", 1), ("assistant", 2), ("toolResult", 3), ("tool", 4), ("private-string", 5),
        ("user", 6), ("assistant", 7), ("tool_result", 8),
    )]
    expected = [tokens.estimate_message_tokens(item) for item in history]
    counted = []
    count = tokens.estimate_message_tokens

    def remember(message):
        counted.append(message)
        return count(message)

    monkeypatch.setattr(tokens, "estimate_message_tokens", remember)
    data = compute_call_breakdown(system_prompt="", history=history, tools=[], context_window=120_000)
    assert counted == history
    assert data["history_by_role"] == {
        "user": expected[0] + expected[5], "assistant": expected[1] + expected[6],
        "tool_result": expected[2] + expected[3] + expected[7], "other": expected[4],
    }
    assert data["history_by_turn"] == {
        "previous": sum(expected[:5]),
        "user": expected[5], "assistant": expected[6], "tool_result": expected[7], "other": 0,
    }
    assert sum(data["history_by_role"].values()) == data["messages"] == data["input_used"]
    assert data["output_reserve"] == output_reserve_for(120_000)
    assert "private-string" not in str(data)


def test_displayed_role_costs_follow_provider_calibration_and_pending_growth():
    from openprogram.runtime.context.token_accounting.session_stats import finalize_breakdown

    roles = {"user": 30, "assistant": 20, "tool_result": 50, "other": 0}
    turns = {**roles, "previous": 20, "user": 10}
    local = {"messages": 100, "history_by_role": roles.copy(), "history_by_turn": turns.copy()}
    shown = finalize_breakdown(local, {"total_used": 50})
    assert shown["history_by_role"] == {role: count // 2 for role, count in roles.items()}
    current = finalize_breakdown(local, {"total_used": 160}, running_turn=True, request_estimate=140)
    assert current["history_by_role"] == {**roles, "other": 40}
    assert shown["history_by_turn"] == {role: cost // 2 for role, cost in turns.items()}
    assert current["history_by_turn"] == {**turns, "other": 40}
    assert sum(current["history_by_role"].values()) == current["messages"]
    assert local["history_by_role"] == roles
