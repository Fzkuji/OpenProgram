"""Stop, resubmit and queue in the built Web client, against the real handlers."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time

import pytest

from openprogram.interfaces.server.handshake import server_identity
from openprogram.interfaces.server.websocket_actions import runtime
from openprogram.interfaces.server.websocket_actions.branch import handle_list_branches
from openprogram.interfaces.server.websocket_actions.chat import handle_chat, waiting
from openprogram.interfaces.server.websocket_actions.session.run_state import handle_get_run_state
from openprogram.runtime.execution.model import ExecutionStatus
from scripts.testing.perf.replay import ORIGIN, Backend
from scripts.testing.perf.world import SCALES, World
from tests.component.providers.scripted_provider import ScriptedText, ScriptedToolCall
from tests.support.transcript import live_server
from tests.support.transcript.old_shapes import Rows

ROOT = Path(__file__).resolve().parents[4]
pytestmark = pytest.mark.browser


class _Conversation(Backend):
    """Route the selected conversation to the real handlers, without a server port."""

    def __init__(self, world, chat):
        super().__init__(ROOT / "apps/web/out", world)
        self.ws = {**self.ws, "connect": [
            *(frame for frame in self.ws["connect"] if frame["type"] != "worker_capabilities"),
            {"type": "worker_capabilities", "server": server_identity()},
        ]}
        self.chat = chat
        self.cursor = 0
        self.messages = []
        self.cancels = []
        self.acks = []
        self.hold = False

    def reply(self, message):
        chat = self.chat
        action = message.get("action")
        if action == "execution.cancel":
            self.cancels.append(message)
            self.hold = True
            handler = runtime.ACTIONS[action]
        elif message.get("session_id") != chat.session_id:
            return super().reply(message)
        elif action == "load_session":
            frames = chat._in_helper_thread(lambda: chat.read(request_id=message["request_id"]))
            chat._reply_delivered()
            return frames
        elif action == "chat":
            self.messages.append(message)
            handler = handle_chat
        elif action == "waiting_message":
            handler = waiting.handle_waiting_message
        elif action == "get_run_state":
            handler = handle_get_run_state
        elif action == "list_branches":
            handler = handle_list_branches
        else:
            return super().reply(message)
        chat._in_helper_thread(lambda: asyncio.run(handler(chat.socket, message)))
        return []

    def flush(self):
        if self.hold:
            return
        with self.chat._lock:
            batch = self.chat.timeline[self.cursor:]
            self.cursor += len(batch)
        frames = [item["frame"] for item in batch]
        self.acks.extend(f["data"] for f in frames if f["type"] == "chat_ack")
        self.push(frames)

    def until(self, page, condition, label):
        end = time.monotonic() + 15
        while time.monotonic() < end:
            self.flush()
            if not self.hold:
                # What the notice loop of a Worker does.
                self.chat._in_helper_thread(waiting.sweep)
            if condition():
                return
            page.wait_for_timeout(25)
        pytest.fail(f"Did not observe {label}. Received {len(self.acks)} chat acknowledgements")


@pytest.fixture
def opened(tmp_path, monkeypatch):
    """The conversation with a turn ``lookup`` holds, and a browser context that shows it."""
    from playwright.sync_api import sync_playwright

    world = World(SCALES["N"])
    monkeypatch.setattr(live_server, "SESSION_ID", world.long_session)
    with live_server.live_chat(tmp_path) as chat, sync_playwright() as playwright:
        rows = Rows(chat, session_id=chat.session_id)
        rows.turn("seed")
        rows.finish()
        chat.wait_published()
        chat.tools.held.add("lookup")
        client = _Conversation(world, chat)
        assert (client.out / "chat.html").is_file(), "build the Web package before running e2e tests"
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context(locale="en-US", service_workers="block")
            client.install(context)
            tabs = json.dumps(json.dumps(world.center_tabs()))
            context.add_init_script(f"localStorage.setItem('centerTabs', {tabs})")
            errors = []

            def show():
                page = context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(ORIGIN + "/chat", wait_until="domcontentloaded")
                area = page.locator("#chatArea")
                client.until(page, lambda: area.get_by_text("seed prompt", exact=True).is_visible(), "open conversation")
                return page

            yield chat, client, show
            assert not errors
        finally:
            browser.close()


def test_stop_tool_then_send_before_the_worker_completion_arrives(opened):
    chat, client, show = opened
    chat.model.add(ScriptedText("First reply"), ScriptedToolCall("lookup", {}, "call-1"))
    chat.model.add(ScriptedText("Second reply"))
    page = show()
    area = page.locator("#chatArea")
    composer = page.locator(".cm-content[id^=composer-chat-input]:visible")
    stop = page.get_by_role("button", name="Cancel execution", exact=True)
    composer.fill("Start lookup")
    composer.press("Enter")
    client.until(page, lambda: chat.tools.started["lookup"].is_set() and stop.is_visible(), "held tool")
    stop.click()
    client.until(page, lambda: len(client.cancels) == 1, "Stop sent")
    composer.fill("Next message")
    composer.press("Enter")
    queue = page.locator("[data-queued-messages]")
    client.until(page, lambda: queue.is_visible() and "Next message" in queue.inner_text(), "queued draft")
    assert not composer.inner_text().strip()
    # It is at the Worker already, which starts it when the turn has ended.
    client.until(page, lambda: len(client.messages) == 2, "next message sent")
    assert client.messages[1]["wait"] is True

    # The server is allowed to finish before the browser learns that it
    # stopped. Release the actual receipts, without editing client state.
    client.hold = False
    client.until(page, lambda: area.get_by_text("Second reply", exact=True).is_visible(), "second reply")
    client.until(page, lambda: len(client.acks) == 2 and not stop.count(), "idle composer")
    assert [m["text"] for m in client.messages] == ["Start lookup", "Next message"]
    assert [m["client_request_id"] for m in client.messages] == [a["client_request_id"] for a in client.acks]
    assert client.cancels[0]["execution_id"] == client.acks[0]["execution_id"]
    assert chat.model.calls == 2
    assert area.get_by_text("Next message", exact=True).count() == 1
    assert not queue.count()
    runs = [chat.store.get_execution(ack["execution_id"]) for ack in client.acks]
    assert [run.status for run in runs] == [ExecutionStatus.CANCELLED, ExecutionStatus.COMPLETED]
    branch = client.acks[0]["admitted_branch_id"]
    assert branch and client.acks[1]["admitted_branch_id"] == branch
    assert [m["expected_branch_id"] for m in client.messages] == [branch, branch]

    # A fresh read of the stored transcript must agree with the live view.
    page.reload(wait_until="domcontentloaded")
    client.until(page, lambda: area.get_by_text("Second reply", exact=True).is_visible(), "reloaded reply")
    assert area.get_by_text("Next message", exact=True).count() == 1
    assert len(client.messages) == chat.model.calls == 2
    assert not queue.count()


def test_messages_queued_during_a_run_are_the_same_on_two_pages(opened):
    chat, client, show = opened
    chat.model.add(ScriptedText("First reply"), ScriptedToolCall("lookup", {}, "call-1"))
    chat.model.add(ScriptedText("Turn over"))
    chat.model.add(ScriptedText("Second reply"))
    page = show()
    area, card = page.locator("#chatArea"), page.locator("[data-queued-messages]")
    composer = page.locator(".cm-content[id^=composer-chat-input]:visible")
    composer.fill("Start lookup")
    composer.press("Enter")
    client.until(page, lambda: chat.tools.started["lookup"].is_set(), "held tool")
    for count, text in enumerate(("Keep this", "Drop this"), 1):
        composer.fill(text)
        composer.press("ControlOrMeta+Enter")
        client.until(page, lambda count=count: card.locator("[data-queued-message]").count() == count
                     and "Sending" not in card.inner_text(), text)
    assert card.inner_text().count("Next turn") == 2

    other = show()
    there = other.locator("[data-queued-messages]")
    rows = there.locator("[data-queued-message]")
    client.until(other, lambda: rows.count() == 2, "the queue on the second page")
    dropped = rows.filter(has_text="Drop this")
    dropped.hover()
    dropped.get_by_role("button", name="Remove from queue").click()
    client.until(page, lambda: card.locator("[data-queued-message]").count() == 1, "removed on the first page")
    rows.hover()
    rows.get_by_role("button", name="Edit queued message").click()
    editor = there.locator("textarea")
    client.until(other, editor.is_visible, "editor")
    client.until(page, lambda: "Being edited" in card.inner_text(), "the edit on the first page")
    editor.fill("Edited elsewhere")
    there.get_by_role("button", name="Save").click()
    client.until(page, lambda: "Edited elsewhere" in card.inner_text(), "the new text on the first page")
    other.close()

    chat.release_tool("lookup")
    client.until(page, lambda: area.get_by_text("Second reply", exact=True).is_visible(), "second reply")
    client.until(page, lambda: not card.count(), "empty queue")
    assert area.get_by_text("Edited elsewhere", exact=True).count() == 1
    assert chat.model.calls == 3
