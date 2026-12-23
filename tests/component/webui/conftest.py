"""The tests of the server also hold its coroutines to the rule that none waits for a disk or a database."""
from __future__ import annotations

import pytest

from tests.support import loop_guard


@pytest.fixture(autouse=True)
def _no_new_wait_on_the_event_loop():
    with loop_guard.watching() as reached:
        yield
    new = loop_guard.new_in(reached, _BASELINE)
    if new:
        pytest.fail("on the event loop's thread, where every reply waits for it "
                    "(hand it to asyncio.to_thread):\n  " + "\n  ".join(new), pytrace=False)


_BASELINE = loop_guard.load_baseline()
