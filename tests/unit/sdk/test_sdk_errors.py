"""One error base for the SDK, local and remote, and Pydantic models as response formats."""
from __future__ import annotations

import pytest
from pydantic import BaseModel, field_validator

import openprogram
from openprogram import Agent, Context, Runtime, agent
from openprogram.errors import (
    CommandArgumentError,
    ContextProviderError,
    DecisionError,
    ErrorReason,
    LLMError,
    OpenProgramError,
    StructuredOutputError,
    StructuredOutputValidationError,
    TurnFailed,
)


class Verdict(BaseModel):
    """The reviewer's verdict."""

    answer: str
    score: int


class SmallScore(BaseModel):
    score: int

    @field_validator("score")
    @classmethod
    def at_most_two(cls, value):
        if value > 2:
            raise ValueError("score must be at most 2")
        return value


def _runtime(reply='{"answer": "yes", "score": 2}'):
    received = []

    def call(content, model=None, response_format=None):
        received.append(response_format)
        return reply

    return Runtime(call=call), received


def test_a_pydantic_model_comes_back_as_an_instance():
    runtime, received = _runtime()
    verdict = agent("Judge it.", runtime=runtime, tools=[], response_format=Verdict)
    assert verdict == Verdict(answer="yes", score=2)
    # The Runtime's own call gets a schema, never the class.
    assert not isinstance(received[-1], type)

    role = Agent(runtime=runtime, tools=[], response_format=Verdict)
    assert role("Judge it.") == Verdict(answer="yes", score=2)


def test_llm_takes_a_pydantic_model():
    from openprogram.runtime.agent.invoke import llm
    from openprogram.runtime.agent.scopes.runtime import execution_scope

    runtime, _ = _runtime()
    with execution_scope(runtime=runtime):
        assert llm("Judge it.", response_format=Verdict) == Verdict(answer="yes", score=2)


def test_a_models_own_validator_refuses_with_a_validation_error():
    runtime, _ = _runtime('{"score": 3}')
    with pytest.raises(StructuredOutputValidationError) as caught:
        agent("Score it.", runtime=runtime, tools=[], response_format=SmallScore)
    assert caught.value.code == "validation_failed"
    assert caught.value.issues[0]["path"] == "/score"
    assert "at most 2" in caught.value.issues[0]["message"]


def test_a_model_and_its_schema_are_the_same_response_format_locally_and_remotely():
    from openprogram.interfaces.sdk.middleware import response_format_payload
    from openprogram.models.providers.structured_output import normalize_response_format

    output = normalize_response_format(Verdict)
    assert output.name == "Verdict"
    assert output.schema == Verdict.model_json_schema()
    payload, model = response_format_payload(Verdict)
    assert model is Verdict
    assert payload == {"type": "json_schema", "name": "Verdict", "schema": output.schema}
    assert response_format_payload({"type": "object"}) == ({"type": "object"}, None)


def test_the_sdk_errors_share_one_base_and_keep_their_builtin_bases():
    assert openprogram.OpenProgramError is OpenProgramError
    error = LLMError("rate limited", reason=ErrorReason.RATE_LIMIT, retryable=True)
    assert isinstance(error, OpenProgramError) and error.code == "rate_limit"
    assert issubclass(StructuredOutputError, ValueError)
    assert issubclass(DecisionError, ValueError)
    assert issubclass(CommandArgumentError, TypeError)
    remote = TurnFailed("the turn failed", code="model_error")
    assert isinstance(remote, OpenProgramError) and remote.code == "model_error"
    assert OpenProgramError("plain").code is None


def test_a_failing_context_provider_names_itself():
    def broken(context):
        raise KeyError("notes")

    context = Context(providers={"notes": broken})
    with pytest.raises(ContextProviderError) as caught:
        context["notes"]
    assert isinstance(caught.value, RuntimeError)
    assert caught.value.name == "notes" and caught.value.retryable is False
    assert "Context provider 'notes' failed" in str(caught.value)

