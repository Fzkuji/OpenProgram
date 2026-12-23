"""Where the Agent and Context core ends, and what it goes through to get out.

The call core (``openprogram.runtime.agent``) and the context package are the
part of OpenProgram that a script embeds and that every surface runs. What they
need from the rest of the application they ask for through a named interface, so
the code behind it can change without them.

``docs/reference/design/runtime/core-boundary.html`` describes the interfaces;
these tests keep the code on them.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RUNTIME = ROOT / "openprogram" / "runtime"


def _modules(*folders: str):
    for folder in folders:
        for path in sorted((RUNTIME / folder).rglob("*.py")):
            yield path.relative_to(ROOT).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def test_the_core_reads_a_session_through_its_node_store():
    """``SessionStore._open`` hands out the log and the index behind a session.

    ``NodeStore`` answers what the core asks of them: the head, whether a node
    exists, a child session.
    """
    reaches = [
        f"{path}:{node.lineno}"
        for path, tree in _modules("agent", "context")
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "_open"
    ]
    assert reaches == []


def test_only_the_store_writes_a_whole_node():
    """A node written whole, from a copy read earlier, drops what another writer put on it since.

    ``SessionStore.merge_node`` and ``merge_node_metadata`` change a node as it
    is, inside the conversation's write lock.
    """
    package = ROOT / "openprogram"
    whole_node_writes = ("write_history", "append_records")
    writes = []
    for path in sorted(package.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if path.is_relative_to(package / "state" / "store") or not any(name in source for name in whole_node_writes):
            continue
        writes += [
            f"{path.relative_to(ROOT).as_posix()}:{node.lineno}"
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Attribute) and node.attr in whole_node_writes
        ]
    assert writes == []


def test_what_a_call_can_see_is_read_from_the_record_alone():
    """``render_context`` knows the node schema and the summary rule, and nothing else.

    No engine, setting or session service takes part in which nodes a call
    reads, so two engines over one session start from the same nodes.
    """
    reading = ROOT / "openprogram" / "state" / "store" / "session" / "reading"
    imported = {
        node.module
        for name in ("visibility.py", "summaries.py")
        for node in ast.walk(ast.parse((reading / name).read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("openprogram")
    }
    assert imported == {
        "openprogram.state.store.session.nodes",
        "openprogram.state.store.session.reading.summaries",
    }


#: What makes tool calls: the Agent's loop, and the code ``ptc_execute`` runs.
CALLERS = ("agent/loop", "ptc")


def test_a_caller_runs_no_tool_itself():
    """A caller decides which calls run and when. What a call has to pass belongs to the host.

    The only thing it may execute is the call the host wrapped
    (``tool_calls.call.GuardedToolCall``, which it names ``call``), so a
    rewritten loop cannot leave a hook, a limit or a check out.
    """
    not_a_tool = {"get_warm_ptc_pool()"}  # the interpreters code runs in
    runs = [
        f"{path}:{node.lineno} {ast.unparse(node)}"
        for path, tree in _modules(*CALLERS)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "execute"
        and ast.unparse(node.value) not in {"call", *not_a_tool}
    ]
    assert runs == []


def test_a_caller_does_not_take_over_a_check():
    """Hooks are asked, limits held and results screened in ``runtime.tool_calls`` alone."""
    owned = {
        "decide_tool_gate", "decide_tool_gate_async", "decide_tool_gate_detail_async",
        "get_hook_directives", "merge_hook_directives",
        "inspect_tool_output", "record_taint", "check_active_skill_tool_allowed",
    }
    taken = [
        f"{path}:{node.lineno} {alias.name}"
        for path, tree in _modules(*CALLERS)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in owned
    ]
    assert taken == []
