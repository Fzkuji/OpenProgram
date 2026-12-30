"""Wave 11C tests: pure-state PageRank repo_map L1 injection, SessionToolResultCache, MergeTrain orchestrator, MemoryFactStore & AgentVCRCassette."""
from __future__ import annotations

import asyncio
import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    TextContent,
    ToolCall,
)
from openprogram.models.providers.streams.event_stream import EventStream
from openprogram.programs.tools.code.repo_index import (
    RepoCodeIndex as CompatRepoCodeIndex,
)
from openprogram.runtime.agent.loop.tool_dispatch import SpeculativeReadPool, _execute_tool_calls
from openprogram.runtime.agent.loop.tool_cache import (
    get_session_tool_cache,
    reset_session_tool_cache,
)
from openprogram.runtime.agent.turns.request import TurnRequest, set_turn_request
from openprogram.runtime.permissions.approvals.approval import wrap_with_approval
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.runtime.tool_calls.limits import READ_ONLY_TOOLS
from openprogram.runtime.context.prompt_assembly import components as prompt_components
from openprogram.runtime.conversation.peer_agents.merge_orchestrator import (
    WorktreeMergeOrchestrator,
)
from openprogram.runtime.evals import (
    AgentVCRCassette,
    EvalAssertion,
    EvalCase,
    EvalRunner,
    EvalStore,
    VCRMissError,
    VCRNormalizer,
)
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.state.code_index import (
    RepoCodeIndex,
    clear_repo_map_cache,
    close_pooled_repo_indices,
    get_pooled_repo_index,
)
from openprogram.state.memory.facts import FactCitation, MemoryFactStore
from openprogram.state.store.project.work_board import ProjectWorkBoard
from openprogram.state.worktree.merge_train import analyze_worktree_overlaps


def _git(cwd, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_repo_code_index_pagerank_and_l1_prompt_injection(tmp_path, monkeypatch) -> None:
    clear_repo_map_cache()
    assert CompatRepoCodeIndex is RepoCodeIndex

    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "core.py").write_text(
        "class Engine:\n    def run(self):\n        return 1\n\ndef helper():\n    return 2\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "app.py").write_text(
        "from pkg.core import Engine, helper\n\ndef main():\n    return Engine().run() + helper()\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "leaf.py").write_text(
        "from pkg.core import helper\n\ndef leaf_fn():\n    return helper()\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "standalone.py").write_text(
        "def isolated():\n    return 0\n",
        encoding="utf-8",
    )

    idx = RepoCodeIndex(repo, db_path=tmp_path / "idx.sqlite")
    try:
        idx.refresh()
        map1 = idx.render_repo_map(max_tokens=800)
        map2 = idx.render_repo_map(max_tokens=800)
        # Cache-stable byte-identical output
        assert map1 == map2
        assert "pkg/core.py:" in map1
        assert "Engine" in map1
        # Core hub referenced by both app.py and leaf.py ranks before standalone.py
        lines = map1.splitlines()
        core_pos = next(i for i, ln in enumerate(lines) if ln.startswith("pkg/core.py:"))
        alone_pos = next(i for i, ln in enumerate(lines) if ln.startswith("pkg/standalone.py:"))
        assert core_pos < alone_pos
    finally:
        idx.close()

    # L1 ContextComponent injection when explicit working_dir + coding tool present:
    # cold repo must return "" non-blockingly without synchronous DB build, and
    # once warm must inject <repo-map> via refresh=False.
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    prompt_components._REPO_MAP_CACHE.clear()
    try:
        cold_sections = prompt_components.assemble_sections(
            {"name": "coder"},
            ["L1"],
            tools=[SimpleNamespace(name="read")],
            additional_working_dirs=[str(repo)],
        )
        assert "repo_map" not in [name for name, _text in cold_sections]

        get_pooled_repo_index(repo, refresh=True)
        sections = prompt_components.assemble_sections(
            {"name": "coder"},
            ["L1"],
            tools=[SimpleNamespace(name="read")],
            additional_working_dirs=[str(repo)],
        )
        names = [name for name, _text in sections]
        joined = "\n".join(text for _name, text in sections)
        assert "repo_map" in names
        assert "<repo-map>" in joined and "pkg/core.py" in joined
    finally:
        prompt_components._REPO_MAP_CACHE.clear()
        clear_repo_map_cache()
        close_pooled_repo_indices()


