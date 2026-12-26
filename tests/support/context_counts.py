"""Run the Worker's context subscriptions in a temporary server."""
from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager


@contextmanager
def follow_context():
    """Run the same branch and end-of-turn subscribers as the Worker."""
    from openprogram.interfaces.server.server_runtime import context_count

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    unsubscribe = context_count.follow(loop)
    try:
        yield
    finally:
        unsubscribe()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)
        loop.close()
