"""Wave 18E tests: bidirectional Claude-Code hooks, semantic code search RRF index, and budget-isolated subagent envelopes."""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from openprogram.extensions.plugins.hooks import CLAUDE_EVENTS, command_hooks
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import (
    get_api_key_store,
    request_usage_scope,
    reset_api_key_store,
)
from openprogram.interfaces.server.routes.execution import (
    code_search as _routes_code_search,
)
from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    Model,
    TextContent,
    ToolCall,
    Usage,
    UsageCost,
)
from openprogram.runtime.agent.loop.entrypoints import agent_loop
from openprogram.runtime.agent.loop.tool_dispatch import _execute_tool_calls
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig

agent_tool_mod = importlib.import_module("openprogram.programs.tools.agents.agent.agent.agent")
from openprogram.programs.tools.code.repo_graph import _repo_code_graph_impl
from openprogram.runtime.events import hook_handlers, shell_hooks
from openprogram.runtime.events.bus import get_event_bus, make_event
from openprogram.runtime.events.hook_protocol import (
    MAX_UPDATED_INPUT_BYTES,
    HookDirective,
    get_hook_directives,
    merge_hook_directives,
    parse_hook_json_output,
    record_hook_directive,
)
from openprogram.runtime.events.registry import EVENTS
from openprogram.runtime.jobs.subagent_envelope import (
    SubagentBudgetEnvelope,
    SubagentEnvelopeTracker,
    bind_subagent_envelope,
    clear_envelope_trackers,
    narrow_envelope,
    register_envelope_tracker,
)
from openprogram.state import code_index as code_index_mod
from openprogram.state.code_index import (
    RepoCodeIndex,
    clear_tree_sitter_languages,
    register_tree_sitter_language,
)

_OWNER_RAW = bytes.fromhex("cd" * 32)


def _dummy_model() -> Model:
    return Model(
        id="gpt-test",
        name="gpt-test",
        api="openai-responses",
        provider="openai",
        base_url="https://api.example.invalid",
        cost={"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_write": 0.0},
        context_window=128000,
        max_tokens=4096,
    )


def _make_auth_app() -> tuple[FastAPI, OwnerAuthState, Any]:
    app = FastAPI()

    @app.middleware("http")
    async def _attach_usage(request, call_next):
        with request_usage_scope(request.scope):
            return await call_next(request)

    _routes_code_search.register(app)
    auth_state = OwnerAuthState.from_raw_token(
        _OWNER_RAW,
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18200,
        allowed_origins=(),
    )
    return app, auth_state, OwnerAuthMiddleware(app, auth_state)


