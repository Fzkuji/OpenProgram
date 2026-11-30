"""The approval round-trip: a tool that needs approval pauses the turn until
the client answers through the SDK."""
from __future__ import annotations

import asyncio

from openprogram.interfaces.sdk import ApprovalRequest, AsyncOpenProgram, OpenProgram, ToolResult
from tests.support.live_worker import Call, Say


def _deploy_script(worker) -> None:
    worker.model.reply(Say("Deploying."), Call("deploy", {"target": "prod"}))
    worker.model.reply(Say("Done."))


def test_an_approved_call_runs_and_the_turn_goes_on(worker):
    _deploy_script(worker)

    async def go():
        async with AsyncOpenProgram(url=worker.url, token=worker.token) as op:
            turn = await op.session().send("deploy it", permission_mode="ask")
            asked = []
            async for event in turn:
                if isinstance(event, ApprovalRequest):
                    asked.append(event)
                    await event.approve()
            return asked, await turn.result()

    asked, result = asyncio.run(go())
    assert len(asked) == 1
    assert asked[0].tool == "deploy" and "once" in asked[0].scopes
    assert worker.tools.ran == ["deploy"]
    assert result.status == "completed" and result.text.endswith("Done.")
    # The request before the pause counts too.
    assert (result.usage.requests, result.usage.input_tokens) == (2, 24)


def test_a_denied_call_does_not_run(worker):
    _deploy_script(worker)
    with OpenProgram(url=worker.url, token=worker.token) as op:
        turn = op.session().send("deploy it", permission_mode="ask")
        results = []
        for event in turn:
            if isinstance(event, ApprovalRequest):
                event.deny("not today")
            elif isinstance(event, ToolResult):
                results.append(event)
        result = turn.result()

    assert worker.tools.ran == []
    assert results and results[0].is_error
    assert result.status == "completed"


def test_run_asks_its_handler(worker):
    _deploy_script(worker)
    seen = []
    with OpenProgram(url=worker.url, token=worker.token) as op:
        result = op.session().run("deploy it", permission_mode="ask",
                                  on_approval=lambda request: seen.append(request.tool) or True)

    assert seen == ["deploy"]
    assert worker.tools.ran == ["deploy"]
    assert result.text.endswith("Done.")


def test_without_a_handler_the_call_is_refused_without_waiting(worker):
    _deploy_script(worker)
    with OpenProgram(url=worker.url, token=worker.token) as op:
        result = op.session().run("deploy it", permission_mode="ask")

    assert worker.tools.ran == []
    assert result.status == "completed"
