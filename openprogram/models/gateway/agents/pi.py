"""Pi (``pi``, the pi-coding-agent): ``settings.json`` and ``models.json`` in
its agent folder, ``$PI_CODING_AGENT_DIR`` (``~`` standing for home) else
``~/.pi/agent`` (Pi's config.js ``getAgentDir``).

After yetone/magpie ``internal/agent/agents.go`` ``pi``/``piIn``/``piDir`` and
``pi.go`` (MIT License, Copyright (c) yetone); the format is ``pi_like.py``.
A relative ``PI_CODING_AGENT_DIR`` is Pi's working directory's, which
OpenProgram can't know, so it is not taken. Gemini's API is left out of
Pi's folder (magpie ``piAsked``): pi-ai's Google adapter takes no
per-request fetch, so a Gemini model is asked on Chat. Beside the provider
in ``models.json``, Pi alone (a fork's extensions may not be Pi's) gets
OpenProgram's extension, ``extensions/openprogram.ts``, which registers the
gateway's decision and image models for Pi's codemode (``pi_extension.py``,
magpie ``pi_extension.go``). magpie's pi-magpie package is magpie's own
program.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

from . import pi_extension
from .base import Agent, Wiring, Write
from .pi_like import env_dir, pi_like


def folder() -> Path:
    return env_dir("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent"


def agent() -> Agent:
    found = pi_like("pi", "Pi", folder, drop_gemini=True, protocol=True, ua=("pi-",))
    provider_wire = found.wire

    def wire(at: Wiring) -> list[Write]:
        return [*provider_wire(at), *pi_extension.writes(folder(), at)]

    return dataclasses.replace(found, wire=wire)