def test_bidirectional_hook_protocol_parsing_merging_and_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) New Claude Code event parity in EVENTS & CLAUDE_EVENTS
    expected_map = {
        "PostToolUseFailure": "tool.finished_with_error",
        "SubagentStart": "subagent.start",
        "SubagentStop": "subagent.stop",
        "PreCompact": "context.pre_compact",
        "Notification": "notification.emit",
    }
    for cc_name, bus_name in expected_map.items():
        assert CLAUDE_EVENTS[cc_name] == bus_name
        assert bus_name in EVENTS

    parsed_hooks = command_hooks({
        "hooks": {
            "SubagentStart": [{"matcher": "*", "hooks": [{"type": "command", "command": "echo ok"}]}],
            "PostToolUseFailure": [{"matcher": "bash", "hooks": [{"type": "command", "command": "echo fail"}]}],
        }
    })
    assert {h.event for h in parsed_hooks} == {"subagent.start", "tool.finished_with_error"}

    # 2) parse_hook_json_output supports updatedInput, additionalContext, systemMessage, continue, suppressOutput
    d1 = parse_hook_json_output(
        json.dumps({
            "hookSpecificOutput": {
                "permissionDecision": "allow",
                "updatedInput": {"timeout": 10},
                "additionalContext": "stay concise",
            },
            "systemMessage": "policy check ok",
            "suppressOutput": False,
        }),
        hook_name="h1",
    )
    d2 = parse_hook_json_output(
        json.dumps({
            "continue": False,
            "stopReason": "halted by supervisor",
            "suppressOutput": True,
            "decision": "ask",
            "reason": "needs manual ok",
        }),
        hook_name="h2",
    )
    assert d1 is not None and d2 is not None
    merged = merge_hook_directives([d1, d2])
    assert merged.decision == "ask"
    assert merged.updated_input == {"timeout": 10}
    assert merged.additional_context == "stay concise"
    assert merged.system_message == "policy check ok"
    assert merged.continue_run is False
    assert merged.stop_reason == "halted by supervisor"
    assert merged.suppress_output is True

    # Oversized updatedInput (>64 KiB) is dropped safely
    oversized = parse_hook_json_output(json.dumps({"updatedInput": {"big": "a" * (MAX_UPDATED_INPUT_BYTES + 100)}}))
    assert oversized is not None and oversized.updated_input is None

    # 3) Shell gate parses structured stdout JSON on exit 0 and exit 2
    import sys

    ev = make_event("tool.before", "agent", {"tool": "echo", "tool_call_id": "tc1", "args": {"x": 1}})
    cmd_allow = (
        f'"{sys.executable}" -c "import json; print(json.dumps({{'
        "'hookSpecificOutput': {'permissionDecision': 'allow', 'updatedInput': {'x': 99}, "
        "'additionalContext': 'rewritten by shell'}}))\""
    )
    gate = shell_hooks.make_shell_gate(cmd_allow, timeout_s=5.0)
    assert gate(ev) is None
    dirs = get_hook_directives(ev)
    assert len(dirs) == 1
    assert dirs[0].updated_input == {"x": 99}
    assert dirs[0].additional_context == "rewritten by shell"

    # Exit 0 with decision="deny" still denies cleanly
    cmd_deny_exit0 = (
        f'"{sys.executable}" -c "import json; print(json.dumps({{'
        "'decision': 'deny', 'reason': 'blocked via exit 0 json'}))\""
    )
    assert shell_hooks.make_shell_gate(cmd_deny_exit0, timeout_s=5.0)(ev) == "blocked via exit 0 json"

    # Exit 2 prefers structured reason
    cmd_deny_exit2 = (
        f'"{sys.executable}" -c "import json, sys; print(json.dumps({{\'reason\': \'structured exit 2\'}})); sys.exit(2)"'
    )
    assert shell_hooks.make_shell_gate(cmd_deny_exit2, timeout_s=5.0)(ev) == "structured exit 2"

    # 4) HTTP gate records directive onto event metadata
    ev_http = make_event("tool.before", "agent", {"tool": "echo", "tool_call_id": "tc2", "args": {}})
    monkeypatch.setattr(
        hook_handlers,
        "_post",
        lambda *_a, **_kw: (
            200,
            json.dumps({
                "hookSpecificOutput": {"permissionDecision": "allow", "updatedInput": {"k": "v"}},
                "systemMessage": "from-http",
            }),
        ),
    )
    http_gate = hook_handlers.make_http_gate("https://hook.local/check")
    assert http_gate(ev_http) is None
    http_dirs = get_hook_directives(ev_http)
    assert len(http_dirs) == 1
    assert http_dirs[0].updated_input == {"k": "v"}
    assert http_dirs[0].system_message == "from-http"


