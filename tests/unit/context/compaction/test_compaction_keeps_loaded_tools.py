"""A summary carries the tools its turns loaded, by name.

A request loads what its own messages loaded (``shared.tool_loads.loaded_tools``):
the load records of its tool results. A summary takes the place of the
turns it covers and of their records, so the compaction writes the names
of the tools they had loaded into the summary node (``carried_tool_names``),
most recently used first and cut to a share of the window. The summary
message carries them, so every provider still loads them.

On openai-codex a loaded tool stays out of the tools array: its definition
travels in a ``tool_search_output``. One search pair in front of the summary
loads the carried tools, with the definitions first sent, so the array is
unchanged after a compaction (measured before: 0 cached of 9,466 when the
tool went back into the array). Any other provider offers them in its
tools array and reads the summary first.
"""
from __future__ import annotations

import json

import pytest

import openprogram.models.providers.adapters.openai_codex.openai_codex as cx
from openprogram.models.providers.shared.openai_responses import convert_responses_messages
from openprogram.models.providers.shared.tool_loads import loaded_tools
from openprogram.models.providers.types import Context, Model, Tool
from openprogram.runtime.context.compaction.carried_tools import (
    CARRIED_TOOL_NAMES, CARRIED_TOOL_RECORDS, carried_tool_names, carried_tools, first_definitions,
)
from openprogram.state.store.session.reading.visibility import render_context
from openprogram.runtime.context.compaction.persistence import SUMMARY_NODE_NAME
from openprogram.runtime.context.session_dag.render import render_dag_messages
from openprogram.state.store.session.nodes import Call, Graph, ROLE_CODE, ROLE_LLM, ROLE_USER
from tests.support.conversations import HeldStore

MODEL = Model(id="gpt-5.5", name="gpt-5.5", api="openai-codex", provider="openai-codex",
              base_url="https://example.invalid")
GEMINI = Model(id="gemini-3-pro", name="gemini-3-pro", api="google-generative-ai",
               provider="google", base_url="https://example.invalid")


def _tool(name: str) -> Tool:
    return Tool(name=name, description=f"The {name} tool.",
                parameters={"type": "object", "properties": {"x": {"type": "string"}}})


READ, SEARCH, SCHEDULER = _tool("read"), _tool("tool_search"), _tool("scheduler")
SCHEMA = "Loaded 1 deferred tool. Their full schemas follow.\n<functions>...</functions>"


def _loads(*names: str) -> dict:
    """The load record ``tool_search`` writes for ``names`` (``shared.tool_loads``)."""
    return {"loads": [{"name": n, "definition": {
        "name": n, "description": f"The {n} tool.", "parameters": SCHEDULER.parameters}}
        for n in names]}


def _conversation(*, loads: "dict | None" = None, is_error: bool = False):
    """Turn 1 searches for a tool and calls it; turns 2-4 are plain chat."""
    g = Graph()
    u = g.add(Call(role=ROLE_USER, output="List my jobs.", predecessor=None))
    llm = g.add(Call(role=ROLE_LLM, output="You have none.", predecessor=u.id))
    search = g.add(Call(role=ROLE_CODE, name="tool_search", caller=llm.id,
                        input={"select": "scheduler"}, output=SCHEMA,
                        metadata={"expose": "full", "tool_call_id": "call_s",
                                  "details": _loads("scheduler") if loads is None else loads,
                                  **({"is_error": True} if is_error else {})}))
    g.add(Call(role=ROLE_CODE, name="scheduler", caller=llm.id, input={"x": "list"},
               output="no jobs", metadata={"expose": "full", "tool_call_id": "call_j"}))
    covered = [u.id, llm.id]
    prev = llm.id
    for i in range(3):
        u = g.add(Call(role=ROLE_USER, output=f"question {i}", predecessor=prev))
        llm = g.add(Call(role=ROLE_LLM, output=f"answer {i}", predecessor=u.id))
        if i == 0:
            covered += [u.id, llm.id]
        prev = llm.id
    return g, search, covered


def _compact(g: Graph, covered: list[str], carried: "list[str] | None" = None) -> Call:
    metadata: dict = {"covers_ids": covered}
    if carried is not None:
        metadata[CARRIED_TOOL_NAMES] = carried
    return g.add(Call(role=ROLE_LLM, name=SUMMARY_NODE_NAME,
                      output="[Previous conversation summary]\nThe user listed jobs.",
                      predecessor=None, metadata=metadata))


def _tip(g: Graph) -> str:
    return max((n for n in g if not n.caller and n.name != SUMMARY_NODE_NAME), key=lambda n: n.seq).id


