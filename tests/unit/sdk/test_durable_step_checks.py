"""step, workflow and parallel check what a durable run records the same way in and out of one."""
from __future__ import annotations

from hashlib import sha256
import select
import unicodedata

import pytest

import openprogram
from openprogram import parallel, step, workflow
from openprogram.errors import OpenProgramError, StepError
from openprogram.runtime.agent import core  # noqa: F401  (registers the Agent base)
from openprogram.runtime.agent.durable_steps import (
    FunctionSuspended,
    invoke,
    subprocess_function_execution,
)
from openprogram.runtime.execution.function_log import function_log_at


# Durable functions are retained as source, so they live at module level.

def pair(x):
    return (x, x + 1)


def double(x):
    return x * 2


def returns_pair(x):
    return step("pair", pair, x)


def doubles(x):
    return step("double", double, x)


def doubles_a_set(x):
    return step("double", double, {x})


def digest(text):
    """Uses extension modules: Windows keeps them in a folder beside the library."""
    select.select([], [], [], 0) if text is None else None
    return sha256(unicodedata.normalize("NFC", text).encode()).hexdigest()


def digests(text):
    return step("digest", digest, text)


def _ask(x):
    return _ask.call(x)  # set by the test: a retained function holds no live object


def asks(x):
    return step("ask", _ask, x)


def _durable(tmp_path, fn, *args, key="call"):
    """Run ``fn`` as a durable function on a function log in ``tmp_path``."""
    with subprocess_function_execution(tmp_path / "function.log", execution_id="run",
                                       attempt_id="attempt", generation=0, call_key=key,
                                       policy="use_latest"):
        return invoke(fn, fn.__name__, args, {})


def test_a_step_may_use_what_the_standard_library_has_as_extension_modules(tmp_path):
    result = _durable(tmp_path, digests, "e\u0301")
    assert result == sha256("\u00e9".encode()).hexdigest()
    # The run retains them: a resumed one finds the same modules again.
    with subprocess_function_execution(tmp_path / "function.log", execution_id="run", attempt_id="next",
                                       generation=1, call_key="call", policy="keep_original"):
        assert invoke(digests, "digests", ("e\u0301",), {}) == result


def test_outside_a_run_a_result_that_is_not_json_is_a_step_error():
    with pytest.raises(StepError, match=r"Step 'pair': its result is a tuple"):
        step("pair", pair, 1)
    with pytest.raises(StepError, match=r"its result\[1\] is a set"):
        step("mixed", lambda: [1, {2}])
    with pytest.raises(StepError, match="'nan'|nan"):
        step("nan", lambda: float("nan"))
    assert step("double", double, 2) == 4


def test_the_name_and_inputs_are_checked_before_the_step_runs():
    ran = []

    def record(value):
        ran.append(value)
        return value

    for name in ("", None, 3):
        with pytest.raises(StepError, match="nonempty string name"):
            step(name, record, 1)
    with pytest.raises(StepError, match="inputs are not JSON"):
        step("record", record, {1, 2})
    with pytest.raises(StepError, match="not callable"):
        step("record", "record")
    assert ran == []
    assert isinstance(StepError("x"), OpenProgramError) and isinstance(StepError("x"), TypeError)


def test_in_a_durable_run_the_same_checks_hold(tmp_path):
    assert _durable(tmp_path, doubles, 2, key="good") == 4
    assert _durable(tmp_path, doubles, 2, key="good") == 4  # replayed

    # Inputs: refused before the step starts, as a normal exception.
    with pytest.raises(StepError, match="inputs are not JSON"):
        _durable(tmp_path, doubles_a_set, 2, key="inputs")
    with pytest.raises(StepError, match="Function 'doubles': its inputs are not JSON"):
        _durable(tmp_path, doubles, {2}, key="function-inputs")

    # A result: the step has run, so the run suspends with its outcome open.
    with pytest.raises(FunctionSuspended, match=r"Step 'pair': its result is a tuple.*reconciling"):
        _durable(tmp_path, returns_pair, 2, key="result")
    log = function_log_at(tmp_path / "function.log")
    assert [(item.identity["step"], item.status) for item in log.unresolved()] == [("pair", "dispatched")]


def test_workflow_and_parallel_are_exported_and_checked_outside_a_run():
    assert openprogram.workflow is workflow and openprogram.parallel is parallel
    assert workflow("twice", double, 3) == 6
    with pytest.raises(StepError, match="Workflow 'pairs': its result is a tuple"):
        workflow("pairs", pair, 1)
    with pytest.raises(StepError, match="nonempty string name"):
        workflow("", double, 1)

    assert parallel({"a": (double, (1,), {}), "b": (double, [2], {})}) == {"a": 2, "b": 4}
    with pytest.raises(StepError, match=r"must be \(fn, args, kwargs\)"):
        parallel({"a": (double, 1)})
    with pytest.raises(StepError, match="takes a dict"):
        parallel([("a", (double, (1,), {}))])

    ran = []

    def record(value):
        ran.append(value)
        return value

    # One branch's bad inputs stop the call before any branch runs.
    with pytest.raises(StepError, match="Parallel branch 'b': its inputs are not JSON"):
        parallel({"a": (record, (1,), {}), "b": (record, ({2},), {})})
    assert ran == []


def test_a_cancel_that_a_step_finds_ends_the_agent_call_around_it(tmp_path, monkeypatch):
    """The run was cancelled, so the tool that ran the step has not just failed."""
    from openprogram import Agent, Cancelled, Runtime
    from openprogram.models.providers.types import AssistantMessage, EventDone, EventStart, Model, TextContent, ToolCall

    requests = []

    async def stream(model, context, options=None):
        requests.append(len(context.messages))
        first = len(requests) == 1
        reply = AssistantMessage(
            content=[ToolCall(id="1", name="work", arguments={})] if first else [TextContent(text="an answer")],
            api="completion", provider="callable", model="fake",
            stop_reason="toolUse" if first else "stop", timestamp=0,
        )
        yield EventStart(partial=reply)
        yield EventDone(reason=reply.stop_reason, message=reply)

    def work() -> str:
        """Work."""
        function_log_at(tmp_path / "function.log").request("cancel", 0)
        return str(step("double", double, 2))

    def call(x):
        runtime = Runtime(model="default", max_retries=1)
        runtime.api_model = Model(id="fake", name="fake", api="completion", provider="callable", base_url="")
        return Agent(tools=[work], runtime=runtime)(x, stream_fn=stream)

    monkeypatch.setattr(_ask, "call", call, raising=False)
    with pytest.raises(Cancelled):
        _durable(tmp_path, asks, "go")
    assert len(requests) == 1
