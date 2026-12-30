"""Prompt text for the agent tool (description shown to the LLM).

The description ends with the roster of saved Agents other agents may use
(``roster_text``), as Claude Code lists its ``subagent_type``s in the Agent
tool prompt. The roster is sorted by Agent id, so an edit to one Agent
moves nothing else, and an edit that changes it announces the prefix break
(``agent_registry.manager``: ``expect_break_everywhere("agent_roster")``).
"""
from __future__ import annotations

DESCRIPTION = (
    "Spawn a new agent for a bounded task; returns `<agent name id status>` (or execution_id if background — results "
    "push as notices; use `wait_agents` to block). Message existing agents via `send_message`.\n"
    "- `start_from`: `'fresh'` (default, sees ONLY `prompt` — write a self-contained brief), `'fork'` (cached copy; "
    "own Agent only; cannot spawn children), or `'SID:MSG_ID'`.\n"
    "- `isolation`: `'worktree'`, `'none'`, or empty (auto worktree for editable background agents in git repos). "
    "Review diff & tests before `worktree_merge`.\n"
    "- On failure, retry narrower via `send_message` or report to user; do not silently redo its work."
)


def roster_text(agents: list[tuple[str, str, str]]) -> str:
    """The list of Agents other agents may use: ``(id, name, description)``."""
    if not agents:
        return ""
    lines = ["", "", "Agents you can start with agent=…:"]
    for agent_id, name, description in agents:
        about = " ".join((description or "").split())
        if len(about) > 160:
            about = about[:159] + "…"
        label = name or agent_id
        ident = f" ({agent_id})" if name and name != agent_id else ""
        lines.append(f"- {label}{ident}" + (f" — {about}" if about else ""))
    return "\n".join(lines)
