"""Background warm-up waits for the first page, or for a fixed delay."""
from __future__ import annotations

import time

from openprogram.interfaces.server.server_runtime import first_page


def test_an_unopened_worker_stops_waiting_at_the_timeout():
    first_page.reset()
    began = time.monotonic()
    assert first_page.wait(timeout=0.05, settle=5.0) is False
    assert time.monotonic() - began < 1.0


def test_a_served_page_ends_the_wait_after_the_settle():
    first_page.reset()
    first_page.mark()
    try:
        assert first_page.served()
        assert first_page.wait(timeout=5.0, settle=0.0) is True
    finally:
        first_page.reset()


def test_the_first_screen_actions_are_the_list_and_a_conversation():
    assert first_page.ACTIONS == {"list_sessions", "load_session"}
