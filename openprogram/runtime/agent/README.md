# Agent execution

`Agent` configures model calls and automatically records ordinary subclass methods. `Context` controls named content, dynamic providers, session references, and DAG history selection.

```python
from openprogram import Agent, Context

class Researcher(Agent):
    def analyze(self, task):
        return self(task)

researcher = Researcher(context=Context({"topic": "agent memory"}))
researcher.analyze("Compare the methods.")
```

`llm` makes one model request. `agent` runs a tool loop. `decision.make` selects a callable or value. `Runtime` handles providers, tool authorization, request budgets, usage, and model records.

Execution uses the existing Session DAG. Explicit resumable Agent methods use `durable_steps.step`, `workflow`, and `parallel` with JSON state. Configure them through `method_options`; application methods require no decorator.

`core.py` defines `Agent` configuration. `methods.py` implements method options and tool registration. `scopes/` groups execution scope and state (`call.py`, `state.py`, `runtime.py`, `agent.py`, `site.py`). `tool_execution.py` is the tool protocol the loop runs and every tool wrapper shares: `ToolReturn`, a result's normalisation, cap and saved whole text, the timeout and the result cache. `questions.py` keeps open questions and the frontend's `ask_user` handler. `invoke.py` holds `llm()`, `agent()`, and `agent_async()`; `loop/` is the tool loop it runs (`runner.py`, `streaming.py`, `LoopDriver` in `driver.py`, `AgentSession` in `session.py`, tool and event types, retry, and `hooks.py`, the loop moments a Program joins: the tool guides and the task tools' `task_progress`). `provider_runtimes/` holds the Runtime subclasses of the subscription providers (Codex, Gemini CLI) and the `PROVIDER_RUNTIMES` table `create_runtime` (`runtime/factory.py`) reads. `runtime/` holds `Runtime` (`core.py`), `provider_search.py`, `stream_forwarding.py`, and `callable_model.py`, which turns a user `call=fn` into the stream the loop consumes.

`turns/request.py` holds `TurnRequest`, the request a persistent turn runs under, and the request in force for the current context (`get_turn_request`, `inner_turn_request`), paired with `turns/api.py`. `engine_link.py` is the port to the engine above the core: the conversation engine registers itself there when `openprogram.runtime.conversation` is imported, and the core reaches persistent turns (`Agent.run_turn`, `resume_turn`) and their Agent profiles and tools, worker shutdown, background job activity, the pre-approved wait binding and the checkpointed runtime contract only through it. The bound session and execution, nested-call admission and terminal marking come from `openprogram.runtime.execution.run_control`; approval gating and the pre-approved wait id from `openprogram.runtime.permissions`. This package imports no feature package (`conversation`, `jobs`, `agent_registry`, `scheduler`, `proactive`, `commands`). With no engine registered the worker is not stopping, no background job runs, and `Agent.run_turn` raises `engine_link.EngineUnavailable`.
