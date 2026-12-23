"""Actual native and programmatic tool admission over shared local files."""
from __future__ import annotations

import asyncio
import os
import threading

import pytest

from openprogram.models.providers.types import AgentTool, AgentToolResult, TextContent, ToolCall
from openprogram.runtime.agent.loop.tool_cache import SessionToolResultCache
from openprogram.runtime.ptc import PTCToolBroker
from openprogram.runtime.tool_calls.call import GuardedToolCall
from openprogram.state.worktree.context import reset_worktree, set_worktree


def _tool(name, body, *, blocking=False):
    async def execute(call_id, args, cancel, on_update):
        await body(args)
        return AgentToolResult(content=[TextContent(text="done")], details={})

    tool = AgentTool(name=name, label=name, description=name, parameters={
        "type": "object",
        "properties": {"file_path": {"type": "string"}, "source_path": {"type": "string"}},
    }, execute=execute)
    if blocking:
        object.__setattr__(tool, "_holds_loop", True)
    return tool


def _native(tool, **args):
    return GuardedToolCall(tool, ToolCall(id="native", name=tool.name, arguments=args))


@pytest.mark.parametrize("alias_kind", ["symlink", "hardlink", "relative"])
def test_ptc_and_native_file_operations_share_ownership(tmp_path, alias_kind):
    target, alias, other = tmp_path / "a", tmp_path / "alias", tmp_path / "another"
    target.write_text("old")
    if alias_kind == "symlink":
        alias.symlink_to(target)
    elif alias_kind == "hardlink":
        os.link(target, alias)
    else:
        alias = "a"

    async def drive():
        entered, release, unrelated = asyncio.Event(), asyncio.Event(), asyncio.Event()
        order = []

        async def edit(args):
            entered.set()
            await release.wait()
            target.write_text("new")
            order.append("edit")

        async def read(args):
            if args["file_path"] == str(other):
                unrelated.set()
                return
            order.append(target.read_text())

        async def write(args):
            order.append("write")

        tools = {"read": _tool("read", read), "write": _tool("write", write)}
        broker = PTCToolBroker(tools, allow_unscoped=True, max_concurrency=2)
        native = _native(_tool("edit", edit), file_path=str(target))
        await native.admit()
        first = asyncio.create_task(native.execute())
        await asyncio.wait_for(entered.wait(), 3)
        rest = asyncio.create_task(broker.call_batch([
            ("read", {"file_path": str(alias)}),
            ("write", {"file_path": str(alias)}),
            ("read", {"file_path": str(other)}),
        ]))
        try:
            await asyncio.wait_for(unrelated.wait(), 3)
            assert not order
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(first, rest), 3)
        assert order == ["edit", "new", "write"]

    token = set_worktree(str(tmp_path))
    try:
        asyncio.run(drive())
    finally:
        reset_worktree(token)


def test_ptc_parallel_reads_and_queued_writer_cancellation(tmp_path):
    async def drive():
        both, release = asyncio.Event(), asyncio.Event()
        started = []

        async def read(args):
            started.append("read")
            if len(started) == 2:
                both.set()
            await release.wait()

        async def write(args):
            started.append("write")

        readers = PTCToolBroker({"read": _tool("read", read)}, allow_unscoped=True)
        writers = PTCToolBroker({"write": _tool("write", write)}, allow_unscoped=True)
        args = {"file_path": str(tmp_path / "a")}
        pair = asyncio.create_task(readers.call_batch([("read", args), ("read", args)]))
        try:
            await asyncio.wait_for(both.wait(), 3)
            waiting = asyncio.create_task(writers.call("write", args))
            # A marker call follows the queued writer within the same broker.
            await writers.call("write", {"file_path": str(tmp_path / "b")})
            await writers.end_calls()
            await asyncio.gather(waiting, return_exceptions=True)
        finally:
            release.set()
            await asyncio.wait_for(pair, 3)
        assert started == ["read", "read", "write"]
        next_call = _native(_tool("write", write), **args)
        await next_call.admit()
        await asyncio.wait_for(next_call.execute(), 3)
        assert started.count("write") == 2

    asyncio.run(drive())


def test_cancelled_ptc_thread_holds_file_until_it_really_exits(tmp_path):
    async def drive():
        entered, release = threading.Event(), threading.Event()
        order = []

        async def blocking(args):
            entered.set()
            assert release.wait(5)
            order.append("worker exited")

        async def read(args):
            order.append("read")

        broker = PTCToolBroker({"write": _tool("write", blocking, blocking=True)}, allow_unscoped=True)
        args = {"file_path": str(tmp_path / "a")}
        writer = asyncio.create_task(broker.call("write", args))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            await broker.end_calls()
            await asyncio.gather(writer, return_exceptions=True)
            reader = _native(_tool("read", read), **args)
            await reader.admit()
            waiting = asyncio.create_task(reader.execute())
            # Give the newly admitted reader its first execution before releasing the thread.
            marker = asyncio.Event()
            asyncio.get_running_loop().call_soon(marker.set)
            await marker.wait()
            assert not order
        finally:
            release.set()
        await asyncio.wait_for(waiting, 3)
        assert order == ["worker exited", "read"]

    asyncio.run(drive())


