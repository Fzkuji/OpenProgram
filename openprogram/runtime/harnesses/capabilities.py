"""The capabilities an external engine actually supplies to a conversation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from openprogram.runtime.harnesses.acp.agents import BUILT_IN as _ACP_AGENTS


@dataclass(frozen=True)
class EngineCapabilities:
    """One registration for selection, command admission and dispatch.

    Permission requests describe what an engine sends to the host. No current
    adapter mediates every tool, reserves each provider call, guarantees an
    execution deadline, or resumes the native agent's checkpoints.
    """

    module: str
    class_name: str
    approvals: Literal["app_server", "control", "acp", "engine"]
    stop: Literal["interrupt", "cancel_prompt", "stop_process", "cancel_or_stop_process"]
    usage: Literal["calls", "result", "optional_steps", "unavailable"]
    steer: bool = False
    compact: bool = False
    confirms_stop: bool = False
    #: The agent an engine that runs several is made for (its argument).
    agent: str = ""

    @property
    def controls(self) -> frozenset[str]:
        return frozenset({"steer"}) if self.steer else frozenset()


ENGINES: dict[str, EngineCapabilities] = {
    "codex-harness": EngineCapabilities(
        "codex", "CodexEngine", "app_server", "interrupt", "calls", steer=True, compact=True, confirms_stop=True,
    ),
    "deepseek-harness": EngineCapabilities(
        "deepseek", "DeepSeekHarnessEngine", "acp", "cancel_prompt", "result", confirms_stop=True,
    ),
    "claude-code-harness": EngineCapabilities(
        "claude_code", "ClaudeCodeEngine", "control", "interrupt", "result", steer=True,
    ),
    "gemini-cli-harness": EngineCapabilities(
        "gemini_cli", "GeminiCliEngine", "acp", "cancel_prompt", "result", confirms_stop=True,
    ),
    "antigravity-harness": EngineCapabilities(
        "antigravity", "AntigravityEngine", "engine", "cancel_or_stop_process", "optional_steps", steer=True,
    ),
    "hermes-harness": EngineCapabilities(
        "hermes", "HermesEngine", "acp", "cancel_prompt", "result", confirms_stop=True,
    ),
    "cursor-harness": EngineCapabilities(
        "cursor", "CursorEngine", "engine", "stop_process", "unavailable",
    ),
}


def acp_engine(agent_id: str) -> EngineCapabilities:
    """The registration of an agent the general ACP engine runs."""
    return EngineCapabilities("acp", "AcpEngine", "acp", "cancel_prompt", "result", confirms_stop=True, agent=agent_id)


ENGINES.update({agent.provider: acp_engine(agent.id) for agent in _ACP_AGENTS.values()})
