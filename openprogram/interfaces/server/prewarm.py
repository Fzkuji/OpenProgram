"""Warm, in the background after a start, what the first turn would pay for.

The worker is resident, so whatever the first turn imports or builds once is
paid by one person: whoever sends the first message after a start. Measured
in an isolated worker (``docs/reference/design/runtime/operations/startup-latency.html``)
the first turn reached the model about 0.8 s later than every turn after it,
and nearly all of that was one-time imports on the turn's path: the provider
SDK of the model in use (``openai`` 0.44 s) and the macOS frameworks the
computer-use device description reads (0.12 s). This thread does them while
the person is still reading the screen, the way oh-my-pi warms its model
connection while the first frame is read.

Each step is best effort and only warms: a step that fails leaves the turn to
pay as before. Nothing here makes a request to a provider or changes state.
"""
from __future__ import annotations

import importlib
import logging
import pkgutil
import time

from openprogram.host import runtime_facts
from openprogram.operations.worker.startup_log import worker_print

_log = logging.getLogger(__name__)

#: What each wire API's adapter imports on its first request: the SDK, and
#: the resources its client builds on first use (``openai.resources`` is
#: another 0.19 s after ``openai``).
_SDK_OF_API = {
    "openai-completions": ("openai", "openai.resources"),
    "openai-responses": ("openai", "openai.resources"),
    "azure-openai-responses": ("openai", "openai.resources"),
    "anthropic-messages": ("anthropic", "anthropic.resources"),
    "google-generative-ai": ("google.genai",),
}

def _models_in_use() -> list[tuple[str, str]]:
    """``(provider, model)`` a new conversation and each Agent would answer with."""
    from . import runtime_management as rm

    picks: list[tuple[str, str]] = []
    provider, model = rm._resolve_session_provider_model(None, snapshot=True)
    if provider and model:
        picks.append((provider, model))
    try:
        from openprogram.runtime.agent_registry import manager as agents
        for spec in agents.list_all():
            pinned = spec.model
            if pinned and pinned.provider and pinned.id:
                picks.append((pinned.provider, pinned.id))
    except Exception:  # noqa: BLE001 - an unreadable Agent leaves the default
        _log.debug("agents unreadable while choosing what to warm", exc_info=True)
    return list(dict.fromkeys(picks))


def provider_sdks() -> list[str]:
    """Import the adapters and SDKs of the models in use; returns the modules imported."""
    from openprogram.models.providers.catalog.adapter_index import STREAMS
    from openprogram.models.providers.catalog.models import get_model

    modules: list[str] = []
    for provider, model_id in _models_in_use():
        api = getattr(get_model(provider, model_id), "api", "") or ""
        adapter = (STREAMS[api].module,) if api in STREAMS else ()
        for module in adapter + _SDK_OF_API.get(api, ()):
            if module not in modules:
                importlib.import_module(module)
                modules.append(module)
    return modules


#: What a turn imports inside functions, much of it on the event loop: each by
#: the module that brings the others. The counted work of ``first_send``
#: (``scripts/testing/perf``) says what is missing here.
_TURN_MODULES = (
    # Taking the message in.
    "openprogram.interfaces.server.websocket_actions.agent_invocation",
    "openprogram.runtime.conversation.turn_admission.turn_input",
    "openprogram.runtime.conversation.turn_admission.local_commands",
    "openprogram.runtime.conversation.production_driver",
    "openprogram.runtime.conversation.chat",
    "openprogram.runtime.conversation.bound_reply",
    "openprogram.runtime.conversation.cache_refresh",
    "openprogram.runtime.conversation.topics",
    "openprogram.runtime.conversation.view_context",
    "openprogram.runtime.conversation.rewinds.rewind_marks",
    "openprogram.runtime.conversation.peer_agents.sub_agent_run",
    "openprogram.runtime.conversation.session_settings.branch_config",
    "openprogram.runtime.conversation.session_settings.knowledge",
    "openprogram.runtime.conversation.turn_runtime.hook_context",
    "openprogram.runtime.conversation.turn_runtime.stop_hook",
    "openprogram.runtime.conversation.turn_runtime.turn_compaction",
    "openprogram.runtime.execution.admission_input.slash_actions",
    "openprogram.runtime.execution.projections.activity_runs",
    "openprogram.runtime.execution.run_control.wakeups",
    "openprogram.runtime.harnesses.execution",
    # First turn's Agent tool description. Only load the roster code here:
    # the turn checks installations and project-specific Agents as usual.
    "openprogram.runtime.harnesses.antigravity.agy",
    "openprogram.runtime.harnesses.cursor.client",
    "openprogram.runtime.harnesses.gemini_cli.client",
    "openprogram.runtime.harnesses.hermes.client",
    "openprogram.runtime.agent_registry.delegation",
    "openprogram.runtime.agent_registry.markdown_imports",
    "openprogram.runtime.agent_registry.gating",
    "openprogram.runtime.permissions.attended",
    "openprogram.runtime.permissions.rule",
    "openprogram.runtime.permissions.tool_authority",
    "openprogram.state.disk_reserve",
    "openprogram.state.project_commit",
    "openprogram.state.store.snapshot.project_snapshots",
    "openprogram.state.subagent_envelope",
    # What the model is given.
    "openprogram.runtime.context.engine",
    "openprogram.runtime.context.compaction.fork",
    "openprogram.runtime.context.compaction.request",
    "openprogram.state.code_index",
    "openprogram.state.memory.retrieval.bm25",
    "openprogram.state.memory.retrieval.layers",
    "openprogram.state.memory.runtime.writer_status",
    "openprogram.programs.tools.planning.todo.progress",
    "openprogram.programs.tools.planning.work_board",
    "openprogram.models.gateway.image_models",
    "tree_sitter_language_pack",
    # The loop and its requests.
    "openprogram.runtime.agent.loop.driver",
    "openprogram.runtime.agent.loop.session",
    "openprogram.runtime.agent.loop.bandit_hook",
    "openprogram.runtime.agent.loop.memory_cache_hook",
    "openprogram.runtime.agent.loop.provider_lifecycle",
    "openprogram.runtime.agent.loop.tool_epoch",
    "openprogram.runtime.agent.runtime.execution_stream.adapter",
    "openprogram.runtime.agent.runtime.provider_search",
    "openprogram.runtime.agent.scopes.agent",
    "openprogram.runtime.agent.scopes.runtime",
    "openprogram.runtime.agent.tool_defaults",
    "openprogram.runtime.agent.turns.api",
    "openprogram.models.auth.context",
    "openprogram.models.listing.auto_model",
    "openprogram.models.auth.tenant_resolver",
    "openprogram.models.usage.request",
    "openprogram.models.providers.failures.failover",
    "openprogram.models.providers.http_transport.connections",
    "openprogram.models.providers.http_transport.http_client",
    "openprogram.models.providers.recording.wire_facts",
    "openprogram.models.providers.request_hygiene.redaction",
    "openprogram.models.providers.settings.tool_search_spec",
    "openprogram.models.providers.shared.bedrock_auth",
    "openprogram.models.providers.shared.cache_key",
    "openprogram.models.providers.shared.opencode_headers",
    "openprogram.models.providers.streaming.background_llm",
    "openprogram.models.providers.streaming.credential_failover",
)