def _messages(g: Graph, model=MODEL) -> list:
    ids = render_context(g, head_id=_tip(g), frame_entry_seq=-1)
    return render_dag_messages(g, ids, reasoning_for=model)


def _body(g: Graph) -> dict:
    context = Context(system_prompt="You help.", messages=_messages(g),
                      tools=[READ, SEARCH, SCHEDULER])
    items = convert_responses_messages(MODEL, context, include_system_prompt=False,
                                       native_tool_search=True)
    return cx._build_request_body(MODEL, context, {"session_id": "s1"}, items)


def test_compaction_leaves_the_codex_tools_array_as_it_was():
    g, search, covered = _conversation()
    before = _body(g)
    summary = _compact(g, covered, ["scheduler"])
    after = _body(g)

    assert [t.get("name") or t["type"] for t in before["tools"]] == ["read", "tool_search"]
    assert after["tools"] == before["tools"]
    # One pair in front of the summary loads what it carries.
    kinds = [item.get("type") or item.get("role") for item in after["input"]]
    assert kinds[:3] == ["tool_search_call", "tool_search_output", "message"]
    call, output = after["input"][:2]
    assert call["call_id"] == output["call_id"] and call["call_id"].startswith("carried_")
    # The definition the search first sent, byte for byte.
    first_sent = next(i for i in before["input"] if i.get("type") == "tool_search_output")
    assert output["tools"] == first_sent["tools"]
    # The search itself is summarized with its turn.
    ids = render_context(g, head_id=_tip(g), frame_entry_seq=-1)
    assert ids[0] == summary.id and search.id not in ids
    # Every request after the compaction sends the same bytes.
    assert _body(g) == after


def test_a_summary_written_before_names_were_recorded_carries_what_it_covers():
    g, _search, covered = _conversation()
    summary = _compact(g, covered)  # no carried_tool_names
    assert carried_tools(g, summary)[0]["name"] == "scheduler"
    assert loaded_tools(_messages(g)) == ["scheduler"]


def test_a_summary_that_carries_nothing_sends_no_pair():
    g, _search, covered = _conversation()
    _compact(g, covered, [])
    body = _body(g)
    assert not [i for i in body["input"] if i.get("type", "").startswith("tool_search")]
    assert loaded_tools(_messages(g)) == []


def test_a_second_compaction_still_sends_one_pair():
    g, _search, covered = _conversation()
    _compact(g, covered, ["scheduler"])
    chain = [n.id for n in g if not n.caller and n.name != SUMMARY_NODE_NAME]
    _compact(g, chain[:6], carried_tool_names(g.nodes.values(), chain[:6]))
    body = _body(g)
    assert [i.get("type") for i in body["input"]].count("tool_search_call") == 1
    assert body["input"][2]["content"][0]["text"].startswith("[Previous conversation summary]")


@pytest.mark.parametrize("loads", [{}, {"loads": []}])
def test_a_search_that_loaded_nothing_carries_nothing(loads):
    g, _search, covered = _conversation(loads=loads)
    assert carried_tool_names(g.nodes.values(), covered) == []


def test_carried_names_keep_first_load_order_and_evict_lru_over_window():
    g = Graph()
    u = g.add(Call(role=ROLE_USER, output="go", predecessor=None))
    llm = g.add(Call(role=ROLE_LLM, output="done", predecessor=u.id))

    def code(name, **md):
        return g.add(Call(role=ROLE_CODE, name=name, caller=llm.id, input={}, output="ok",
                          metadata={"tool_call_id": f"c{len(g.nodes)}", **md}))

    code("tool_search", details=_loads("alpha", "beta"))
    code("tool_search", details=_loads("gamma"))
    # Used after gamma was loaded; the record is the one of the Program that alpha ran.
    code("report", model_call={"name": "alpha", "input": "{}", "result": "ok"})
    # A nested call's load is its own run's, not the conversation's.
    g.add(Call(role=ROLE_CODE, name="tool_search", caller=g.nodes[next(reversed(g.nodes))].id,
               input={}, output="ok", metadata={"tool_call_id": "nested", "details": _loads("delta")}))
    covered = [u.id, llm.id]
    # Uncut: exact first-load order matches pre-compaction loaded_tools(messages).
    assert carried_tool_names(g.nodes.values(), covered) == ["alpha", "beta", "gamma"]
    # Over budget: evicts LRU (beta) while keeping surviving tools in first-load order.
    one = len(json.dumps(_loads("alpha")["loads"][0]["definition"])) // 4 + 1
    window = int((2 * one + 1) / 0.05) + 1  # room for two definitions
    assert carried_tool_names(g.nodes.values(), covered, window) == ["alpha", "gamma"]

    # Even when a later-loaded tool is used most recently, surviving order stays first-load.
    code("report", model_call={"name": "gamma", "input": "{}", "result": "ok"})
    code("report", model_call={"name": "beta", "input": "{}", "result": "ok"})
    assert carried_tool_names(g.nodes.values(), covered) == ["alpha", "beta", "gamma"]
    assert carried_tool_names(g.nodes.values(), covered, window) == ["beta", "gamma"]


