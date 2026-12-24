"""A conversation with an open question reads "needs input" in the list, and every client hears of it."""
from __future__ import annotations

import time

import pytest

import openprogram.runtime.execution as execution_module
from openprogram.host._platform import changes
from openprogram.interfaces.server.server_runtime import waiting
from openprogram.interfaces.server.websocket_actions.session import listing
from openprogram.runtime.execution import waits
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.state.store.session.session_store.index import ROWS_TOPIC


@pytest.fixture
def ask(monkeypatch, tmp_path):
    """Opens a question in conversation ``s1``; the told conversations are in ``ask.told``."""
    store = ExecutionStore(tmp_path / "waiting.db")
    revision = store.create_revision(manifest={"entrypoint": "chat"})
    execution = store.create_execution(
        execution_id="exec_waiting", run_id="run_waiting", session_id="s1",
        revision_id=revision.revision_id, capabilities=CapabilitySet(pause=True),
    )
    attempts = AttemptStore(store)
    leased, reserved = attempts.lease(
        execution.execution_id, expected_version=execution.status_version, owner_id="chat",
    )
    attempt, _ = attempts.activate(
        leased.attempt_id, generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    monkeypatch.setattr(execution_module, "default_store", lambda: store)
    monkeypatch.setattr(waiting, "_waiting", None)
    told: list[set[str]] = []
    stop = changes.subscribe(ROWS_TOPIC, lambda ids: told.append(set(ids)))

    def open_question(wait_id: str, *, expires_in: float = 60, **request):
        waits.DurableWaitStore(store).open_wait(
            wait_id=wait_id, execution_id=execution.execution_id,
            attempt_id=attempt.attempt_id, generation=attempt.generation, kind="ask",
            request={"prompt": "?", "options": [], "multi": False, "allow_custom": True,
                     "detail": "", "schema": {}, "questions": [], **request},
            policy_snapshot={"version": 1}, expires_at=time.time() + expires_in,
        )
        waits._notify_wait_change("opened", wait_id, execution.execution_id)

    def end() -> None:
        waits.DurableWaitStore(store).cancel_execution(execution.execution_id)
        waits._notify_wait_change("cancelled", "", execution.execution_id)

    open_question.told, open_question.end = told, end
    yield open_question
    stop()
    waits.unregister_wait_change_listener(waiting._wait_changed)


def test_a_question_marks_its_conversation_until_it_ends(ask):
    assert waiting.waiting_session_ids() == frozenset()
    ask("q1")
    assert waiting.waiting_session_ids() == {"s1"}
    assert {"s1"} in ask.told
    ask.end()
    assert waiting.waiting_session_ids() == frozenset()
    assert ask.told == [{"s1"}, {"s1"}]


def test_a_second_question_tells_nobody_again(ask):
    waiting.waiting_session_ids()
    ask("q1")
    ask("q2")
    assert ask.told == [{"s1"}]


def test_a_question_open_at_start_is_found(ask):
    ask("q1")
    assert waiting.waiting_session_ids() == {"s1"}


def test_a_helper_asks_in_the_conversation_that_called_it(ask):
    ask("q1", asked_in_session="caller")
    assert waiting.waiting_session_ids() == {"caller"}


def test_the_list_row_says_needs_input(ask):
    row = {"id": "s1", "title": "Trip", "created_at": 1, "updated_at": 2, "status": "running"}

    def status() -> str:
        return listing._format_session_row(dict(row), lambda _id: "", lambda *_a, **_k: None)["status"]

    ask("q1")
    assert status() == "needs_input"
    ask.end()
    assert status() == "running"
