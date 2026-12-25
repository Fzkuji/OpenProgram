"""OpenCode (``opencode.json`` in ``$OPENCODE_CONFIG_DIR``, else ``$XDG_CONFIG_HOME/opencode``).

After yetone/magpie ``internal/agent/agents.go`` ``opencode``/``openCodeLike``/
``openCodeDir`` and ``opencode_v2.go`` (MIT License, Copyright (c) yetone).
Connecting writes OpenProgram's provider (``opencode_format.py``), ``model``
and the small model when one is picked, in OpenCode 2's words for an
OpenCode 2 on PATH; an OpenCode that loads plugins (1.4.0, 2.0.5 on) gets the
plugin that fetches the model list from the gateway as it starts.
OpenCode is told apart at the gateway by its User-Agent (``opencode/<v>``),
so it is given the gateway's plain key. OpenChamber runs on this same
config (``openchamber.py``).

After ``opencode_protocol.go`` and ``opencode_effort.go`` too: an OpenCode 2's
row picks the protocol OpenProgram's models are asked on (Chat Completions,
Responses or Anthropic Messages), kept as the user's own setting
(``Field.kept``) and carried out by rewriting the provider where the file has
it, OpenChamber's provider with it; its effort is the variant OpenCode asks
the model at when a session names none.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import tr

from .base import Agent, Field, Wiring, Write
from .opencode_format import (PACKAGES, PROTOCOLS, config_file, config_home, discovers, installed_version,
                              is_two, offered, opencode_writes)

_log = logging.getLogger(__name__)

AGENT_ID = "opencode"


def home() -> Path:
    """The folder OpenCode reads its user config from: ``$OPENCODE_CONFIG_DIR``
    when set, else ``$XDG_CONFIG_HOME/opencode``. OpenCode 2 reads that folder
    in place of the other; OpenCode 1 reads both, the variable's last, so
    what is written there wins in either (magpie ``openCodeDir``)."""
    moved = os.environ.get("OPENCODE_CONFIG_DIR", "").strip()
    if moved:
        return Path(os.path.abspath(os.path.expanduser(moved)))
    return config_home() / "opencode"


def config_path() -> Path:
    return config_file(home(), AGENT_ID)


def version() -> str:
    """The version of the opencode on PATH (patched in tests)."""
    return installed_version("opencode")


def picked_protocol() -> str:
    """The protocol picked for OpenCode, whatever its version (magpie
    ``openCodePicked``); ``""`` is Chat Completions."""
    from ..kept_picks import kept
    value = kept(AGENT_ID).get("protocol") or ""
    return value if value in PACKAGES else ""


def protocol() -> str:
    """The protocol OpenCode asks OpenProgram's models on: the one picked for
    an OpenCode 2, else Chat (magpie ``openCodeProtocol``)."""
    return picked_protocol() if is_two(version()) else ""


def _protocols() -> list[tuple[str, str]]:
    """The protocol row's choices, shown for an OpenCode 2 alone (magpie
    ``openCodeProtocolField``)."""
    return list(PROTOCOLS) if is_two(version()) else []


def _apply_kept(picks: dict[str, str]) -> None:
    """A protocol picked rewrites OpenProgram's provider where the file has
    it, OpenCode's and OpenChamber's (both name it in OpenCode's file)."""
    from . import engine
    for agent_id in (AGENT_ID, "openchamber"):
        try:
            engine.sync(agent_id)
        except Exception:  # noqa: BLE001 - one not connected or not readable keeps its file
            _log.debug("%s not synced to the protocol picked", agent_id, exc_info=True)


def efforts(values: dict[str, str]) -> list[str]:
    """The effort row's choices: the levels of the model picked, on the
    protocol picked (magpie ``openCodeOffered``)."""
    from .model_rows import picked
    return offered(picked(values), protocol())


def _wire(at: Wiring) -> list[Write]:
    found = version()
    return opencode_writes(config_path(), at, two=is_two(found), discover=discovers(found),
                           api=picked_protocol())


def _notice() -> str:
    from .running import any_running
    if any_running(r"(^|/)opencode( |$)"):
        return tr("OpenCode reads its config at start-up — restart open opencode sessions to use this.",
                  "OpenCode 在启动时读取配置；请重启已打开的 opencode 对话。")
    return ""


def _fields() -> list[Any]:
    from .model_rows import choice
    return [Field("model", "Model"), Field("small", "Small model", quiet=True),
            Field("effort", "Effort", quiet=True, options=choice(AGENT_ID, efforts)),
            Field("protocol", "Protocol", quiet=True, options=_protocols, kept=True)]


def _held() -> list[Path]:
    return [Path.home() / ".opencode" / "bin" / "opencode"]


def agent() -> Agent:
    return Agent(
        id=AGENT_ID, name="OpenCode", icon="opencode", aliases=("oc",), kind="cli",
        protocol="openai-chat", bin="opencode", dir=home, path=config_path,
        fields=_fields(), apply_kept=_apply_kept,
        ua=("opencode",), wire=_wire, notice=_notice, held_at=_held,
    )