def test_compaction_keeps_openai_responses_tools_array_order_and_membership():
    """On openai-responses (which sends loaded deferred tools in tools[]),
    compaction must not reorder or drop loaded tools (preventing break_cause=tools:*)."""
    from openprogram.models.providers.adapters.openai_responses.openai_responses import _build_params
    from openprogram.models.providers.recording.capture import RESPONSES, CapturedRequest
    from openprogram.models.providers.types import AgentTool
    from openprogram.models.usage import prefix_fingerprint
    from openprogram.programs import split_tools_for_dispatch
    from openprogram.programs._host.runtime import Tier, set_tier

    responses_model = Model(
        id="gpt-6.1-terra", name="gpt-6.1-terra", api="openai-responses",
        provider="openai", base_url="https://example.invalid",
    )
    web_fetch = _tool("web_fetch")

    async def _run(*_args):
        return None

    def _agent_tool(t: Tool, tier: Tier) -> AgentTool:
        at = AgentTool(**t.model_dump(), label=t.name, execute=_run)
        set_tier(at, tier)
        return at

    all_tools = [
        _agent_tool(READ, Tier.RESIDENT),
        _agent_tool(SEARCH, Tier.RESIDENT),
        _agent_tool(web_fetch, Tier.DEFERRED),
        _agent_tool(SCHEDULER, Tier.DEFERRED),
    ]

    g = Graph()
    u1 = g.add(Call(role=ROLE_USER, output="Fetch page and list jobs.", predecessor=None))
    a1 = g.add(Call(role=ROLE_LLM, output="Done.", predecessor=u1.id))
    # Load web_fetch first, then scheduler, then call scheduler more recently.
    g.add(Call(role=ROLE_CODE, name="tool_search", caller=a1.id, input={"select": "web_fetch"},
               output="loaded", metadata={"expose": "full", "tool_call_id": "call_1",
                                          "details": _loads("web_fetch")}))
    g.add(Call(role=ROLE_CODE, name="tool_search", caller=a1.id, input={"select": "scheduler"},
               output="loaded", metadata={"expose": "full", "tool_call_id": "call_2",
                                          "details": _loads("scheduler")}))
    g.add(Call(role=ROLE_CODE, name="scheduler", caller=a1.id, input={"x": "list"},
               output="ok", metadata={"expose": "full", "tool_call_id": "call_3"}))
    # Failed load must not pollute carried_tool_names.
    g.add(Call(role=ROLE_CODE, name="tool_search", caller=a1.id, input={"select": "ghost"},
               output="err", metadata={"expose": "full", "tool_call_id": "call_err",
                                       "is_error": True, "details": _loads("ghost")}))
    u2 = g.add(Call(role=ROLE_USER, output="Follow up.", predecessor=a1.id))
    a2 = g.add(Call(role=ROLE_LLM, output="Sure.", predecessor=u2.id))
    covered = [u1.id, a1.id]

    def _wire_body():
        msgs = _messages(g, responses_model)
        provider_tools, _ = split_tools_for_dispatch(all_tools, loaded_tools(msgs))
        ctx = Context(system_prompt="You help.", messages=msgs, tools=provider_tools)
        return _build_params(responses_model, ctx, {"session_id": "s_resp"})

    before_body = _wire_body()
    assert [t["name"] for t in before_body["tools"]] == ["read", "tool_search", "web_fetch", "scheduler"]

    carried = carried_tool_names(g.nodes.values(), covered, context_window=200_000)
    assert carried == ["web_fetch", "scheduler"]
    _compact(g, covered, carried)

    after_body = _wire_body()
    assert after_body["tools"] == before_body["tools"]

    fp_before = prefix_fingerprint.fingerprint(
        CapturedRequest(RESPONSES, responses_model.provider, responses_model.api, responses_model.id, before_body)
    )
    fp_after = prefix_fingerprint.fingerprint(
        CapturedRequest(RESPONSES, responses_model.provider, responses_model.api, responses_model.id, after_body)
    )
    _break_at, break_cause = prefix_fingerprint.first_break(fp_before, fp_after)
    assert break_cause is not None and not break_cause.startswith("tools:")


