"""EventBus dispatch from a worker thread, and the limits of shell hooks."""
from __future__ import annotations

import asyncio
import threading


def test_event_bus_worker_thread_async_dispatch_and_hook_limits():
    from openprogram.runtime.events.bus import create_event_bus, make_event
    from openprogram.runtime.events.shell_hooks import clamp_hook_timeout, submit_hook_notify

    bus = create_event_bus()
    seen = []
    done = threading.Event()

    async def runner():
        loop = asyncio.get_running_loop()
        bus.bind_loop(loop)

        async def on_evt(ev):
            seen.append(ev.type)
            done.set()

        bus.subscribe(on_evt, types={"tool.after"})
        t = threading.Thread(target=lambda: bus.emit(make_event("tool.after", "tool", {})), daemon=True)
        t.start()
        t.join(timeout=2)
        await asyncio.wait_for(asyncio.to_thread(done.wait, 2.0), timeout=3.0)

    asyncio.run(runner())
    assert seen == ["tool.after"]

    assert clamp_hook_timeout(None, 30.0) == 30.0
    assert clamp_hook_timeout(-5, 30.0) == 30.0
    assert clamp_hook_timeout(9999, 30.0) == 300.0
    ran = threading.Event()
    assert submit_hook_notify(ran.set, "component-test") is True
    assert ran.wait(timeout=2.0)
