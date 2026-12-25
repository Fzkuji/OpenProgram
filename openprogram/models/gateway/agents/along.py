"""Agents that run other agents on those agents' own settings, switched along with them.

After yetone/magpie ``internal/agent/along.go`` (MIT License, Copyright (c)
yetone). An agent that runs others on their own settings (Orca runs the
user's Codex and Claude Code) is on OpenProgram exactly when they are:
switching Codex on or off switches Orca with it, and Orca's own switch
connects or disconnects them. Nothing of Orca's own can be set apart, so
what moved with the agent switched is said, never left to look like a bug.

A runner registers itself here (:func:`register`): the agents it runs that
are on this computer, and those OpenProgram connected along with it, which
its disconnect takes off again. :func:`follows` is the refusal of a
runner's disconnect when OpenProgram connected none of them along with it;
:func:`along` is what a disconnect takes off with it, for its confirmation;
:class:`Linked`, taken before a change and read after, says what switched
along.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

from openprogram.host._platform.language import tr

from .base import Agent

RUNNER_ON = "{app} runs {agent} on {agent}'s own settings, so {app} is on OpenProgram too."
RUNNER_ON_ZH = "{app} 按 {agent} 自己的设置运行它，因此 {app} 也已使用 OpenProgram。"
RUNNER_OFF = "{app} runs {agent} on {agent}'s own settings, so {app} is off OpenProgram too."
RUNNER_OFF_ZH = "{app} 按 {agent} 自己的设置运行它，因此 {app} 也不再使用 OpenProgram。"
RAN_OFF = "{app} runs {agent} on {agent}'s own settings, so turning {app} off took {agent} off OpenProgram too."
RAN_OFF_ZH = "{app} 按 {agent} 自己的设置运行它，因此停用 {app} 时，{agent} 也不再使用 OpenProgram。"


@dataclass(frozen=True)
class Runner:
    """What a runner says of the agents it runs (magpie ``Agent.Runs`` and ``OffTakes``)."""

    runs: Callable[[], list[Agent]]
    """The agents it runs that are on this computer, in order."""
    off_takes: Callable[[], list[Agent]]
    """Those OpenProgram connected along with it that are on OpenProgram now."""
    on: Callable[[], bool]
    """It is on OpenProgram: every agent it runs here is."""


#: The runners, by agent id.
RUNNERS: dict[str, Runner] = {}


def register(agent_id: str, runner: Runner) -> None:
    RUNNERS[agent_id] = runner


def _runner(agent_id: str) -> Optional[Runner]:
    if agent_id not in RUNNERS:
        # a runner registers as its module, named for its id, loads
        import importlib
        from . import MODULES
        if agent_id in MODULES:
            importlib.import_module(f"{__package__}.{agent_id}")
    return RUNNERS.get(agent_id)


def wired(agent_id: str) -> bool:
    """The agent is connected to this OpenProgram, its files as it wrote them."""
    from .. import stash
    from .engine import owned
    try:
        return stash.entry(agent_id) is not None and owned(agent_id)
    except Exception:  # noqa: BLE001 - an agent the registry lacks, or an unreadable stash
        return False


def and_list(names: list[str]) -> str:
    """Names joined as a sentence says them: "Codex and Claude Code"."""
    if len(names) > 1:
        return ", ".join(names[:-1]) + " and " + names[-1]
    return names[0] if names else ""


def follows_said(app: str, agents: list[str]) -> str:
    """The refusal of a runner's disconnect when OpenProgram connected none of
    the agents it runs along with it (magpie ``FollowsError``): it is on
    OpenProgram exactly while they are, and they are the user's own,
    connected on their own rows. Nothing was changed."""
    if len(agents) == 1:
        return (f"{app} runs {agents[0]} on {agents[0]}'s own settings, so it is on OpenProgram exactly while "
                f"{agents[0]} is. To take {app} off OpenProgram, disconnect {agents[0]}. Nothing was changed")
    return (f"{app} runs {and_list(agents)} on their own settings, so it is on OpenProgram only while each of them "
            f"is. To take {app} off OpenProgram, disconnect one of them. Nothing was changed")


def follows_said_zh(app: str, agents: list[str]) -> str:
    """:func:`follows_said` in Chinese."""
    if len(agents) == 1:
        return (f"{app} 按 {agents[0]} 自己的设置运行它，因此只在 {agents[0]} 使用 OpenProgram 时使用 OpenProgram。"
                f"要让 {app} 不再使用 OpenProgram，请断开 {agents[0]}。未作更改")
    return (f"{app} 按 {'、'.join(agents)} 各自的设置运行它们，因此只在它们都使用 OpenProgram 时使用 OpenProgram。"
            f"要让 {app} 不再使用 OpenProgram，请断开其中一个。未作更改")


def follows(agent: Agent) -> tuple[str, str]:
    """The refusal of ``agent``'s disconnect (:func:`follows_said`) in English and in Chinese when it would
    take off nothing OpenProgram connected along with it while it is on; two empty texts else."""
    runner = _runner(agent.id)
    if runner is None or runner.off_takes() or not runner.on():
        return "", ""
    ran = [each.name for each in runner.runs()]
    return follows_said(agent.name, ran), follows_said_zh(agent.name, ran)


def ran_by(agents: list[Agent]) -> dict[str, list[Agent]]:
    """By id, the agents run by others among ``agents``, each with the runners
    here that run it (magpie ``RanBy``)."""
    out: dict[str, list[Agent]] = {}
    for runner_agent in agents:
        runner = _runner(runner_agent.id)
        if runner is None or not runner_agent.installed():
            continue
        for ran in runner.runs():
            if ran.id != runner_agent.id:
                out.setdefault(ran.id, []).append(runner_agent)
    return out


def along(agent: Agent, by: Optional[dict[str, list[Agent]]] = None) -> list[Agent]:
    """What ``agent``'s disconnect takes off OpenProgram with it (magpie
    ``Along``): the agents it runs that OpenProgram connected along with it,
    or the runners of it that are on now, which are on only while it is."""
    runner = _runner(agent.id)
    if runner is not None:
        return runner.off_takes()
    if by is None:
        from . import all_agents
        by = ran_by(all_agents())
    return [b for b in by.get(agent.id, []) if _on(b)]


def _on(agent: Agent) -> bool:
    runner = _runner(agent.id)
    return runner.on() if runner is not None else wired(agent.id)


@dataclass
class Linked:
    """Taken before a change to an agent: every agent switching it can switch
    too, with whether it is on OpenProgram (magpie ``Linked``)."""

    agent: Agent
    runs: list[Agent] = field(default_factory=list)
    by: list[Agent] = field(default_factory=list)
    on: dict[str, bool] = field(default_factory=dict)

    def said(self) -> str:
        """What changed since in the agents linked to it, a sentence each: a
        runner switched with it either way, an agent it runs taken off with
        it. One it runs put on with it is its own notice to say."""
        out = []
        for runner_agent in self.by:
            was, now = self.on.get(runner_agent.id, False), _on(runner_agent)
            if not was and now:
                out.append(tr(RUNNER_ON, RUNNER_ON_ZH).format(app=runner_agent.name, agent=self.agent.name))
            elif was and not now:
                out.append(tr(RUNNER_OFF, RUNNER_OFF_ZH).format(app=runner_agent.name, agent=self.agent.name))
        for ran in self.runs:
            if self.on.get(ran.id) and not wired(ran.id):
                out.append(tr(RAN_OFF, RAN_OFF_ZH).format(app=self.agent.name, agent=ran.name))
        return " ".join(out)


def linked_of(agent: Agent, agents: Optional[list[Agent]] = None) -> Linked:
    """``agent``'s :class:`Linked` now, among ``agents`` (every agent here by default)."""
    if agents is None:
        from . import all_agents
        agents = all_agents()
    runner = _runner(agent.id)
    linked = Linked(agent=agent, runs=runner.runs() if runner is not None else [], by=ran_by(agents).get(agent.id, []))
    for other in linked.runs:
        linked.on[other.id] = wired(other.id)
    for other in linked.by:
        linked.on[other.id] = _on(other)
    return linked
