"""Unit tests for fast deciders."""
from __future__ import annotations

import asyncio
import json

from openprogram.programs.applications.live_control.decider import (
    Answer,
    GatewayDecider,
    LocalDecider,
    Question,
    is_for_me,
)


RATE = Question("rate", "score", "How far along is the task?")


def test_the_local_decider_takes_what_is_said_for_an_instruction():
    async def scenario():
        decider = LocalDecider()
        for_me = await decider.decide([is_for_me()], text="Open Safari")
        assert for_me[0].probability is not None and for_me[0].probability > 0.5

    asyncio.run(scenario())


def test_gateway_decider_delegates_to_decisions_serve():
    async def scenario():
        seen = {}

        async def fake_serve(body: bytes, *, harness: str):
            seen["harness"] = harness
            seen["body"] = json.loads(body.decode("utf-8"))
            return 200, json.dumps({"answers": [{"name": "rate", "type": "score", "score": 3}]}).encode("utf-8")

        decider = GatewayDecider("openai/gpt-6-luna", serve_fn=fake_serve)
        answers = await decider.decide([RATE], text="Proposed action: click 10 10")
        assert seen["harness"] == "live_control"
        assert seen["body"]["model"] == "openai/gpt-6-luna"
        assert answers[0].score == 3

    asyncio.run(scenario())


def test_gateway_decider_supports_images_and_a_text_only_one_gets_none():
    from openprogram.programs.applications.live_control.commands import Command
    from openprogram.programs.applications.live_control.frames import Frame

    assert GatewayDecider("google/gemini-decision-1").supports_images is True
    assert GatewayDecider("openai/gpt-6-luna").supports_images is True
    assert GatewayDecider("jev-latest").supports_images is False
    assert GatewayDecider("openrouter/~typesafe/jev-latest").supports_images is False
    assert GatewayDecider("bailian/decision-model-preview").supports_images is False
    assert GatewayDecider("ark/doubao-seed-2-1-lite-260915").supports_images is False
    assert GatewayDecider("ollama/qwen-decide").supports_images is False

    async def scenario():
        seen_parts: list[dict] = []

        async def fake_serve(body: bytes, *, harness: str):
            payload = json.loads(body.decode("utf-8"))
            seen_parts.extend(payload["input"][0]["content"])
            return 200, json.dumps({"answers": [{"name": "rate", "type": "score", "score": 1}]}).encode("utf-8")

        text_only = GatewayDecider("jev-latest", serve_fn=fake_serve)
        frame = Frame(jpeg=b"\xff\xd8\xff", width=100, height=100, ts=1.0, seq=1)
        answers = await text_only.decide([RATE], text="click 20 30", images=[frame])
        assert answers[0].score == 1
        assert not any(p.get("type") == "input_image" for p in seen_parts)

    asyncio.run(scenario())


def test_structured_decider_disables_reasoning(monkeypatch):
    from types import SimpleNamespace
    from openprogram.models.providers.catalog import models
    from openprogram.programs.applications.live_control.decider import StructuredDecider

    captured = {}

    async def fake_complete(_model, _ctx, options):
        captured["options"] = options
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text='{"answers":[{"name":"rate","score":4}]}')],
        )

    monkeypatch.setattr(models, "find_model_ref", lambda _ref: SimpleNamespace(input=["text"]))
    decider = StructuredDecider("example/fast", complete_fn=fake_complete, supports_images=False)
    answers = asyncio.run(decider.decide([RATE], text="check progress"))
    assert answers[0].score == 4
    assert captured["options"].reasoning == "off"
    assert captured["options"].max_tokens == 250
