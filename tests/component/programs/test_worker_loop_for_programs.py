"""Programs schedule on the Worker's loop the server names without loading them."""
from __future__ import annotations

import asyncio
import threading

from openprogram.host._platform import asyncio as host_asyncio
from openprogram.programs._host import context


def test_programs_schedule_on_the_loop_the_server_named(monkeypatch):
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()
    ran = threading.Event()

    async def work():
        ran.set()

    try:
        monkeypatch.setattr(context, "_host_loop", None)
        monkeypatch.setattr(host_asyncio, "_worker_loop", None)
        assert context._schedule(work) is False
        host_asyncio.set_worker_loop(loop)
        assert context._schedule(work) is True
        assert ran.wait(5)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        runner.join(5)
        loop.close()
