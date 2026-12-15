"""A script stops its own Agent calls with ``cancel_scope``."""
from __future__ import annotations

import asyncio
import threading

import pytest

import openprogram
from openprogram import Agent, Cancelled, Runtime, cancel_scope, check_cancelled, run_scope


def test_check_cancelled_raises_only_once_the_bound_event_is_set():
    check_cancelled()
    stop = threading.Event()
    with cancel_scope(stop) as bound:
        assert bound is stop
        check_cancelled()
        stop.set()
        with pytest.raises(Cancelled):
            check_cancelled()
    check_cancelled()


def test_an_inner_binding_does_not_hide_the_callers_event():
    from openprogram.host.cancellation import _current_cancel

    outer, tool = threading.Event(), threading.Event()
    with cancel_scope(outer):
        token = _current_cancel.set(tool)
        try:
            outer.set()
            with pytest.raises(Cancelled):
                check_cancelled()
        finally:
            _current_cancel.reset(token)


def test_nested_scopes_cancel_when_any_event_is_set():
    first, second = threading.Event(), asyncio.Event()
    with cancel_scope(first), cancel_scope(second):
        check_cancelled()
        second.set()
        with pytest.raises(Cancelled):
            check_cancelled()


def test_an_agent_call_stops_before_its_next_model_request():
    stop = threading.Event()
    calls = []

    def call(content, model="test", response_format=None):
        calls.append(content)
        stop.set()
        return "first"

    class Writer(Agent):
        """Write."""

        def two_drafts(self) -> list[str]:
            return [self("one"), self("two")]

    with cancel_scope(stop), pytest.raises(Cancelled):
        Writer(runtime=Runtime(call=call, model="test"), tools=[]).two_drafts()
    assert len(calls) == 1


def test_cancel_scope_is_public():
    assert "cancel_scope" in openprogram.__all__
    assert openprogram.cancel_scope is cancel_scope


def test_run_scope_says_true_names_no_folder():
    with pytest.raises(TypeError, match="names no folder"):
        with run_scope(True):  # type: ignore[arg-type]
            pass