def test_the_compaction_writes_the_carried_names(monkeypatch):
    from openprogram.runtime.context import session_database
    from openprogram.runtime.context.compaction.persistence import Persister

    g, _search, covered = _conversation()
    written: list[dict] = []

    class _Db(HeldStore):
        def get_nodes(self, _sid):
            return list(g.nodes.values())

        def append_message(self, _sid, row):
            written.append(row)

    monkeypatch.setattr(session_database, "default_db", lambda: _Db())
    history = [{"id": nid, "timestamp": 1.0} for nid in covered] + [{"id": "kept", "timestamp": 2.0}]
    assert Persister().insert_summary_node("s1", summary_text="recap", cut_idx=len(covered),
                                           history=history, context_window=200_000)
    extra = written[0]["extra"]
    assert extra[CARRIED_TOOL_NAMES] == ["scheduler"]
    # A request finds the definition by the call that brought it, not by reading every call.
    held = g.nodes[extra[CARRIED_TOOL_RECORDS]["scheduler"]]
    assert first_definitions([held]) == {"scheduler": first_definitions(g.nodes.values())["scheduler"]}


def test_a_bounded_tail_keeps_the_summary_and_notes_after_it():
    """A background turn reads the summary and the newest steps; the note
    that older messages are left out comes right after the summary."""
    from openprogram.runtime.context.engine import DefaultContextEngine
    from openprogram.runtime.context.session_dag.tail import OMITTED_NOTE, bounded_tail

    g, _search, covered = _conversation()
    summary = _compact(g, covered, ["scheduler"])
    ids = render_context(g, head_id=_tip(g), frame_entry_seq=-1)
    kept, omitted = bounded_tail(g, ids, 1)
    assert omitted and kept == [summary.id]
    messages = DefaultContextEngine._with_omitted_note(
        g, kept, render_dag_messages(g, kept, reasoning_for=MODEL))
    assert messages[0].content[0].text.startswith("[Previous conversation summary]")
    assert messages[1].content[0].text == OMITTED_NOTE
    assert loaded_tools(messages) == ["scheduler"]


def test_another_provider_reads_the_summary_first_and_offers_the_tool_in_its_array():
    """Gemini offers a loaded tool in its tools array; a search pair would
    open its request on a function call, which it refuses."""
    from openprogram.models.providers.adapters.google.google import _build_contents
    from openprogram.programs import split_tools_for_dispatch
    from openprogram.programs._host.runtime import Tier, set_tier

    g, _search, covered = _conversation()
    summary = _compact(g, covered, ["scheduler"])
    messages = _messages(g, GEMINI)
    contents = _build_contents(Context(system_prompt="You help.", messages=messages, tools=[]), GEMINI)
    assert contents[0]["role"] == "model"
    assert [p["text"] for p in contents[0]["parts"]] == [summary.output]
    assert not [p for c in contents for p in c["parts"] if "functionCall" in p or "functionResponse" in p]

    from openprogram.models.providers.types import AgentTool

    async def _run(*_args):
        return None
    deferred = AgentTool(**SCHEDULER.model_dump(), label="scheduler", execute=_run)
    set_tier(deferred, Tier.DEFERRED)
    provider, _catalog = split_tools_for_dispatch([deferred], loaded_tools(messages))
    assert [t.name for t in provider] == ["scheduler"]


def test_compaction_retains_guide_autoloaded_tools():
    from openprogram.models.providers.types import AgentTool
    from openprogram.programs import split_tools_for_dispatch
    from openprogram.programs._host.runtime import Tier, set_tier

    g = Graph()
    u = g.add(Call(role=ROLE_USER, output="Update.", predecessor=None))
    llm = g.add(Call(role=ROLE_LLM, output="Checked.", predecessor=u.id))
    g.add(Call(
        role=ROLE_CODE,
        name="self_update",
        caller=llm.id,
        input={"action": "status"},
        output="ok",
        metadata={"expose": "full", "tool_call_id": "call_g", "details": _loads("scheduler")},
    ))
    u2 = g.add(Call(role=ROLE_USER, output="Next", predecessor=llm.id))
    g.add(Call(role=ROLE_LLM, output="Done", predecessor=u2.id))
    covered = [u.id, llm.id]

    carried = carried_tool_names(g.nodes.values(), covered)
    assert carried == ["scheduler"]
    summary = _compact(g, covered, carried)
    assert carried_tools(g, summary)[0]["name"] == "scheduler"
    messages = _messages(g, GEMINI)
    assert loaded_tools(messages) == ["scheduler"]

    async def _run(*_args):
        return None
    deferred = AgentTool(**SCHEDULER.model_dump(), label="scheduler", execute=_run)
    set_tier(deferred, Tier.DEFERRED)
    provider, _catalog = split_tools_for_dispatch([deferred], loaded_tools(messages))
    assert [t.name for t in provider] == ["scheduler"]