def turn_modules() -> list[str]:
    """Import the modules a turn loads on its first run."""
    runtime_facts.load_programs()
    for name in _TURN_MODULES:
        try:
            importlib.import_module(name)
        except ImportError:  # A library that is an option, or not built for this computer.
            _log.debug("not imported ahead: %s", name, exc_info=True)
    from openprogram.programs.tools.computer_use.computer_use import providers
    from openprogram.runtime.conversation import turn_runtime

    return [turn_runtime.__name__, providers.__name__]


def computer_use_frameworks() -> bool:
    """Load the frameworks the computer-use device description reads each turn."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks

    if not frameworks.support()["available"]:
        return False
    frameworks._Frameworks.get()
    return True


#: What building and serving the app loads, a good part of it inside functions,
#: and what the worker starts around it.
_SERVING_PACKAGES = (
    "openprogram.interfaces.server",
    "openprogram.interfaces.mcp_server",
    "openprogram.interfaces.a2a",
    "openprogram.interfaces.channels",
    "openprogram.extensions",
    "openprogram.models.auth",
    "openprogram.models.gateway",
    "openprogram.models.listing",
    "openprogram.models.providers.adapters",
    "openprogram.models.providers.catalog",
    "openprogram.operations",
    "openprogram.programs._host",
    "openprogram.runtime",
    "openprogram.state",
    "uvicorn.lifespan",
    "uvicorn.loops",
    "uvicorn.protocols",
)


def import_server() -> None:
    """Import what the Server needs to answer, and do nothing else.

    What a worker that waits to replace another one does meanwhile
    (``operations/worker/handover.py``): the profile is not its own yet, so
    this may not open a store, read a key or start a thread. ``create_app``
    then finds its modules loaded. Packages are walked, so a new route needs
    no entry here; a module this computer cannot import is left to its use.
    """
    for name in _SERVING_PACKAGES:
        package = importlib.import_module(name)
        for module in pkgutil.walk_packages(package.__path__, f"{name}.", onerror=lambda _name: None):
            if module.name.endswith("__main__"):
                continue
            try:
                importlib.import_module(module.name)
            except Exception:  # noqa: BLE001 - another platform's, or an option not installed
                _log.debug("not imported ahead: %s", module.name, exc_info=True)


def load_libraries() -> None:
    """Load every library a worker of this version can come to load.

    For ``operations/worker/library_readiness.py``, which runs this module in
    a process of its own: the operating system's check of a new native library
    is made there, once, instead of in the worker.
    """
    import_server()
    for module in sorted({name for names in _SDK_OF_API.values() for name in names}):
        try:
            importlib.import_module(module)
        except ImportError:
            _log.debug("not installed: %s", module)
    for step in (turn_modules, computer_use_frameworks):
        try:
            step()
        except Exception:  # noqa: BLE001 - the worker meets it again and says so
            _log.debug("not loaded: %s", step.__name__, exc_info=True)


STEPS = (provider_sdks, turn_modules, computer_use_frameworks)


def run(steps=STEPS) -> dict[str, float]:
    """Run every step in turn; returns each finished step's seconds."""
    took: dict[str, float] = {}
    for step in steps:
        began = time.monotonic()
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - the turn pays as before
            _log.debug("prewarm step %s failed", step.__name__, exc_info=True)
            worker_print(f"prewarm: {step.__name__} skipped ({type(exc).__name__})")
            continue
        took[step.__name__] = time.monotonic() - began
    if took:
        worker_print("prewarm: " + ", ".join(f"{name} {seconds * 1000:.0f} ms" for name, seconds in took.items()))
    return took


__all__ = ["STEPS", "computer_use_frameworks", "import_server", "load_libraries", "provider_sdks", "run", "turn_modules"]

if __name__ == "__main__":
    load_libraries()