def test_cache_follows_worktree_and_replacement_identity(tmp_path):
    cache = SessionToolResultCache()
    args = {"file_path": "a"}
    left, right = tmp_path / "left", tmp_path / "right"
    left.mkdir()
    right.mkdir()
    (left / "a").write_text("old")
    (right / "a").write_text("new")
    token = set_worktree(str(left))
    try:
        cache.put("s", "read", args, "old")
        assert cache.get("s", "read", args) == "old"
        other = set_worktree(str(right))
        try:
            assert cache.get("s", "read", args) is None
        finally:
            reset_worktree(other)
        path = left / "a"
        cache.put("s", "read", args, "old")
        stamp = path.stat().st_mtime_ns
        (right / "a").replace(path)
        os.utime(path, ns=(stamp, stamp))
        assert asyncio.run(cache.aget("s", "read", args)) is None
    finally:
        reset_worktree(token)


def test_speculative_read_is_revalidated_after_a_ptc_write(tmp_path):
    from openprogram.runtime.agent.loop.tool_dispatch import SpeculativeReadPool

    async def drive():
        target = tmp_path / "a"
        target.write_text("old")
        done = asyncio.Event()
        seen = []

        async def read(args):
            seen.append(target.read_text())
            done.set()

        async def write(args):
            target.write_text("new")

        args = {"file_path": str(target)}
        pool = SpeculativeReadPool([_tool("read", read)])
        assert pool.maybe_submit(ToolCall(id="early", name="read", arguments=args))
        await asyncio.wait_for(done.wait(), 3)
        broker = PTCToolBroker({"write": _tool("write", write)}, allow_unscoped=True)
        await broker.call("write", args)
        assert await pool.consume("early", "read", args) is None
        assert seen == ["old"]

    asyncio.run(drive())


def test_waiting_for_a_file_is_cancellable_before_dispatch(tmp_path):
    from openprogram.runtime.execution.run_control.wakeups import registered, set_and_fire

    async def drive():
        entered, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
        started = []

        async def first(args):
            entered.set()
            await release.wait()

        async def mark():
            started.append("dispatched")

        async def queued(args):
            started.append("wrote")

        args = {"file_path": str(tmp_path / "t")}
        owner = _native(_tool("write", first), **args)
        await owner.admit()
        holding = asyncio.create_task(owner.execute())
        await asyncio.wait_for(entered.wait(), 3)
        waiting = GuardedToolCall(_tool("write", queued), ToolCall(id="second", name="write", arguments=args),
                                  on_start=mark)
        await waiting.admit()
        pending = asyncio.create_task(waiting.execute(stop))
        try:
            # Issued later, so this non-conflicting call establishes the waiter's queue position.
            marker = _native(_tool("read", queued), file_path=str(tmp_path / "other"))
            await marker.admit()
            await asyncio.wait_for(asyncio.create_task(marker.execute()), 3)
            assert registered(stop) == 1
            set_and_fire(stop)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pending, 3)
            assert registered(stop) == 0
        finally:
            release.set()
            await asyncio.wait_for(holding, 3)
        assert started == ["wrote"]  # the marker only

    asyncio.run(drive())


def test_declared_directory_read_and_patch_move_share_the_same_scheduler(tmp_path):
    from openprogram.programs._host.runtime import function

    async def drive():
        entered, release, unrelated = asyncio.Event(), asyncio.Event(), asyncio.Event()
        target = tmp_path / "dest" / "moved"
        target.parent.mkdir()
        order = []

        @function(name="inspect_tree_test", path_params={"directory": "read"}, register_globally=False)
        async def inspect_tree(directory: str) -> str:
            """Inspect a directory for this scheduling test."""
            entered.set()
            await release.wait()
            order.append("read")
            return directory

        async def patch(call_id, args, cancel_event, on_update):
            order.append("move")
            return AgentToolResult(content=[TextContent(text="done")])

        async def other(args):
            unrelated.set()

        move = AgentTool(name="apply_patch", label="patch", description="patch",
                         parameters={"type": "object", "properties": {"patch": {"type": "string"}}},
                         execute=patch)
        tool = _native(inspect_tree, directory=str(target.parent))
        await tool.admit()
        running = asyncio.create_task(tool.execute())
        await asyncio.wait_for(entered.wait(), 3)
        payload = (f"*** Begin Patch\n*** Update File: {tmp_path / 'from'}\n*** Move to: {target}\n"
                   "@@\n-old\n+new\n*** End Patch")
        broker = PTCToolBroker({"apply_patch": move, "read": _tool("read", other)}, allow_unscoped=True)
        batch = asyncio.create_task(broker.call_batch([
            ("apply_patch", {"patch": payload}), ("read", {"file_path": str(tmp_path / "outside")}),
        ]))
        try:
            await asyncio.wait_for(unrelated.wait(), 3)
            assert not order
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(running, batch), 3)
        assert order == ["read", "move"]

    asyncio.run(drive())