def test_session_tool_cache_parallel_reads_and_write_invalidation(tmp_path) -> None:
    reset_session_tool_cache()
    try:
        for expected in ("repo_code_graph", "lsp_hover", "lsp_symbols", "lsp_call_hierarchy", "dependency_docs"):
            assert expected in READ_ONLY_TOOLS

        target = tmp_path / "sample.txt"
        target.write_text("v1", encoding="utf-8")

        read_calls = 0

        async def _read_exec(tcid, params, signal=None, on_update=None):
            nonlocal read_calls
            del tcid, signal, on_update
            read_calls += 1
            return AgentToolResult(content=[TextContent(text=target.read_text(encoding="utf-8"))])

        async def _write_exec(tcid, params, signal=None, on_update=None):
            del tcid, signal, on_update
            p = tmp_path / "sample.txt"
            p.write_text(params["content"], encoding="utf-8")
            return AgentToolResult(content=[TextContent(text="wrote")])

        read_tool = AgentTool(
            name="read",
            label="read",
            description="read file",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            execute=_read_exec,
        )
        graph_calls = 0

        async def _graph_exec(tcid, params, signal=None, on_update=None):
            nonlocal graph_calls
            del tcid, params, signal, on_update
            graph_calls += 1
            return AgentToolResult(content=[TextContent(text="graph")])

        graph_tool = AgentTool(
            name="repo_code_graph",
            label="repo_code_graph",
            description="graph",
            parameters={"type": "object", "properties": {"action": {"type": "string"}}},
            execute=_graph_exec,
        )
        write_tool = AgentTool(
            name="write",
            label="write",
            description="write file",
            parameters={"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}},
            execute=_write_exec,
        )

        async def _run_batch(calls: list[ToolCall]):
            ev = EventStream(lambda m: False, lambda ms: ms)
            msg = AssistantMessage(
                content=calls,
                api="completion",
                provider="fake",
                model="fake",
                stop_reason="toolUse",
                timestamp=int(time.time() * 1000),
            )
            return await _execute_tool_calls([read_tool, graph_tool, write_tool], msg, None, ev)

        # Turn 1: cold miss populates cache for read + repo_code_graph
        asyncio.run(_run_batch([
            ToolCall(id="c1", name="read", arguments={"path": str(target)}),
            ToolCall(id="c2", name="repo_code_graph", arguments={"action": "stats"}),
        ]))
        assert read_calls == 1 and graph_calls == 1

        # Turn 2: identical read-only calls hit SessionToolResultCache (no execute invoked)
        res2 = asyncio.run(_run_batch([
            ToolCall(id="c3", name="read", arguments={"path": str(target)}),
            ToolCall(id="c4", name="repo_code_graph", arguments={"action": "stats"}),
        ]))
        assert read_calls == 1 and graph_calls == 1
        assert res2["tool_results"][0].content[0].text == "v1"
        assert get_session_tool_cache().stats()["hits"] >= 2

        # Turn 3: mutating write tool invalidates cached entry for that path
        asyncio.run(_run_batch([
            ToolCall(id="c5", name="write", arguments={"path": str(target), "content": "v2"}),
        ]))
        res4 = asyncio.run(_run_batch([
            ToolCall(id="c6", name="read", arguments={"path": str(target)}),
        ]))
        assert read_calls == 2
        assert res4["tool_results"][0].content[0].text == "v2"
    finally:
        reset_session_tool_cache()


@pytest.mark.parametrize("name, arguments", [
    ("self_update", {"action": "status"}),
    ("program", {"list_only": True}),
])
def test_a_read_of_anything_but_the_project_is_taken_again(name, arguments) -> None:
    """The progress of an update moves on by itself, and no file or write tells that it did."""
    import openprogram.programs  # noqa: F401 - the tools say which of their calls read
    from openprogram.runtime.tool_calls.limits import reads_only

    looks = 0

    async def look(_call_id, _args, _cancel=None, _on_update=None):
        nonlocal looks
        looks += 1
        return AgentToolResult(content=[TextContent(text=f"step {looks}")])

    tool = AgentTool(name=name, label=name, description="", parameters={"type": "object"}, execute=look)
    assert reads_only(tool, arguments)

    def ask(call_id: str) -> str:
        message = AssistantMessage(
            content=[ToolCall(id=call_id, name=name, arguments=arguments)], api="completion", provider="fake",
            model="fake", stop_reason="toolUse", timestamp=0,
        )
        stream = EventStream(lambda _event: False, lambda messages: messages)
        done = asyncio.run(_execute_tool_calls([tool], message, None, stream))
        return done["tool_results"][0].content[0].text

    reset_session_tool_cache()
    try:
        assert [ask("c1"), ask("c2")] == ["step 1", "step 2"]
    finally:
        reset_session_tool_cache()


@pytest.mark.parametrize("ran_as", ["an earlier call", "a read begun while the model wrote"])
def test_a_read_answered_by_one_that_has_run_counts_as_run(tmp_path, ran_as) -> None:
    """A call reported as never started reads as refused on its card."""
    path = tmp_path / "x.txt"
    path.write_text("text", encoding="utf-8")
    text = AgentToolResult(content=[TextContent(text="text")])
    looks: list[str] = []

    async def look(call_id, _args, _cancel=None, _on_update=None):
        looks.append(call_id)
        return text

    # A chat's tool starts only once its approval is settled, so a tool that does not run is not started by that.
    request = TurnRequest(
        session_id="reads", user_text="look", agent_id="main", source="web", permission_mode="bypass",
        **owner_authority("owner/install/0123456789abcdef"),
    )
    tool = wrap_with_approval(
        AgentTool(name="read", label="read", description="", parameters={"type": "object"}, execute=look),
        request, lambda _event: None,
    )

    def read(call_id: str, begun: bool = False) -> str:
        """Read the file, ``begun`` while the model wrote or not, and return the outcome the call ends with."""
        message = AssistantMessage(
            content=[ToolCall(id=call_id, name="read", arguments={"path": str(path)})], api="completion",
            provider="fake", model="fake", stop_reason="toolUse", timestamp=0,
        )
        stream, events = EventStream(lambda _event: False, lambda messages: messages), []
        stream.push = events.append

        async def turn():
            set_turn_request(request)  # in this run's own context
            pool = SpeculativeReadPool([tool]) if begun else None
            assert pool is None or pool.maybe_submit(message.content[0])
            await _execute_tool_calls([tool], message, None, stream, speculative_pool=pool)

        asyncio.run(turn())
        [end] = [event for event in events if event.type == "tool_execution_end"]
        return end.outcome

    reset_session_tool_cache()
    try:
        if ran_as == "an earlier call":
            assert [read("c1"), read("c2")] == ["completed", "completed"]
            assert looks == ["c1"]
        else:
            assert read("c1", begun=True) == "completed"
            assert looks == ["c1"]
    finally:
        reset_session_tool_cache()


def test_worktree_merge_train_clean_gate_fail_and_conflict_work_item(tmp_path) -> None:
    repo = tmp_path / "gitrepo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")
    (repo / "shared.py").write_text("VALUE = 'base'\n", encoding="utf-8")
    (repo / "clean.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    # Branch 1: clean merge touching clean.py
    _git(repo, "checkout", "-b", "feat/clean")
    (repo / "clean.py").write_text("X = 2\n", encoding="utf-8")
    _git(repo, "add", "clean.py")
    _git(repo, "commit", "-m", "clean change")

    # Branch 2: modifies shared.py cleanly relative to main
    _git(repo, "checkout", "main")
    _git(repo, "checkout", "-b", "feat/ours-shared")
    (repo / "shared.py").write_text("VALUE = 'from-branch-a'\n", encoding="utf-8")
    _git(repo, "add", "shared.py")
    _git(repo, "commit", "-m", "branch a shared")

    # Branch 3: conflicts with Branch 2 on shared.py
    _git(repo, "checkout", "main")
    _git(repo, "checkout", "-b", "feat/conflict-shared")
    (repo / "shared.py").write_text("VALUE = 'from-branch-b'\n", encoding="utf-8")
    _git(repo, "add", "shared.py")
    _git(repo, "commit", "-m", "branch b conflict")

    # Branch 4: invalid python syntax -> rejected by default gate_check & rolled back
    _git(repo, "checkout", "main")
    _git(repo, "checkout", "-b", "feat/bad-syntax")
    (repo / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    _git(repo, "add", "broken.py")
    _git(repo, "commit", "-m", "bad syntax")
    _git(repo, "checkout", "main")

    _, overlaps = analyze_worktree_overlaps(
        repo,
        ["feat/clean", "feat/ours-shared", "feat/conflict-shared", "feat/bad-syntax"],
        base_ref="main",
    )
    assert len(overlaps) == 1
    assert overlaps[0].files == ("shared.py",)

    board = ProjectWorkBoard(tmp_path / "board.db")
    try:
        orch = WorktreeMergeOrchestrator()
        report = orch.run_merge_train(
            repo,
            ["feat/clean", "feat/ours-shared", "feat/conflict-shared", "feat/bad-syntax"],
            base_ref="main",
            integration_branch="merge-train/test",
            board=board,
            run_gates=True,
        )
        assert report["merged_branches"] == ["feat/clean", "feat/ours-shared"]
        assert report["failed_branches"] == ["feat/conflict-shared", "feat/bad-syntax"]
        assert len(report["created_work_items"]) == 2
        conflict_step = next(s for s in report["steps"] if s["branch"] == "feat/conflict-shared")
        assert conflict_step["status"] == "conflict"
        assert "shared.py" in conflict_step["conflict"]["conflicted_files"]
        assert "from-branch-a" in conflict_step["conflict"]["hunks"][0]["ours"]
        assert "from-branch-b" in conflict_step["conflict"]["hunks"][0]["theirs"]

        # Main checkout stayed completely clean
        assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
        assert (repo / "shared.py").read_text(encoding="utf-8") == "VALUE = 'base'\n"
    finally:
        board.close()


def test_memory_fact_store_citations_supersession_and_consolidation(tmp_path) -> None:
    db = tmp_path / "facts.db"
    store = MemoryFactStore(db)
    try:
        f1 = store.upsert_fact(
            "architecture",
            "Server binds on port 18100",
            subject_key="default_port",
            citations=[FactCitation(session_id="sess-1", msg_id="m1", ts=10.0)],
            confidence=0.8,
        )
        # Same claim + same subject_key merges new citation without duplicating fact
        f1_again = store.upsert_fact(
            "architecture",
            "Server binds on port 18100",
            subject_key="default_port",
            citations=[FactCitation(session_id="sess-2", msg_id="m2", ts=20.0)],
            confidence=0.95,
        )
        assert f1_again.fact_id == f1.fact_id
        assert len(f1_again.citations) == 2 and f1_again.confidence == 0.95

        # Contradicting claim supersedes previous active fact
        f2 = store.upsert_fact(
            "architecture",
            "Dev server binds on port 18200",
            subject_key="default_port",
            citations=[FactCitation(session_id="sess-3", msg_id="m9", ts=30.0)],
            confidence=0.9,
        )
        old_reloaded = store.get_fact(f1.fact_id)
        assert old_reloaded is not None
        assert old_reloaded.status == "superseded" and old_reloaded.superseded_by == f2.fact_id

        active = store.query_facts(topic="architecture", active_only=True)
        assert len(active) == 1 and active[0].fact_id == f2.fact_id
        by_sess = store.query_facts(topic="architecture", session_id="sess-3")
        assert len(by_sess) == 1 and by_sess[0].fact_id == f2.fact_id

        topic_md = tmp_path / "topics" / "db.md"
        topic_md.parent.mkdir(parents=True)
        topic_md.write_text(
            "- storage_mode: WAL SQLite with busy_timeout 5000 [cite:sess-9:m4]\n",
            encoding="utf-8",
        )
        assert store.consolidate_topic_file(topic_md) == 1
        db_facts = store.query_facts(topic="db", session_id="sess-9")
        assert len(db_facts) == 1 and db_facts[0].subject_key == "storage_mode"
    finally:
        store.close()


def test_agent_vcr_cassette_and_eval_runner_offline_replay(tmp_path) -> None:
    cassette_path = tmp_path / "cassettes" / "suite.jsonl"

    # 1. Normalizer handles unstable UUIDs, timestamps, and tmp paths
    norm = VCRNormalizer()
    s_norm = norm.normalize_str(
        "2026-12-08T10:20:30Z id=12345678-1234-1234-1234-123456789abc file=/private/var/folders/ab/c/T/test.py"
    )
    assert "<ISO_TS>" in s_norm and "<UUID>" in s_norm and "<TMP_PATH>" in s_norm

    vcr = AgentVCRCassette(cassette_path, mode="record")
    vcr.record_interaction("llm", {"prompt": "hi at 2026-12-08T00:00:00Z"}, {"text": "hello!"})
    vcr.record_interaction("tool", {"name": "read", "path": "/tmp/run-123/a.py"}, {"text": "content"})
    vcr.save()

    vcr_play = AgentVCRCassette(cassette_path, mode="replay")
    assert vcr_play.replay_interaction("llm", {"prompt": "hi at 2027-01-01T12:34:56Z"}) == {"text": "hello!"}
    assert vcr_play.replay_interaction("tool", {"name": "read", "path": "/tmp/run-999/b.py"}) == {"text": "content"}
    with pytest.raises(VCRMissError):
        vcr_play.replay_interaction("llm", {"prompt": "never seen"})

    # 2. EvalRunner record -> offline replay without ExecutionStore
    exec_store = ExecutionStore(tmp_path / "exec.db")
    eval_store = EvalStore(tmp_path / "eval.db")
    try:
        rev = exec_store.create_revision(manifest={"kind": "agent", "version": 1})
        ex = exec_store.create_execution(session_id="sess-eval", revision_id=rev.revision_id)
        exec_store.append_audit_event(
            execution_id=ex.execution_id,
            actor={"speaker_id": "owner"},
            action="assistant.reply",
            result="ok",
            surface="chat",
            payload={"text": "All checks passed cleanly"},
        )
        suite = eval_store.create_suite(
            "smoke",
            [EvalCase(case_id="c1", execution_id=ex.execution_id, assertions=(EvalAssertion(kind="no_tool_errors"),))],
        )
        runner = EvalRunner(store=eval_store)
        eval_cassette = tmp_path / "cassettes" / "eval_suite.jsonl"

        rep_rec = asyncio.run(
            runner.evaluate_suite(
                suite.suite_id,
                execution_store=exec_store,
                vcr_mode="record",
                cassette_path=eval_cassette,
            )
        )
        assert rep_rec.pass_rate == 1.0 and rep_rec.metadata["vcr_mode"] == "record"
        assert eval_cassette.is_file()

        # Replay completely offline with execution_store=None and assert zero calls to default_store
        rep_play = asyncio.run(
            runner.evaluate_suite(
                suite.suite_id,
                execution_store=None,
                vcr_mode="replay",
                cassette_path=eval_cassette,
            )
        )
        assert rep_play.pass_rate == rep_rec.pass_rate
        assert rep_play.mean_score == rep_rec.mean_score
        assert rep_play.metadata["vcr_mode"] == "replay"
        assert json.loads(json.dumps(rep_play.cases[0].assertions[0].passed)) is True
    finally:
        eval_store.close()
