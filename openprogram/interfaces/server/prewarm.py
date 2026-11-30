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
import time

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
    """Import the SDKs of the models in use; returns the modules imported."""
    from openprogram.models.providers.catalog.models import get_model

    modules: list[str] = []
    for provider, model_id in _models_in_use():
        model = get_model(provider, model_id)
        for module in _SDK_OF_API.get(getattr(model, "api", "") or "", ()):
            if module not in modules:
                importlib.import_module(module)
                modules.append(module)
    return modules


def turn_modules() -> list[str]:
    """Import the modules a turn loads on its first run."""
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


__all__ = ["STEPS", "computer_use_frameworks", "provider_sdks", "run", "turn_modules"]