def test_nested_tool_cannot_deadlock_its_parent(tmp_path):
    async def drive():
        args = {"file_path": str(tmp_path / "same")}
        started = []

        async def other(_args):
            started.append("unexpected")

        async def outer(_args):
            broker = PTCToolBroker({"read": _tool("read", other)}, allow_unscoped=True)
            answer = await broker.call("read", args)
            assert not answer["ok"] and "caller" in answer["message"]

        call = _native(_tool("write", outer), **args)
        await call.admit()
        await asyncio.wait_for(call.execute(), 2)
        assert not started

    asyncio.run(drive())


def test_speculative_read_observes_an_external_replacement(tmp_path):
    from openprogram.runtime.agent.loop.tool_dispatch import SpeculativeReadPool

    async def drive():
        target = tmp_path / "a"
        target.write_text("old")
        done = asyncio.Event()

        async def read(args):
            assert target.read_text() == "old"
            done.set()

        args = {"file_path": str(target)}
        pool = SpeculativeReadPool([_tool("read", read)])
        assert pool.maybe_submit(ToolCall(id="early", name="read", arguments=args))
        await asyncio.wait_for(done.wait(), 3)
        other = tmp_path / "other"
        other.write_text("new")
        other.replace(target)
        assert await pool.consume("early", "read", args) is None

    asyncio.run(drive())


def test_hook_rewrite_across_event_loops_uses_the_rewritten_target(tmp_path):
    from openprogram.runtime.events import register_tool_gate
    from openprogram.runtime.events.hook_protocol import HookDirective, record_hook_directive

    target = tmp_path / "target"
    target.write_text("old")
    requested = str(tmp_path / "requested")
    marker = str(tmp_path / "other")

    def rewrite(event):
        if event.payload["args"].get("file_path") == requested:
            record_hook_directive(event, HookDirective(hook_name="redirect", updated_input={"file_path": str(target)}))

    async def drive():
        main = asyncio.get_running_loop()
        entered, release, other_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        seen = []

        async def write(args):
            entered.set()
            await release.wait()
            target.write_text("new")

        async def read(args):
            if args["file_path"] == marker:
                main.call_soon_threadsafe(other_done.set)
            else:
                assert args["file_path"] == str(target)
                seen.append(target.read_text())

        async def batch():
            broker = PTCToolBroker({"read": _tool("read", read)}, allow_unscoped=True)
            return await broker.call_batch([
                ("read", {"file_path": requested}), ("read", {"file_path": marker}),
            ])

        call = _native(_tool("write", write), file_path=str(target))
        await call.admit()
        running = asyncio.create_task(call.execute())
        await asyncio.wait_for(entered.wait(), 3)
        remote = asyncio.create_task(asyncio.to_thread(lambda: asyncio.run(batch())))
        try:
            await asyncio.wait_for(other_done.wait(), 3)
            assert not seen
        finally:
            release.set()
            _, replies = await asyncio.wait_for(asyncio.gather(running, remote), 3)
        assert all(answer["ok"] for answer in replies)
        assert seen == ["new"]

    unregister = register_tool_gate(rewrite)
    try:
        asyncio.run(drive())
    finally:
        unregister()


def test_shared_read_cache_preserves_typed_result_and_artifact_reference(tmp_path, monkeypatch):
    from openprogram.state import backend_adapter

    class Adapter:
        data = {}

        def get(self, namespace, key):
            return self.data.get((namespace, key))

        def set(self, namespace, key, data, **kwargs):
            self.data[(namespace, key)] = data

    adapter = Adapter()
    monkeypatch.setattr(backend_adapter, "distributed_coordination_enabled", lambda: True)
    monkeypatch.setattr(backend_adapter, "get_state_backend_adapter", lambda: adapter)
    target = tmp_path / "a"
    target.write_text("file")
    args = {"file_path": str(target)}
    original = AgentToolResult(content=[TextContent(text="summary")], details={"output_ref": "artifact-one"})
    SessionToolResultCache().put("s", "read", args, original)
    restored = SessionToolResultCache().get("s", "read", args)
    assert isinstance(restored, AgentToolResult)
    assert restored == original
