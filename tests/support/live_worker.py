"""A real Worker on a loopback port, with only the model scripted.

The Worker is the production FastAPI application (``create_app``) behind its
owner authentication, served by Uvicorn on an ephemeral port in this
process, with its state in the test's own directory. Its WebSocket, its
routes, the chat action, the run slot, the canonical execution, the agent
loop, the approval waits and the session store are the production ones; the
model is a scripted provider and the tools are the test's own.

A client reaches it as it reaches the user's Worker: the owner token and the
access snapshot are in ``<state>/web/``, so ``resolve_backend_endpoint``
finds and challenge-verifies it.
"""
from __future__ import annotations

import asyncio
import hashlib
import socket
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

import pytest

_API = "live-worker-api"
_PROVIDER = "live-worker"
_MODEL = "scripted-model"
_WAIT_SECONDS = 30.0


@dataclass(frozen=True)
class Say:
    """A text block of a scripted reply."""

    text: str


@dataclass(frozen=True)
class Call:
    """A tool call of a scripted reply."""

    name: str
    arguments: dict = field(default_factory=dict)
    id: str = "call_1"


@dataclass(frozen=True)
class Hold:
    """The model call waits here until :meth:`ScriptedModel.release` (or a stop)."""


class ScriptedModel:
    """One scripted reply per model call, each with token usage."""

    requires_credentials = False

    def __init__(self) -> None:
        self.replies: list[tuple] = []
        self.calls = 0
        self.held = threading.Event()
        self._release = threading.Event()

    def reply(self, *steps: Any) -> None:
        self.replies.append(steps)

    def release(self) -> None:
        self._release.set()

    def stream(self, model, context, options=None):
        return self.stream_simple(model, context, options)

    async def stream_simple(self, model, context, options=None):
        import json

        from openprogram.models.providers.types import (
            AssistantMessage,
            EventDone,
            EventStart,
            EventTextDelta,
            EventTextEnd,
            EventTextStart,
            EventToolCallDelta,
            EventToolCallEnd,
            EventToolCallStart,
            TextContent,
            ToolCall,
            Usage,
        )

        index = self.calls
        self.calls += 1
        if index >= len(self.replies):
            raise AssertionError(f"unexpected model call {index}")
        steps = self.replies[index]
        content: list = []
        usage = Usage(input=12, output=5, total_tokens=17)

        def message(stop_reason: str = "stop") -> AssistantMessage:
            return AssistantMessage(content=list(content), api=model.api, provider=model.provider,
                                    model=model.id, stop_reason=stop_reason, usage=usage, timestamp=0)

        yield EventStart(partial=message())
        for step in steps:
            at = len(content)
            if isinstance(step, Hold):
                self.held.set()
                while not self._release.is_set():
                    if options is not None and getattr(options, "signal", None) is not None \
                            and getattr(options.signal, "is_set", lambda: False)():
                        break
                    await asyncio.sleep(0.01)
            elif isinstance(step, Say):
                content.append(TextContent(text=""))
                yield EventTextStart(content_index=at, partial=message())
                # Two deltas, so a client sees text arrive in pieces.
                half = len(step.text) // 2
                for piece in (step.text[:half], step.text[half:]):
                    if piece:
                        content[at] = TextContent(text=content[at].text + piece)
                        yield EventTextDelta(content_index=at, delta=piece, partial=message())
                yield EventTextEnd(content_index=at, content=step.text, partial=message())
            elif isinstance(step, Call):
                call = ToolCall(id=step.id, name=step.name, arguments=step.arguments)
                content.append(ToolCall(id=step.id, name=step.name, arguments={}))
                yield EventToolCallStart(content_index=at, partial=message())
                content[at] = call
                yield EventToolCallDelta(content_index=at, delta=json.dumps(step.arguments),
                                         partial=message())
                yield EventToolCallEnd(content_index=at, tool_call=call, partial=message())
        uses_tools = any(isinstance(step, Call) for step in steps)
        reason = "toolUse" if uses_tools else "stop"
        yield EventDone(reason=reason, message=message(reason))


class ScriptedTools:
    """The tools a turn is given: ``lookup`` runs freely, ``deploy`` needs approval."""

    def __init__(self) -> None:
        self.ran: list[str] = []

    def tool(self, name: str, *, approval: bool):
        from openprogram.models.providers.types import AgentTool, AgentToolResult, TextContent

        async def execute(_call_id, args, _cancel, _on_update):
            self.ran.append(name)
            return AgentToolResult(content=[TextContent(text=f"{name} ok")])

        made = AgentTool(
            name=name, label=name, description=f"The {name} tool.",
            parameters={"type": "object", "properties": {"target": {"type": "string"}}},
            execute=execute,
        )
        made._runtime_implementation = {
            "module": __name__, "qualname": f"ScriptedTools.tool:{name}",
            "code_sha256": hashlib.sha256(name.encode()).hexdigest(),
        }
        made._requires_approval = approval
        return made

    def all(self) -> list:
        return [self.tool("lookup", approval=False), self.tool("deploy", approval=True)]