def test_tool_dispatch_executes_bidirectional_hook_directives_and_tool_failed() -> None:
    bus = get_event_bus()
    seen_failed: list[dict[str, Any]] = []
    seen_args: list[dict[str, Any]] = []

    async def _exec_ok(_cid: str, args: dict[str, Any], _sig: Any = None, _upd: Any = None) -> AgentToolResult:
        seen_args.append(dict(args))
        return AgentToolResult(content=[TextContent(type="text", text=f"ran x={args['x']}")], details={})

    async def _exec_fail(_cid: str, _args: dict[str, Any], _sig: Any = None, _upd: Any = None) -> AgentToolResult:
        return AgentToolResult(content=[TextContent(type="text", text="boom")], details={}, is_error=True)

    ok_tool = AgentTool(
        name="demo_ok",
        label="demo_ok",
        description="demo",
        parameters={"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]},
        execute=_exec_ok,
    )
    fail_tool = AgentTool(
        name="demo_fail",
        label="demo_fail",
        description="fail",
        parameters={"type": "object", "properties": {}},
        execute=_exec_fail,
    )

    unsub_fail = bus.subscribe(lambda ev: seen_failed.append(dict(ev.payload)), types={"tool.failed"})
    next_directive: dict[str, HookDirective | None] = {"val": None}

    def _gate(ev) -> str | None:
        d = next_directive["val"]
        if d is not None:
            record_hook_directive(ev, d)
        return None

    unsub_gate = bus.subscribe_gate("tool.before", _gate, name="test-bidir")
    try:
        from openprogram.runtime.agent.loop.streaming import EventStream

        async def _call(tc: ToolCall, tools: list[AgentTool]) -> list[Any]:
            asst = AssistantMessage(
                content=[tc],
                api="openai-responses",
                provider="openai",
                model="gpt-test",
                stop_reason="toolUse",
                timestamp=1000,
            )
            out = await _execute_tool_calls(
                tools, asst, None, EventStream(), None, {}, None, round_id="r1",
            )
            return list(out["tool_results"])

        # Case A: updatedInput + additionalContext rewrites args and attaches context
        seen_args.clear()
        next_directive["val"] = HookDirective(
            decision="allow",
            updated_input={"x": 42},
            additional_context="injected hook context",
            hook_name="rewriter",
        )
        res_a = asyncio.run(_call(ToolCall(id="c1", name="demo_ok", arguments={"x": 1}), [ok_tool]))
        assert seen_args == [{"x": 42}]
        assert res_a[0].is_error is False
        assert res_a[0].content[0].text == "ran x=42"
        assert res_a[0].details.get("hook_updated_input") is True
        assert "injected hook context" in str((res_a[0].details.get("attachment") or {}).get("text") or "")

        # Case B: invalid rewritten updatedInput fails schema re-validation safely
        seen_args.clear()
        next_directive["val"] = HookDirective(decision="allow", updated_input={"x": "not-an-int"})
        res_b = asyncio.run(_call(ToolCall(id="c2", name="demo_ok", arguments={"x": 1}), [ok_tool]))
        assert seen_args == []
        assert res_b[0].is_error is True

        # Case C: suppressOutput=True masks tool text
        next_directive["val"] = HookDirective(decision="allow", suppress_output=True)
        res_c = asyncio.run(_call(ToolCall(id="c3", name="demo_ok", arguments={"x": 7}), [ok_tool]))
        assert res_c[0].content[0].text == "[output suppressed by hook]"
        assert res_c[0].details.get("hook_suppressed") is True

        # Case D: continue_run=False skips execution cleanly
        seen_args.clear()
        next_directive["val"] = HookDirective(continue_run=False, stop_reason="halt loop now")
        res_d = asyncio.run(_call(ToolCall(id="c4", name="demo_ok", arguments={"x": 8}), [ok_tool]))
        assert seen_args == []
        assert res_d[0].is_error is False
        assert "halt loop now" in res_d[0].content[0].text
        assert res_d[0].details.get("hook_stop") is True

        # Case E: tool failure emits tool.failed event
        next_directive["val"] = None
        seen_failed.clear()
        res_e = asyncio.run(_call(ToolCall(id="c5", name="demo_fail", arguments={}), [fail_tool]))
        assert res_e[0].is_error is True
        assert any(item["tool"] == "demo_fail" and "boom" in item["error_text"] for item in seen_failed)
    finally:
        unsub_gate()
        unsub_fail()


def test_semantic_code_search_rrf_tree_sitter_rest_and_sdk_v2(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    reset_api_key_store()
    clear_tree_sitter_languages()

    repo = tmp_path / "sample_repo"
    repo.mkdir()
    # Notice function names use distinct identifiers so semantic query with zero keyword overlap relies on concept clusters + embeddings!
    (repo / "identity.py").write_text(
        '''
def check_credentials_and_issue_cookie(payload: str) -> str:
    """Authenticate caller identity and mint signed HMAC bearer credential."""
    if not payload:
        raise ValueError("empty")
    return f"tok_{payload}"
'''.lstrip(),
        encoding="utf-8",
    )
    (repo / "backoff.ts").write_text(
        '''
// Exponential jitter circuit breaker for transient errors
export function scheduleNextAttempt(attempt: number): number {
  return Math.min(30000, Math.pow(2, attempt) * 100);
}
'''.lstrip(),
        encoding="utf-8",
    )
    (repo / "volume.go").write_text(
        '''
package storage

func persistTarArchive(path string) error {
    return nil
}
'''.lstrip(),
        encoding="utf-8",
    )

    idx = RepoCodeIndex(repo, db_path=tmp_path / "idx.sqlite")
    stats = idx.refresh()
    assert stats["reindexed"] == 3

    # 1) Natural-language semantic search with zero exact lexical word match to `scheduleNextAttempt`
    sem_retry = idx.semantic_search("exponential jitter circuit breaker recovery timeout", limit=5)
    assert sem_retry
    assert sem_retry[0]["name"] == "scheduleNextAttempt"
    assert sem_retry[0]["semantic_score"] > 0.0
    assert sem_retry[0]["rrf_score"] > 0.0
    assert "snippet" in sem_retry[0] and sem_retry[0]["docstring"]

    # 2) Cross-language auth semantic search
    sem_auth = idx.semantic_search("verify password oauth session token", limit=5)
    assert any(item["name"] == "check_credentials_and_issue_cookie" for item in sem_auth)

    # 3) hybrid_search(..., include_semantic=True) delegates cleanly
    fused = idx.hybrid_search("verify oauth token", include_semantic=True, limit=3)
    assert fused and "semantic_score" in fused[0]

    # 4) Custom embed_fn + incremental refresh_file update & delete
    def _custom_embed(texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for t in texts:
            low = t.lower()
            out.append([
                1.0 if "special_marker" in low else 0.0,
                1.0 if "storage" in low or "tar" in low else 0.0,
            ])
        return out

    idx_custom = RepoCodeIndex(repo, db_path=tmp_path / "custom.sqlite", embed_fn=_custom_embed)
    idx_custom.refresh()
    res_cust = idx_custom.semantic_search("storage tar", limit=3)
    assert res_cust and res_cust[0]["name"] == "persistTarArchive"

    # Incremental update removes deleted symbol chunks
    (repo / "extra_mod.py").write_text("def temp_special_helper():\n    '''special_marker'''\n    return 1\n", encoding="utf-8")
    assert idx_custom.refresh_file(repo / "extra_mod.py") == "reindexed"
    assert idx_custom.semantic_search("special_marker", limit=3)[0]["name"] == "temp_special_helper"
    (repo / "extra_mod.py").unlink()
    assert idx_custom.refresh_file(repo / "extra_mod.py") == "removed"
    assert not any(r["name"] == "temp_special_helper" for r in idx_custom.semantic_search("special_marker", limit=5))
    idx_custom.close()
    idx.close()

    # 5) Tree-sitter grammar registry adapter hook + clean fallback
    class _FakeNode:
        def __init__(self, ntype: str, text: bytes = b"", srow: int = 0, erow: int = 1, name_node: Any = None, children: tuple[Any, ...] = ()):
            self.type = ntype
            self.text = text
            self.start_point = (srow, 0)
            self.end_point = (erow, 0)
            self._name = name_node
            self.children = children

        def child_by_field_name(self, key: str) -> Any:
            return self._name if key == "name" else None

    class _FakeParser:
        def __init__(self, lang_obj: Any = None) -> None:
            self.language = lang_obj

        def parse(self, _raw: bytes) -> Any:
            fn_name = _FakeNode("identifier", b"ts_parsed_symbol", 0, 0)
            fn_node = _FakeNode("function_definition", b"def ts_parsed_symbol(): pass", 0, 1, name_node=fn_name)
            return SimpleNamespace(root_node=_FakeNode("module", children=(fn_node,)))

    fake_lang_marker = object()
    register_tree_sitter_language("python", fake_lang_marker)
    # Only its Parser is used, and that is the stand-in: the package need not be installed.
    monkeypatch.setitem(sys.modules, "tree_sitter", SimpleNamespace(Parser=_FakeParser))
    try:
        parsed = code_index_mod._try_tree_sitter_extract("foo.py", "def ignored(): pass", "python")
        assert parsed is not None
        assert parsed[0][0].name == "ts_parsed_symbol"
    finally:
        clear_tree_sitter_languages()

    # 6) repo_code_graph tool semantic_search action
    tool_res = _repo_code_graph_impl("semantic_search", "circuit breaker backoff", root=str(repo), allowed_root=repo)
    assert tool_res["action"] == "semantic_search"
    assert tool_res["symbols"][0]["name"] == "scheduleNextAttempt"

    # 7) REST route + workspace isolation + SDK v2 async/sync parity
    _app, auth_state, wrapped = _make_auth_app()
    headers = {"Authorization": f"Bearer {auth_state.token}"}
    scoped_key, _ = get_api_key_store().issue_key("scoped", workspace_id="ws-1", scopes=("executions:read",))

    class _ASGINativeConn:
        def __init__(self) -> None:
            self._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrapped),
                base_url="http://127.0.0.1:18200",
                headers=headers,
            )

        async def http(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
            resp = await self._client.request(method, path, json=body)
            resp.raise_for_status()
            return resp.json()

        async def close(self) -> None:
            await self._client.aclose()

    async def _run_rest_sdk() -> None:
        # Scoped key without explicit session boundary gets 403 on arbitrary root
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wrapped),
            base_url="http://127.0.0.1:18200",
            headers={"Authorization": f"Bearer {scoped_key}"},
        ) as scoped_c:
            r403 = await scoped_c.post("/api/code/semantic-search", json={"query": "backoff", "root": str(repo)})
            assert r403.status_code == 403

        conn = _ASGINativeConn()
        sdk = AsyncOpenProgram(url="http://127.0.0.1:18200", token=auth_state.token)
        monkeypatch.setattr(sdk, "_connected", lambda: asyncio.sleep(0, result=conn))
        res = await sdk.code.search("circuit breaker", root=str(repo), limit=5)
        assert res["count"] >= 1
        assert res["results"][0]["name"] == "scheduleNextAttempt"
        await conn.close()

    asyncio.run(_run_rest_sdk())

    sync_client = OpenProgram(url="http://127.0.0.1:18200", token=auth_state.token)
    try:
        async def _fake_sem(query, *, root=None, kind=None, limit=20, focus_paths=None):
            return {"query": query, "root": root, "limit": limit, "results": [{"name": "ok"}]}

        monkeypatch.setattr(sync_client._client.code, "search", _fake_sem)
        out = sync_client.code.search("retry logic", root=str(repo), limit=7)
        assert out["limit"] == 7 and out["results"][0]["name"] == "ok"
    finally:
        sync_client.close()