@dataclass
class LiveWorker:
    url: str
    token: str
    state_dir: Path
    model: ScriptedModel
    tools: ScriptedTools

    def wait_idle(self, session_id: str) -> None:
        from openprogram.interfaces.server import server

        deadline = time.monotonic() + _WAIT_SECONDS
        while time.monotonic() < deadline:
            if not server._is_run_active(session_id):
                return
            time.sleep(0.02)
        raise AssertionError(f"session {session_id} still running")

    def install_program(self, name: str, source: str) -> None:
        """Install a user Program package ``name`` whose ``workflow.py`` is
        ``source``, committed as ``openprogram programs check`` leaves one;
        and have the Worker load it (``POST /api/programs/refresh``)."""
        import subprocess
        import urllib.request

        package = self.state_dir / "programs" / name
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(
            f"from .workflow import {name}\nPROGRAM_ENTRIES = [{name}]\n")
        (package / "workflow.py").write_text(source)
        for command in (["git", "init", "-b", "main"], ["git", "add", "--all"],
                        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                         "commit", "-m", "Program"]):
            subprocess.run(command, cwd=package, check=True, capture_output=True)
        host = self.url.split("://", 1)[1]
        request = urllib.request.Request(
            self.url + "/api/programs/refresh", data=b"{}", method="POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                     "Host": host, "X-Forwarded-Proto": "http"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=_WAIT_SECONDS) as response:
            response.read()


def _free_port() -> int:
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def live_worker(root: Path) -> Iterator[LiveWorker]:
    """Serve the Worker from ``root`` until the block ends."""
    from openprogram.interfaces.server.routes import docs
    from openprogram.models.providers.streaming import background_llm

    with pytest.MonkeyPatch.context() as patch:
        # Only requests from the conversation can consume the queued replies.
        # In particular, a title must never reach a later turn's Hold.
        patch.setattr(background_llm, "background_model", lambda: None)
        # Use the installed App's docs behavior. A source checkout would scan
        # and rebuild the entire site during an unrelated conversation test.
        patch.setattr(docs, "_is_source_checkout", lambda: False)
        yield from _serve(root, patch)


def _serve(root: Path, patch: pytest.MonkeyPatch) -> Iterator[LiveWorker]:
    import uvicorn

    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.owner_auth import OwnerAuthState
    from openprogram.models.providers.catalog import api_registry
    from openprogram.models.providers.types import Model
    from openprogram.runtime.conversation import turn_runtime
    from openprogram.runtime.conversation.turn_runtime import loop_runner

    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    patch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    patch.delenv("OPENPROGRAM_PROFILE", raising=False)
    # The store of the process stays at the folder where it was first asked for: this Worker opens its own.
    from openprogram.state.store.session import session_store
    patch.setattr(session_store.shared, "_default_store", None)
    # So does the runner of its jobs, which a test before may have left with a folder of its own.
    from openprogram.runtime.jobs.runner.shared import shutdown_runner
    shutdown_runner()

    model = ScriptedModel()
    tools = ScriptedTools()
    previous = api_registry.get_api_provider(_API)
    api_registry.register_api_provider(_API, model)
    resolved = Model(id=_MODEL, name=_MODEL, api=_API, provider=_PROVIDER,
                     base_url="http://live-worker.invalid")
    patch.setattr(turn_runtime, "_load_agent_profile",
                  lambda agent_id: {"id": agent_id or "main", "model": f"{_PROVIDER}/{_MODEL}"})
    patch.setattr(turn_runtime, "_resolve_model", lambda _profile, _override=None: resolved)
    patch.setattr(loop_runner, "_resolve_tools", lambda *_a, **_k: tools.all())
    # The scripted model is the one model enabled in Settings.
    import openprogram.models.listing as listing_package
    from openprogram.models.listing import listing
    for module in (listing_package, listing):
        patch.setattr(module, "list_enabled_models",
                      lambda *_a, **_k: [{"provider": _PROVIDER, "id": _MODEL, "name": _MODEL}])

    # Two saved Agents on that model, as Settings → Agents makes them.
    from openprogram.runtime.agent_registry import manager
    if manager.get("main") is None:
        manager.create("main", name="Main", provider=_PROVIDER, model_id=_MODEL, make_default=True)
    if manager.get("reviewer") is None:
        manager.create("reviewer", name="Reviewer", provider=_PROVIDER, model_id=_MODEL)

    port = _free_port()
    auth = OwnerAuthState.start(state_dir=state, bind_host="127.0.0.1", port=port, allowed_origins=())
    app = server.create_app(owner_auth=auth, port=port)
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                       access_log=False, proxy_headers=False, ))
    thread = threading.Thread(target=uv.run, name="live-worker", daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + _WAIT_SECONDS
        while not uv.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise AssertionError("the Worker did not start")
            time.sleep(0.02)
        yield LiveWorker(url=f"http://127.0.0.1:{port}", token=auth.token, state_dir=state,
                         model=model, tools=tools)
    finally:
        model.release()
        uv.should_exit = True
        thread.join(_WAIT_SECONDS)
        auth.close()
        if previous is None:
            api_registry._registry.pop(_API, None)
            api_registry._original_registry.pop(_API, None)
        else:
            api_registry.register_api_provider(_API, previous)