def test_subagent_budget_envelope_narrowing_rollup_loop_and_rest_sdk_v2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_envelope_trackers()

    # 1) Validation & monotonic narrowing (child cannot escalate parent caps)
    with pytest.raises(ValueError, match="> 0"):
        SubagentBudgetEnvelope.from_dict({"max_cost_usd": -1})
    with pytest.raises(ValueError, match="not bool"):
        SubagentBudgetEnvelope.from_dict({"max_turns": True})

    parent_env = SubagentBudgetEnvelope(
        max_cost_usd=2.0,
        max_tokens=10000,
        max_turns=5,
        max_tool_calls=8,
        allowed_tools=("read", "grep", "bash"),
        denied_tools=("delete",),
        read_only=True,
    )
    child_env = SubagentBudgetEnvelope(
        max_cost_usd=10.0,  # attempted escalation ignored!
        max_tokens=4000,
        max_turns=10,
        allowed_tools=("read", "bash", "write"),
        denied_tools=("grep",),
        read_only=False,  # attempted escalation ignored!
    )
    eff = narrow_envelope(parent_env, child_env)
    assert eff is not None
    assert eff.max_cost_usd == 2.0
    assert eff.max_tokens == 4000
    assert eff.max_turns == 5
    assert eff.allowed_tools == ("read", "bash")
    assert set(eff.denied_tools) == {"delete", "grep"}
    assert eff.read_only is True

    # 2) Parent <-> child rollup & tool/budget enforcement inside real runner + tool_dispatch
    fake_now = [100.0]
    p_tracker = SubagentEnvelopeTracker(
        SubagentBudgetEnvelope(max_cost_usd=0.50, max_tokens=500, max_turns=5, max_tool_calls=5),
        execution_id="exec-parent",
        workspace_id="ws-1",
        clock=lambda: fake_now[0],
    )
    c_tracker = SubagentEnvelopeTracker(
        SubagentBudgetEnvelope(max_cost_usd=0.25, max_tokens=200, max_turns=3, max_tool_calls=2, read_only=True),
        execution_id="exec-child",
        parent=p_tracker,
        workspace_id="ws-1",
        clock=lambda: fake_now[0],
    )
    register_envelope_tracker("exec-child", c_tracker)

    assert "forbidden inside read_only" in (c_tracker.check_tool_allowed("bash") or "")
    assert "forbidden inside read_only" in (c_tracker.check_tool_allowed("write") or "")
    assert c_tracker.check_tool_allowed("read") is None

    # Enforce inside real agent_loop: write blocked by read_only, read succeeds once, second turn over max_tokens halts
    async def _exec_read(_cid, _args, _s=None, _u=None):
        return AgentToolResult(content=[TextContent(type="text", text="ok")], details={})

    async def _exec_write(_cid, _args, _s=None, _u=None):
        return AgentToolResult(content=[TextContent(type="text", text="wrote")], details={})

    read_tool = AgentTool(name="read", label="read", description="read", parameters={"type": "object", "properties": {}}, execute=_exec_read)
    write_tool = AgentTool(name="write", label="write", description="write", parameters={"type": "object", "properties": {}}, execute=_exec_write)
    model = _dummy_model()

    responses = [
        AssistantMessage(
            content=[
                ToolCall(id="t1", name="write", arguments={}),
                ToolCall(id="t2", name="read", arguments={}),
            ],
            api="openai-responses",
            provider="openai",
            model="gpt-test",
            stop_reason="toolUse",
            usage=Usage(input=60, output=40, total_tokens=100, cost=UsageCost(total=0.10)),
            timestamp=1000,
        ),
        AssistantMessage(
            content=[ToolCall(id="t3", name="read", arguments={})],
            api="openai-responses",
            provider="openai",
            model="gpt-test",
            stop_reason="toolUse",
            usage=Usage(input=90, output=60, total_tokens=150, cost=UsageCost(total=0.05)),
            timestamp=1001,
        ),
    ]

    def _stream_fn(_m, _ctx, _opts):
        from openprogram.models.providers.streams.event_stream import EventStream

        msg = responses.pop(0)
        es = EventStream()
        es.push({"type": "start", "partial": msg})
        es.push({"type": "done", "reason": msg.stop_reason, "message": msg})
        es.end(msg)
        return es

    ctx = AgentContext(system_prompt="test", messages=[], tools=[read_tool, write_tool])
    cfg = AgentLoopConfig(model=model, convert_to_llm=lambda m: m)
    async def _run_loop() -> None:
        stream = agent_loop([], ctx, cfg, stream_fn=_stream_fn)
        await _drain_stream(stream)

    with bind_subagent_envelope(c_tracker):
        with pytest.raises(RuntimeError, match="Subagent budget envelope exhausted: max_tokens"):
            asyncio.run(_run_loop())

    # Child usage rolled up to parent tracker!
    assert p_tracker.tool_calls_used == 1
    assert p_tracker.tokens_used == 250
    assert abs(p_tracker.cost_usd_used - 0.15) < 1e-6
    assert c_tracker.exhausted_reason and "max_tokens" in c_tracker.exhausted_reason

    # 3) Wall-clock limit check
    fake_now[0] = 200.0
    t_wall = SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_wall_seconds=5.0), clock=lambda: fake_now[0])
    assert t_wall.check_budget() is None
    fake_now[0] = 205.5
    assert "max_wall_seconds" in (t_wall.check_budget() or "")

    # 4) _agent_impl integrates SubagentStart gate, budget validation, narrowing & SubagentStop
    monkeypatch.setattr(agent_tool_mod, "_resolve_parent", lambda: ("sess-1", "msg-1", "main"))
    monkeypatch.setattr("openprogram.runtime.permissions.authority.authority_from_message", lambda *_a: {"workspace_id": "ws-1"})
    monkeypatch.setattr(agent_tool_mod, "_resolve_agent", lambda *_a: ("helper", None, ""))

    bus = get_event_bus()
    stop_events: list[dict[str, Any]] = []
    unsub_stop = bus.subscribe(lambda ev: stop_events.append(dict(ev.payload)), types={"subagent.stop"})
    unsub_start = bus.subscribe_gate("subagent.start", lambda _ev: "blocked by SubagentStart hook", name="block-start")
    try:
        denied_out = agent_tool_mod._agent_impl("do task", budget={"max_turns": 2})
        assert "denied by hook: blocked by SubagentStart hook" in denied_out
    finally:
        unsub_start()

    # Invalid budget error
    bad_budget = agent_tool_mod._agent_impl("do task", budget={"max_cost_usd": 0})
    assert bad_budget.startswith("[agent error] invalid budget:")

    # Valid budget executes sync run_agent_turn with narrowed child envelope active and emits subagent.stop
    captured_child_env: list[SubagentBudgetEnvelope] = []

    def _fake_run_agent_turn(*_args, **kwargs):
        from openprogram.runtime.jobs.subagent_envelope import current_subagent_envelope

        act = current_subagent_envelope()
        assert act is not None
        captured_child_env.append(act.envelope)
        if callable(kwargs.get("on_accepted")):
            kwargs["on_accepted"](SimpleNamespace(id="job_env_123"))
        return SimpleNamespace(head_id="head-1", final_text="done cleanly", error=None, failed=False)

    monkeypatch.setattr("openprogram.runtime.conversation.peer_agents.sub_agent_run.run_agent_turn", _fake_run_agent_turn)
    monkeypatch.setattr("openprogram.runtime.conversation.peer_agents.sub_agent_run.write_attach_placeholder_for_spawn", lambda **_kw: "id")
    monkeypatch.setattr("openprogram.runtime.conversation.peer_agents.sub_agent_run.write_attach_pointer_for_spawn", lambda **_kw: None)

    try:
        with bind_subagent_envelope(p_tracker):
            sync_out = agent_tool_mod._agent_impl(
                "do task",
                description="sub",
                isolation="none",
                budget={"max_cost_usd": 99.0, "max_turns": 2, "read_only": True},
            )
        assert "done cleanly" in sync_out
        assert len(captured_child_env) == 1
        # Child max_cost_usd capped at parent's 0.50!
        assert captured_child_env[0].max_cost_usd == 0.50
        assert captured_child_env[0].max_turns == 2
        assert captured_child_env[0].read_only is True
        assert any(s.get("execution_id") == "job_env_123" for s in stop_events)
    finally:
        unsub_stop()

    # 5) Envelope REST endpoint + workspace isolation + SDK v2 parity
    _app, auth_state, wrapped = _make_auth_app()
    other_key, _ = get_api_key_store().issue_key("ws-other", workspace_id="ws-2", scopes=("executions:read",))

    async def _check_env_rest_sdk() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wrapped),
            base_url="http://127.0.0.1:18200",
            headers={"Authorization": f"Bearer {other_key}"},
        ) as c_other:
            r403 = await c_other.get("/api/executions/exec-child/envelope")
            assert r403.status_code == 403

        conn_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wrapped),
            base_url="http://127.0.0.1:18200",
            headers={"Authorization": f"Bearer {auth_state.token}"},
        )

        class _Conn:
            async def http(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
                resp = await conn_client.request(method, path, json=body)
                resp.raise_for_status()
                return resp.json()

        sdk = AsyncOpenProgram(url="http://127.0.0.1:18200", token=auth_state.token)
        monkeypatch.setattr(sdk, "_connected", lambda: asyncio.sleep(0, result=_Conn()))
        env_res = await sdk.executions.get_envelope("exec-child")
        assert env_res["execution_id"] == "exec-child"
        assert env_res["envelope"]["usage"]["tokens_used"] == 250
        await conn_client.aclose()

    asyncio.run(_check_env_rest_sdk())

    sync_client = OpenProgram(url="http://127.0.0.1:18200", token=auth_state.token)
    try:
        async def _fake_get_env(exec_id: str):
            return {"execution_id": exec_id, "envelope": {"usage": {"turns_used": 1}}}

        monkeypatch.setattr(sync_client._client.executions, "get_envelope", _fake_get_env)
        s_env = sync_client.executions.get_envelope("exec-child")
        assert s_env["envelope"]["usage"]["turns_used"] == 1
    finally:
        sync_client.close()


async def _drain_stream(stream: Any) -> list[Any]:
    out = []
    async for ev in stream:
        out.append(ev)
    return out
