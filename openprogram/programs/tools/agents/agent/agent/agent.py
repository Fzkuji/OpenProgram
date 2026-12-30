"""agent — start a new agent for a bounded task and return its result.

A helper is a branch of the caller's conversation DAG. Three start points:

  * ``start_from="fresh"`` (default) — a new root that sees only the
    prompt (``context_mode="clean"``). The light peers on the reference
    board (Maka, Hermes, OpenCode, Kimi Code, Antigravity) all start a
    helper from its brief; it is the cheap default.
  * ``start_from="fork"`` — forks off the caller's turn with the whole
    conversation, and keeps the caller's tool list so the provider's
    prompt cache is shared (Claude Code's fork). Only with the caller's
    own Agent; another Agent falls back to fresh with a note.
  * ``start_from="SID:MSG_ID"`` — forks off that exact node (any session).

``inherit`` and ``clean`` are the older names of fork and fresh.

``agent`` names a saved Agent (id or name) that other agents may use; the
tool's description lists them (``agent_registry/delegation.py``).
``agent="antigravity"`` (or ``agy``), when no saved Agent has that name,
runs the helper in Google Antigravity's own ``agy`` CLI, headless, on the
person's own sign-in (``OUTSIDE_HELPERS``): the prompt goes in, agy's reply
comes back as the result, and its conversation is kept, so a message sent to
the helper later goes on in it. It is listed with the Agents while agy is
installed. ``agent_id`` is the older parameter name. There is no per-call model:
the Agent's own settings decide it (Codex v2 and ZCode removed the
per-call override).

Every result, waited or pushed later as a notice, is the result block of
``runtime/jobs/agent_result.py``. Talking to an agent that already exists
is ``send_message``'s job; ``to=`` here is refused with a pointer to it.

Design: docs/reference/design/runtime/collaboration/agent-collaboration.html.
"""
from __future__ import annotations

import sys
import threading
from typing import Any
from collections import OrderedDict

from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.programs._host.runtime import ToolReturn, function
from openprogram.runtime.harnesses.acp.agents import BUILT_IN as _ACP_AGENTS
from openprogram.runtime.permissions import refusal
from openprogram.runtime.jobs.chain_budgets import (
    delegation_budget_left as _delegation_budget_left,
)

from .prompt import DESCRIPTION
import logging

_log = logging.getLogger(__name__)


# Spawn and fan-out budgets: how many generations of NEW agents a chain
# may create, and how many NEW agents one parent turn may create; the
# reasoning and the peers they follow are in chain_budgets.py.
# Spawn budget: how many generations of NEW agents a chain may create.
# 1 by default (depth.MAX_SPAWN_DEPTH): the main agent delegates and a
# helper does the work itself; the helper's tool list has no ``agent``
# (depth.delegation_budget_left), so the limit costs no refused calls.
# The reasoning and the peers it follows are in depth.py.
from openprogram.runtime.jobs.chain_budgets import (  # noqa: E402
    max_spawn_depth,
    max_spawn_fanout,
)



# Children already created by each parent turn, keyed (session, turn).
# Module state rather than a ContextVar because every tool body runs in
# its own ``copy_context()`` (programs/_host/runtime.py), so a ContextVar
# written by one ``agent`` call is invisible to the next one in the same
# turn. Bounded: a turn's key is dropped once _FANOUT_TURNS newer turns
# have run, long after the turn itself ended.
_FANOUT_TURNS = 256
_fanout_lock = threading.Lock()
_fanout_used: OrderedDict[tuple[str, str], int] = OrderedDict()


def claim_fanout_slot(session_id: str, turn_id: str) -> int | None:
    """Reserve one child slot for this parent turn.

    Returns ``None`` when the spawn may proceed, or the number already
    created when the turn is at its limit. Counted per turn rather than
    per live child: a turn that spawns, collects and spawns again is the
    same runaway shape as one that spawns in a burst, and the count is
    what the refusal text has to quote.
    """
    limit = max_spawn_fanout()
    if not limit:
        return None
    key = (session_id, turn_id)
    with _fanout_lock:
        used = _fanout_used.get(key, 0)
        if used >= limit:
            return used
        _fanout_used[key] = used + 1
        _fanout_used.move_to_end(key)
        while len(_fanout_used) > _FANOUT_TURNS:
            _fanout_used.popitem(last=False)
    return None


def release_fanout_slot(session_id: str, turn_id: str) -> None:
    """Return a slot reserved by :func:`claim_fanout_slot`."""
    limit = max_spawn_fanout()
    if not limit:
        return
    key = (session_id, turn_id)
    with _fanout_lock:
        used = _fanout_used.get(key, 0)
        if used <= 1:
            _fanout_used.pop(key, None)
        else:
            _fanout_used[key] = used - 1


def _release_after_spawn_failure(
    session_id: str, turn_id: str, exc: BaseException,
) -> None:
    """Release only real launch failures, not quota admission refusals."""
    from openprogram.runtime.jobs.resource_governance import AdmissionRejected
    if isinstance(exc, AdmissionRejected):
        return
    release_fanout_slot(session_id, turn_id)


def _spawn_parent_id() -> str | None:
    """The DAG node a clean spawn should hang off.

    Prefer the executing Agent method's code node (``_call_id``): a
    composer-launched function has no assistant turn, and an LLM-issued
    function should own its inner ``agent()`` calls. Fall back to the
    dispatcher turn id, including the ``|node:<id>`` suffix process_runner
    threads for a pre-created function node.
    """
    try:
        from openprogram.runtime.agent.scopes.state import current_call_id
        cid = current_call_id()
        if cid:
            return cid
    except Exception:
        # Call state is optional context; fall back to the dispatcher turn id.
        _log.debug("current call id unavailable", exc_info=True)
    try:
        from openprogram.state.store import _current_turn_id
        raw = _current_turn_id.get() or ""
    except Exception:
        raw = ""
    if "|node:" in raw:
        raw = raw.rsplit("|node:", 1)[-1]
    if not raw or raw == "ROOT":
        return None
    return raw


def _resolve_parent() -> tuple[str | None, str | None, str | None]:
    """Pull (session_id, assistant_msg_id, default_agent_id) from the
    ambient ContextVars + the parent's session row. Returns
    (None, ...) if either ContextVar is unset — the tool can't run
    without a parent turn to hang off."""
    try:
        from openprogram.runtime.execution.run_control.binding import (
            _current_session_id,
        )
        sid = _current_session_id.get(None)
    except Exception:
        sid = None
    aid = _spawn_parent_id()
    agent_id = None
    if sid:
        try:
            from openprogram.runtime.context.session_database import default_db
            sess = default_db().get_session(sid) or {}
            agent_id = sess.get("agent_id")
        except Exception:
            agent_id = None
    return sid, aid, agent_id


AGENT_NAME_MAX = 48


def agent_name(description: str | None) -> str:
    """A sub-agent's name: its ``description`` as written, on one line and
    at most ``AGENT_NAME_MAX`` characters, cut at a word boundary when one
    falls in the second half. Spaces stay as typed, two in a row included,
    as Claude Code keeps an Agent call's description; only a line break or
    tab, with the indentation around it, becomes one space. send_message
    reaches it by this exact text; see addressing.name_key for the looser
    match that folds spaces."""
    import re
    # Every line boundary str.splitlines knows (U+2028, NEL and the rest),
    # and tabs, so the name is one line whatever the description held.
    breaks = "\t\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
    text = re.sub(f" *[{breaks}][ {breaks}]*", " ", description or "").strip()
    if len(text) <= AGENT_NAME_MAX:
        return text
    cut = text[:AGENT_NAME_MAX + 1]
    space = cut.rfind(" ")
    if space >= AGENT_NAME_MAX // 2:
        return cut[:space].rstrip(" ,;:-")
    return text[:AGENT_NAME_MAX].rstrip()


def _isolated_worktree(session_id: str, label: str, job_id: str):
    """Create the worktree an ``isolation="worktree"`` sub-agent runs in.

    Made from the repository of the folder this turn works in, so a
    sub-agent of a branch that itself runs in a worktree nests inside it
    and merges back into it. That folder is the turn's worktree, else the
    conversation's project folder, else the configured default folder —
    never the server process's working directory, which is wherever the
    worker happened to start (a checkout of OpenProgram itself, under a
    test run). Returns ``(worktree, error_text)``."""
    import subprocess
    from openprogram.runtime.conversation.session_settings.workdir import project_workdir_for
    from openprogram.state.paths import configured_workdir
    from openprogram.state.worktree.context import current_worktree_path
    from openprogram.state.worktree.manager import WorktreeError, get_manager
    from openprogram.state.worktree.store import current_branch_for
    base = current_worktree_path()
    if not base:
        folder = project_workdir_for(session_id)
        base = str(folder) if folder is not None else configured_workdir()
    top = None
    if base:
        try:
            proc = run_with_deadline(["git", "rev-parse", "--show-toplevel"], cwd=base,
                                     encoding="utf-8", errors="replace", text=True, timeout=10)
            top = proc.stdout.strip() if proc.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            top = None
    if not top:
        return None, (f"[agent error] isolation='worktree' needs a git repository, and "
                      f"{base or 'this turn'} is not in one. Spawn without isolation, "
                      "or work in a repository.")
    try:
        wt = get_manager().create_worktree(
            top, label=label or "agent", parent_session=session_id,
            parent_job=job_id, parent_branch=current_branch_for(session_id),
            ephemeral=True,
        )
    except WorktreeError as exc:
        return None, f"[agent error] {exc}"
    # The sub-agent's prompt says that it runs (``project_commands.standing_note``).
    from openprogram.host.project_commands import folder_in_worktree, prepare_new
    prepare_new(folder_in_worktree(wt.worktree_path, wt.source_repo, project_workdir_for(session_id)))
    return wt, None


def _worktree_outcome(worktree) -> str:
    """What the caller learns about a finished isolated run's worktree."""
    from openprogram.state.worktree.manager import get_manager
    manager = get_manager()
    try:
        if manager.discard_if_unchanged(worktree.id) is not None:
            return f"[worktree {worktree.id}] the agent changed nothing; its worktree was removed."
        current = manager.get_worktree(worktree.id) or worktree
        summary = manager.summarize(current)
    except Exception as exc:  # noqa: BLE001
        return f"[worktree {worktree.id}] at {worktree.worktree_path}: {exc}"
    count = len(summary["files"])
    pending = " (uncommitted changes)" if summary["dirty"] else ""
    return (f"[worktree {worktree.id}] {count} file(s) changed{pending} on branch "
            f"{worktree.branch_name} at {worktree.worktree_path}. Nothing reached "
            f"{worktree.source_repo} yet: commit there and call worktree_merge("
            f"worktree_id={worktree.id!r}, strategy='auto'), or worktree_discard it; "
            "the person can also merge or discard it from the input box.")


_START_ALIASES = {"inherit": "fork", "clean": "fresh"}


def _resolve_agent(ref: str, parent_agent: str | None) -> tuple[str, object, str | None]:
    """``(agent_id, spec_or_None, error)`` for the Agent a call asks for.

    Empty runs the caller's own Agent. A name or id must be a saved Agent
    other agents may use (``delegation``), except the caller's own."""
    own = parent_agent or "main"
    ref = (ref or "").strip()
    try:
        from openprogram.runtime.agent_registry import delegation, manager
    except Exception:  # pragma: no cover - registry is part of the package
        return (ref or own), None, None
    if not ref:
        try:
            return own, manager.get(own), None
        except Exception:
            return own, None, None
    try:
        # Saved Agents and the project's Markdown agent files.
        specs = delegation.delegatable()
    except Exception:
        specs = []
    spec = delegation.find(ref, specs)
    if spec is None:
        if not specs:
            # No registry on this instance (a bare test or a fresh state
            # dir): the id is taken as given, as before.
            return ref, None, None
        names = ", ".join(name for _, name, _ in delegation.roster(specs)) or "none"
        return ref, None, (f"[agent error] no saved Agent is named {ref!r}. Agents you can "
                           f"start: {names}. Leave agent empty to run your own Agent.")
    if spec.id != own and not delegation.delegation_enabled(spec):
        return spec.id, spec, (f"[agent error] Agent {spec.name or spec.id!r} is not offered "
                               "to other agents (its \"other agents can use it\" setting is "
                               "off). Pick one from the list in this tool's description.")
    return spec.id, spec, None


#: Outside agents a helper or standalone session can run on: the supported external
#: harnesses (`runtime/harnesses/`; the general ACP engine's are added below).
#: A saved Agent of the same name wins.
OUTSIDE_HELPERS = {
    "codex": (("codex", "codex cli", "codex-harness"), "codex-harness/default"),
    "claude-code": (("claude-code", "claude code", "claude_code", "claude", "claude-code-harness"), "claude-code-harness/default"),
    "antigravity": (("antigravity", "agy", "antigravity cli", "antigravity-harness"), "antigravity-harness/default"),
    "cursor": (("cursor", "cursor-agent", "cursor agent", "cursor cli", "cursor-harness"), "cursor-harness/default"),
    "gemini-cli": (("gemini-cli", "gemini cli", "gemini_cli", "gemini", "gemini-cli-harness"), "gemini-cli-harness/default"),
    "deepseek-harness": (("deepseek-harness", "deepseek harness", "deepseek_harness", "dsh"), "deepseek-harness/default"),
    "hermes": (("hermes", "hermes cli", "hermes-harness"), "hermes-harness/default"),
}
OUTSIDE_LABELS = {
    "codex": "Codex",
    "claude-code": "Claude Code",
    "antigravity": "Antigravity",
    "cursor": "Cursor",
    "gemini-cli": "Gemini CLI",
    "deepseek-harness": "DeepSeek Harness",
    "hermes": "Hermes",
}
OUTSIDE_ABOUT = {
    "codex": ("OpenAI Codex CLI on this computer with the person's sign-in: runs a "
              "self-contained task or standalone session in the target folder"),
    "claude-code": ("Anthropic Claude Code CLI on this computer with the person's sign-in: "
                    "runs a self-contained task or standalone session with its own tools"),
    "antigravity": ("Google Antigravity's own agent, run as the agy CLI on this computer with the "
                    "person's own sign-in: works in the target folder with its own tools"),
    "cursor": ("Cursor's cursor-agent CLI on this computer with the person's sign-in: "
               "runs a self-contained task or standalone session in the target folder"),
    "gemini-cli": ("Google Gemini CLI on this computer with the person's sign-in or key: "
                   "runs a self-contained task or standalone session in the target folder"),
    "deepseek-harness": ("DeepSeek Harness CLI on this computer: runs a self-contained task "
                         "or standalone session in the target folder"),
    "hermes": ("Hermes CLI on this computer: runs a self-contained task or standalone session "
               "in the target folder"),
}
#: Antigravity's install script is for a POSIX shell.
_ANTIGRAVITY_INSTALL = ("from https://antigravity.google" if sys.platform == "win32"
                        else "with `curl -fsSL https://antigravity.google/cli/install.sh | bash`")
OUTSIDE_INSTALL_HINT = {
    "codex": "Install OpenAI Codex CLI (`codex`) and sign in once before delegating to it.",
    "claude-code": "Install Claude Code (`claude`) and sign in once before delegating to it.",
    "antigravity": (f"Install Antigravity's `agy` CLI {_ANTIGRAVITY_INSTALL} "
                    "and run `agy` once to sign in."),
    "cursor": "Install Cursor's `cursor-agent` CLI and sign in once before delegating to it.",
    "gemini-cli": "Install Gemini CLI (`gemini`) and sign in once before delegating to it.",
    "deepseek-harness": "Install `deepseek-harness` and configure it before delegating to it.",
    "hermes": "Install `hermes` CLI and configure a provider before delegating to it.",
}
for _agent in _ACP_AGENTS.values():
    OUTSIDE_HELPERS[_agent.id] = ((_agent.id, *_agent.aliases, _agent.provider), f"{_agent.provider}/default")
    OUTSIDE_LABELS[_agent.id] = _agent.label
    OUTSIDE_ABOUT[_agent.id] = (f"{_agent.label} on this computer with the person's own setup: runs a "
                                "self-contained task or standalone session in the target folder")
    OUTSIDE_INSTALL_HINT[_agent.id] = _agent.install


def _added_agents() -> dict:
    """The ACP agents the person added, as the config has them now, by harness id."""
    try:
        from openprogram.runtime.harnesses.acp.agents import custom_agents
        return custom_agents()
    except Exception:  # noqa: BLE001 - an unreadable config offers none
        _log.debug("added ACP agents not read", exc_info=True)
        return {}


def _outside_installed(name: str, *, quick: bool = False) -> bool:
    if name == "antigravity":
        from openprogram.runtime.harnesses.antigravity import agy
        return agy.installed(quick=quick)
    if name == "codex":
        from openprogram.runtime.harnesses.codex import client
        return client.binary_path() is not None
    if name == "claude-code":
        from openprogram.runtime.harnesses.claude_code import client
        return client.binary_path() is not None
    if name == "cursor":
        from openprogram.runtime.harnesses.cursor import client
        return client.binary_path() is not None
    if name == "gemini-cli":
        from openprogram.runtime.harnesses.gemini_cli import client
        return client.binary_path() is not None
    if name == "deepseek-harness":
        from openprogram.runtime.harnesses.deepseek import client
        return client.binary_path() is not None
    if name == "hermes":
        from openprogram.runtime.harnesses.hermes import client
        return client.binary_path() is not None
    if name in _ACP_AGENTS:
        from openprogram.runtime.harnesses.acp import client
        return client.binary_path(_ACP_AGENTS[name]) is not None
    added = _added_agents().get(name)
    if added is not None:
        from openprogram.runtime.harnesses.acp import client
        return client.binary_path(added) is not None
    return False


def outside_helper(ref: str) -> str | None:
    """The harness model a helper named ``ref`` runs on when ``ref`` names an outside agent
    and no saved Agent; an ``[agent error]`` when that agent is not installed; else None."""
    folded = " ".join((ref or "").split()).casefold()
    match = next((name for name, (names, _) in OUTSIDE_HELPERS.items() if folded in names), None)
    added = None
    if match is None:
        from openprogram.runtime.harnesses.acp.agents import CUSTOM_PREFIX, named, sync
        sync()
        added = named(ref)
        if added is None or not added.id.startswith(CUSTOM_PREFIX):
            return None
        match = added.id
    try:
        from openprogram.runtime.agent_registry import delegation
        if delegation.find(ref):
            return None
    except Exception:  # noqa: BLE001 - no registry: the outside agent is meant
        _log.debug("saved Agents not read for %r", ref, exc_info=True)
    label = added.label if added else OUTSIDE_LABELS.get(match, match)
    from openprogram.runtime.harnesses import machine as machines
    try:
        machine = _project_machine()
        if machine is not None:
            machines.binary(machine, match, label)  # says what is missing there
            return f"{added.provider}/default" if added else OUTSIDE_HELPERS[match][1]
    except machines.MachineAgentError as exc:
        return f"[agent error] {exc} Until then, pick another agent or do the work yourself."
    if not _outside_installed(match):
        hint = (f"Its command `{added.command}` was not found; it is set in Settings, Third-Party Clients." if added
                else OUTSIDE_INSTALL_HINT.get(match, f"Install {label} first."))
        return (f"[agent error] {label} is not installed on this computer. {hint} "
                "Until then, pick another agent or do the work yourself.")
    return f"{added.provider}/default" if added else OUTSIDE_HELPERS[match][1]


def _project_machine() -> Any:
    """The WSL distribution or SSH host of the calling conversation's project, where an outside
    helper runs; None for this computer."""
    from openprogram.runtime.execution.run_control.binding import _current_session_id
    from openprogram.runtime.harnesses.machine import of_session
    from openprogram.state.store import _store
    session_id = _current_session_id.get(None) or getattr(_store.get(), "session_id", None)
    return of_session(session_id) if session_id else None


def outside_roster() -> list[tuple[str, str, str]]:
    """``(id, name, description)`` of the outside agents installed where the conversation's project
    is, for the roster. Another machine is not asked: what was found there before is listed."""
    from openprogram.runtime.harnesses.machine import MachineAgentError, listed_there
    try:
        machine = _project_machine()
    except MachineAgentError:
        return []
    if machine is not None:
        there = f"on {machine.name}, where the project is"
        agents = [(name, OUTSIDE_LABELS.get(name, name), OUTSIDE_ABOUT[name].replace("on this computer", there))
                  for name in OUTSIDE_HELPERS]
        agents += [(agent.id, agent.label, f"{agent.label}, an ACP agent the person added, {there}: runs a self-contained "
                                           "task or standalone session in the target folder")
                   for agent in _added_agents().values()]
        return [row for row in agents if listed_there(machine, row[0])]
    rows = []
    for name in OUTSIDE_HELPERS:
        try:
            if _outside_installed(name, quick=True):
                rows.append((name, OUTSIDE_LABELS.get(name, name), OUTSIDE_ABOUT[name]))
        except Exception:  # noqa: BLE001 - left off the roster
            _log.debug("outside agent %s not checked", name, exc_info=True)
    for agent in _added_agents().values():
        if _outside_installed(agent.id, quick=True):
            rows.append((agent.id, agent.label,
                         f"{agent.label}, an ACP agent the person added on this computer: runs a self-contained "
                         "task or standalone session in the target folder"))
    return rows


def _create_standalone_session(
    *,
    parent_sid: str,
    chosen_agent: str,
    title: str,
    working_dir: str,
    outside_model: str | None,
    helper_model: str | None = None,
    spec: Any = None,
) -> tuple[str | None, str | None]:
    """Create a standalone managed session on ``parent_sid``'s store, returning
    ``(new_session_id, error_text)``."""
    import copy
    import os
    import uuid as _uuid
    from openprogram.host import sandbox as _sandbox
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.harnesses import HARNESS_IDS, is_harness_provider, split_ref
    from openprogram.runtime.permissions.delegation import _rules_dict, intersect
    from openprogram.state.store.session.branch_config import BranchConfigConflict, config_for_branch

    db = default_db()
    parent_row = db.get_session(parent_sid) or {}
    try:
        parent_cfg = config_for_branch(parent_row, parent_row.get("active_branch_id"))
    except BranchConfigConflict:
        parent_cfg = dict(parent_row)

    session_fields: dict = {}
    if parent_row.get("private"):
        # It is private as the conversation it comes from, and ends with it.
        session_fields.update(private=True, private_of=parent_sid, _user_titled=True)

    if working_dir:
        base_cwd: str | None = None
        try:
            from openprogram.state.worktree.context import current_worktree_path
            base_cwd = current_worktree_path()
        except Exception:
            base_cwd = None
        if not base_cwd:
            base_cwd = parent_row.get("work_dir")
        if not base_cwd and parent_row.get("project_id"):
            try:
                from openprogram.state.store.project import project_store as _projects
                proj = _projects.get_project(parent_row["project_id"])
                if proj is not None and proj.path:
                    base_cwd = proj.path
            except Exception:
                base_cwd = None
        base_cwd = base_cwd or os.getcwd()

        raw_target = os.path.abspath(os.path.expanduser(working_dir))
        resolved = os.path.realpath(raw_target)
        parent_sb = (
            parent_cfg.get("sandbox_enabled")
            if parent_cfg.get("sandbox_enabled") is not None
            else parent_row.get("sandbox_enabled")
        )
        with _sandbox.turn_policy(session_enabled=parent_sb):
            read_violation = _sandbox.validate_read_path(raw_target) or _sandbox.validate_read_path(resolved)
            if read_violation:
                return (
                    None,
                    f"[agent error] working_dir {working_dir!r} is denied by sandbox read policy: {read_violation}",
                )
            write_violation = _sandbox.validate_write_path(resolved, cwd=base_cwd)
            if write_violation:
                return (
                    None,
                    f"[agent error] working_dir {working_dir!r} is denied by sandbox write policy: {write_violation}",
                )
        if not os.path.isdir(resolved):
            return None, f"[agent error] working_dir {working_dir!r} does not exist or is not a directory."
        session_fields["work_dir"] = resolved
    else:
        if parent_row.get("work_dir"):
            session_fields["work_dir"] = parent_row["work_dir"]
        if parent_row.get("project_id"):
            session_fields["project_id"] = parent_row["project_id"]

    parent_perm_mode = (
        (parent_cfg.get("permission_state") or {}).get("mode")
        or parent_cfg.get("permission_mode")
    )
    if not parent_perm_mode:
        try:
            from openprogram.runtime.agent.turns.request import get_turn_request
            from openprogram.runtime.permissions.approvals.lifecycle import current_permission_request
            live_req = get_turn_request()
            if live_req is not None and getattr(live_req, "session_id", None) == parent_sid:
                parent_perm_mode = getattr(current_permission_request(live_req), "permission_mode", None)
        except Exception:
            parent_perm_mode = None
    parent_perm_rules = parent_cfg.get("permission_rules")
    parent_dirs = [str(p) for p in (parent_row.get("additional_working_dirs") or ()) if str(p)]
    parent_sandbox = parent_cfg.get("sandbox_enabled")
    own_perms = dict(getattr(spec, "permissions", None) or {})
    if own_perms:
        narrowed = intersect(
            {
                "permission_mode": parent_perm_mode,
                "permission_rules": parent_perm_rules,
                "additional_working_dirs": parent_dirs,
                "sandbox_enabled": parent_sandbox,
            },
            own_perms,
        )
    else:
        narrowed = {
            "permission_mode": parent_perm_mode,
            "permission_rules": _rules_dict(parent_perm_rules) if parent_perm_rules is not None else None,
            "additional_working_dirs": parent_dirs,
            "sandbox_enabled": parent_sandbox,
        }
    if narrowed["permission_mode"]:
        session_fields["permission_mode"] = narrowed["permission_mode"]
    if narrowed["permission_rules"] is not None and (
        parent_perm_rules is not None or any(k in own_perms for k in ("allow", "deny", "ask"))
    ):
        session_fields["permission_rules"] = copy.deepcopy(narrowed["permission_rules"])
    if isinstance(narrowed["sandbox_enabled"], bool):
        session_fields["sandbox_enabled"] = narrowed["sandbox_enabled"]
    if narrowed["additional_working_dirs"] or ("additional_directories" in own_perms and parent_dirs):
        session_fields["additional_working_dirs"] = list(narrowed["additional_working_dirs"])

    new_sid = f"local_{_uuid.uuid4()}"
    db.create_session(
        new_sid,
        chosen_agent,
        title=title or "New session",
        source="web",
        **session_fields,
    )

    values: dict = {}
    if outside_model:
        provider, _ = split_ref(outside_model)
        if provider:
            values["provider_override"] = provider
            if HARNESS_IDS.get(provider):
                values["harness"] = HARNESS_IDS[provider]
    else:
        if helper_model:
            h_prov, h_mod = split_ref(helper_model)
            if h_prov:
                values["provider_override"] = h_prov
                values["model_override"] = h_mod or None
                if HARNESS_IDS.get(h_prov):
                    values["harness"] = HARNESS_IDS[h_prov]
            else:
                if parent_cfg.get("provider_override") and not is_harness_provider(parent_cfg.get("provider_override")):
                    values["provider_override"] = parent_cfg["provider_override"]
                values["model_override"] = helper_model
        else:
            if parent_cfg.get("provider_override"):
                values["provider_override"] = parent_cfg["provider_override"]
            if parent_cfg.get("model_override"):
                values["model_override"] = parent_cfg["model_override"]
            if parent_cfg.get("harness") and is_harness_provider(parent_cfg.get("provider_override")):
                values["harness"] = parent_cfg["harness"]
        if parent_cfg.get("thinking_effort"):
            values["thinking_effort"] = parent_cfg["thinking_effort"]

    if narrowed["permission_mode"]:
        values["permission_mode"] = narrowed["permission_mode"]
    if narrowed["permission_rules"] is not None and (
        parent_perm_rules is not None or any(k in own_perms for k in ("allow", "deny", "ask"))
    ):
        values["permission_rules"] = narrowed["permission_rules"]
    if isinstance(narrowed["sandbox_enabled"], bool):
        values["sandbox_enabled"] = narrowed["sandbox_enabled"]
    if parent_cfg.get("knowledge") is not None:
        values["knowledge"] = list(parent_cfg["knowledge"])
    if values:
        db.update_branch_config(new_sid, None, values)
    return new_sid, None


def _agent_impl(
    prompt: str,
    description: str = "",
    agent_id: str = "",
    start_from: str = "fresh",
    run_in_background: bool = False,
    to: str = "",
    archive_when_done: bool = False,
    isolation: str = "",
    agent: str = "",
    budget: dict[str, Any] | None = None,
    node_id: str = "",
    new_session: bool = False,
    working_dir: str = "",
    preset: str = "",
) -> str:
    """Implementation body. Pulled out of the @function-wrapped binding
    so unit tests can drive it directly with their own ContextVars
    instead of going through the AgentTool execute path.
    """
    if (to or "").strip():
        # agent(to=…) moved into send_message, which also reaches Agents by
        # name; old transcripts keep their stored results.
        return ("[agent error] agent() only starts NEW agents. To give work to an "
                f"agent that already exists, call send_message(to={to.strip()!r}, "
                "message=…); its reply comes back to you automatically.")
    if (working_dir or "").strip() and not new_session:
        return "[agent error] working_dir requires new_session=true (creates a standalone session in that folder)."
    isolation = (isolation or "").strip().lower()
    if isolation and isolation not in ("worktree", "none"):
        return (f"[agent error] unknown isolation {isolation!r} — use 'worktree' "
                "(the agent works in its own git worktree), 'none' (it shares this "
                "folder) or leave it empty for the default.")
    sid, aid, parent_agent = _resolve_parent()
    if not sid or not aid:
        return (
            "[agent error] no active parent turn — agent() must be called "
            "from inside an assistant turn (the dispatcher sets the "
            "session + turn ContextVars on entry)."
        )
    from openprogram.runtime.permissions.authority import authority_from_message
    caller_authority = authority_from_message(sid, aid)
    requested_preset_raw = (preset or "").strip()
    requested_ref = (agent or agent_id).strip()
    active_preset = None
    preset_profile_snapshot: dict[str, Any] | None = None
    outside: str | None = None
    if requested_preset_raw:
        from openprogram.runtime.agent_registry.builtin_agents import (
            SPECIALIST_PRESET_IDS,
            specialist_preset,
            specialist_preset_profile,
            specialist_preset_spec,
        )
        from openprogram.runtime.agent_registry import delegation as _delegation

        active_preset = specialist_preset(requested_preset_raw)
        if active_preset is None:
            available = ", ".join(SPECIALIST_PRESET_IDS)
            return (
                f"[agent error] unknown preset {requested_preset_raw!r} — "
                f"available built-in presets: {available}."
            )
        if requested_ref and requested_ref.casefold() not in (
            active_preset.id.casefold(),
            active_preset.name.casefold(),
        ):
            return (
                f"[agent error] preset={requested_preset_raw!r} cannot be combined "
                f"with a different agent={requested_ref!r}."
            )
        chosen_agent = active_preset.id
        saved_spec = None
        try:
            from openprogram.runtime.agent_registry import manager as _agent_manager
            saved_spec = _agent_manager.get(active_preset.id)
        except Exception:
            _log.debug("saved Agent lookup failed for preset %s", active_preset.id, exc_info=True)
        own = parent_agent or "main"
        if saved_spec is not None and saved_spec.id != own and not _delegation.delegation_enabled(saved_spec):
            return (
                f"[agent error] Agent {saved_spec.name or saved_spec.id!r} is not offered "
                "to other agents (its \"other agents can use it\" setting is "
                "off). Pick one from the list in this tool's description."
            )
        if saved_spec is not None and not _delegation.writes_files(saved_spec):
            spec = saved_spec
            preset_profile_snapshot = None
        else:
            spec = specialist_preset_spec(active_preset)
            preset_profile_snapshot = specialist_preset_profile(active_preset)
        try:
            from openprogram.runtime.agent_registry.delegation import delegate_model
            helper_model = delegate_model(spec, caller_agent=parent_agent or "main")  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001 - the caller's model serves
            _log.debug("delegate model not resolved for %s", chosen_agent, exc_info=True)
            helper_model = None
    else:
        outside = outside_helper(requested_ref)
        if outside is not None:
            if outside.startswith("[agent error]"):
                return outside
            # Outside harnesses run as a general assistant agent rather than copying
            # a session-manager persona onto the worker session.
            base_agent = "main" if (parent_agent == "session-manager" or new_session) else (parent_agent or "main")
            chosen_agent, spec, helper_model = base_agent, None, outside
        else:
            if new_session and not requested_ref and parent_agent == "session-manager":
                chosen_agent, spec, agent_error = _resolve_agent("main", parent_agent)
            else:
                chosen_agent, spec, agent_error = _resolve_agent(requested_ref, parent_agent)
            if agent_error and "no saved Agent is named" in agent_error:
                from openprogram.runtime.agent_registry.builtin_agents import (
                    specialist_preset,
                    specialist_preset_profile,
                    specialist_preset_spec,
                )
                fallback_preset = specialist_preset(requested_ref)
                if fallback_preset is not None:
                    active_preset = fallback_preset
                    chosen_agent = fallback_preset.id
                    spec = specialist_preset_spec(fallback_preset)
                    preset_profile_snapshot = specialist_preset_profile(fallback_preset)
                    agent_error = None
            if agent_error:
                return agent_error
            if active_preset is None and requested_ref:
                from openprogram.runtime.agent_registry import delegation as _delegation
                from openprogram.runtime.agent_registry.builtin_agents import (
                    specialist_preset,
                    specialist_preset_profile,
                    specialist_preset_spec,
                )
                matched_preset = specialist_preset(chosen_agent)
                if matched_preset is not None:
                    if spec is None:
                        active_preset = matched_preset
                        spec = specialist_preset_spec(matched_preset)
                        preset_profile_snapshot = specialist_preset_profile(matched_preset)
                    elif not _delegation.writes_files(spec):
                        active_preset = matched_preset
            # A specialist runs on its own model (Explorer on the utility tier); the
            # helper's conversation is the caller's, whose model would win otherwise.
            try:
                from openprogram.runtime.agent_registry.delegation import delegate_model
                helper_model = delegate_model(spec, caller_agent=parent_agent or "main")  # type: ignore[arg-type]
            except Exception:  # noqa: BLE001 - the caller's model serves
                _log.debug("delegate model not resolved for %s", chosen_agent, exc_info=True)
                helper_model = None

    # The agent's name as people and the model read it. Identifiers made
    # from it (a worktree's ref and folder) are slugged where they are made.
    label = agent_name(description)

    # Generation guard — counts agents CREATED by this chain, and only
    # that: reading a worker's result travels on the message counter, so
    # an agent that collects a batch of replies can create the next
    # batch. A fresh helper at the limit has no agent tool at all; a
    # forked one keeps it for the shared cache and is refused here.
    from openprogram.runtime.jobs.chain_budgets import (
        current_chain_ancestors,
        current_chain_generations,
        current_chain_messages,
        max_messages,
        set_chain_ancestors,
        set_chain_generations,
        set_chain_messages,
    )
    generations = current_chain_generations()
    messages = current_chain_messages()
    spawn_limit = max_spawn_depth()
    if spawn_limit and generations >= spawn_limit:
        raise refusal.agent_budget("agent", "generations", spawn_limit,
                                   "do the work yourself with your own tools instead of delegating again")

    # The older message budget, when someone set it.
    message_limit = max_messages()
    if message_limit and messages >= message_limit:
        raise refusal.agent_budget("agent", "messages", message_limit,
                                   "finish the work here instead of spawning another agent")

    # Spend per delegation tree (delegation_watch): no new helper from a
    # turn whose helpers have used the allowance.
    try:
        from openprogram.runtime.jobs import delegation_watch
        spent = delegation_watch.spawn_refusal(sid, aid)
    except Exception:
        _log.debug("delegation spend not checked", exc_info=True)
        spent = None
    if spent is not None:
        raise refusal.agent_budget("agent", "dollars", spent[1],
                                   "finish the work here with what the helpers already returned")

    from openprogram.runtime.jobs.subagent_envelope import (
        SubagentBudgetEnvelope,
        SubagentEnvelopeTracker,
        bind_subagent_envelope,
        current_subagent_envelope,
        narrow_envelope,
        register_envelope_tracker,
    )

    try:
        child_env = SubagentBudgetEnvelope.from_dict(budget) if budget is not None else None
    except ValueError as exc:
        return f"[agent error] invalid budget: {exc}"
    if active_preset is not None:
        from openprogram.runtime.agent_registry.builtin_agents import (
            specialist_preset_envelope,
        )
        child_env = narrow_envelope(specialist_preset_envelope(active_preset), child_env)
    parent_tracker = current_subagent_envelope()
    if parent_tracker is None:
        try:
            from openprogram.runtime.execution.run_control import get_current_execution_id
            from openprogram.state.subagent_envelope import get_envelope_tracker

            parent_exec_id = get_current_execution_id()
            if parent_exec_id:
                parent_tracker = get_envelope_tracker(str(parent_exec_id))
        except Exception:
            parent_tracker = None
    eff_env = narrow_envelope(parent_tracker.envelope if parent_tracker is not None else None, child_env)

    from openprogram.runtime.events import emit_safe, get_event_bus, make_event

    start_ev = make_event(
        "subagent.start",
        "agent",
        {
            "agent": chosen_agent,
            "description": description,
            "budget": eff_env.to_dict() if eff_env is not None else None,
        },
    )
    gate_outcome = get_event_bus().emit_gate(start_ev)
    if not gate_outcome.allowed:
        return f"[agent error] denied by hook: {'; '.join(gate_outcome.reasons)}"

    # Fan-out guard — the counters above bound the chain downward and
    # along, this bounds siblings within one turn (see
    # MAX_SPAWN_FANOUT). Claimed after the checks so a refused spawn
    # never spends a slot.
    used = claim_fanout_slot(sid, aid)
    if used is not None:
        raise refusal.agent_budget("agent", "agents", max_spawn_fanout(),
                                   "give the rest of the work to one of them with send_message "
                                   "(see list_agents), or do it here")

    # Launch subagent on a paired remote mesh computer when ``node_id`` is given.
    target_node = str(node_id or "").strip()
    if target_node:
        from openprogram.host.backend.mesh import get_mesh_subagent_runner
        from openprogram.runtime.execution.projections.public import project_id_for_session
        from openprogram.state.authority import LOCAL_OWNER_SPEAKER, SCOPED_SPEAKER_KINDS
        from openprogram.state.paths import get_state_dir
        from openprogram.state.safeguards.taint_ledger import _DEFAULT_LEDGER, get_taint_ledger

        if not isinstance(caller_authority, dict) or not caller_authority:
            release_fanout_slot(sid, aid)
            return f"[agent error] owner authority is required to delegate subagent to remote node {target_node!r}"
        req_tier = str(caller_authority.get("authority_tier") or "").strip().lower()
        req_kind = str(caller_authority.get("speaker_kind") or "").strip().lower()
        req_spid = str(caller_authority.get("speaker_id") or "").strip()
        if (
            req_tier != "owner"
            or req_kind in SCOPED_SPEAKER_KINDS
            or (req_spid and req_spid != LOCAL_OWNER_SPEAKER)
        ):
            release_fanout_slot(sid, aid)
            return f"[agent error] non-owner turn cannot delegate subagent to remote node {target_node!r}"
        if eff_env is not None and eff_env.max_cost_usd is not None and float(eff_env.max_cost_usd) <= 0.0:
            release_fanout_slot(sid, aid)
            return f"[agent error] subagent budget exhausted before remote delegation to {target_node!r}"
        if _DEFAULT_LEDGER is not None or (get_state_dir() / "security" / "taint_ledger.sqlite").exists():
            trec = get_taint_ledger().get_session(sid)
            if trec is not None and trec.tier in {"suspicious_injection", "untrusted_external"}:
                release_fanout_slot(sid, aid)
                return f"[agent error] session taint {trec.tier!r} blocks remote node delegation to {target_node!r}"

        runner = get_mesh_subagent_runner()
        if runner is None:
            release_fanout_slot(sid, aid)
            return f"[agent error] mesh subagent runner is unavailable for remote node {target_node!r}"
        import inspect as _inspect
        import time as _time
        import uuid as _mesh_uuid

        remote_sid = f"sub_{sid}_{_mesh_uuid.uuid4().hex[:8]}"
        active_project_id = project_id_for_session(sid) or "default"
        eff_timeout = (
            max(5.0, float(eff_env.max_wall_seconds))
            if eff_env is not None and eff_env.max_wall_seconds is not None
            else 300.0
        )
        last_delta_t = 0.0

        def _on_remote_frame(frame: dict[str, Any]) -> None:
            nonlocal last_delta_t
            now_m = _time.monotonic()
            ftype = str(frame.get("frame_type") or frame.get("type") or frame.get("kind") or "delta")
            is_final = bool(frame.get("final", False) or ftype in {"done", "error"})
            if (now_m - last_delta_t) < 1.0 and not is_final:
                return
            last_delta_t = now_m
            emit_safe(
                "subagent.remote.delta",
                "agent",
                {
                    "node_id": target_node,
                    "session_id": remote_sid,
                    "kind": ftype,
                    "final": is_final,
                },
            )

        try:
            sig = _inspect.signature(runner)
            params_sig = sig.parameters
            accepts_kw = any(
                p.kind == _inspect.Parameter.VAR_KEYWORD for p in params_sig.values()
            )
            extra_kw: dict[str, Any] = {}
            if accepts_kw or "timeout_s" in params_sig:
                extra_kw["timeout_s"] = eff_timeout
            if accepts_kw or "on_frame" in params_sig:
                extra_kw["on_frame"] = _on_remote_frame
            remote_res = runner(
                target_node,
                prompt,
                remote_sid,
                active_project_id,
                chosen_agent or label or "worker",
                **extra_kw,
            )
            set_chain_generations(generations + 1)
            set_chain_messages(messages + 1)
            reply_text = str(remote_res.get("reply_text") or "").strip() or "(remote subagent returned no text)"
            return f"[remote agent node={target_node} session={remote_sid}]\n\n{reply_text}"
        except Exception as exc:  # noqa: BLE001
            release_fanout_slot(sid, aid)
            return f"[agent error] remote node {target_node!r} delegation failed: {type(exc).__name__}: {exc}"

    # Resolve the start point: fresh (default), fork, or a node address.
    mode = (start_from or "").strip() or "fresh"
    mode = _START_ALIASES.get(mode.lower(), mode)
    note = ""
    run_session = sid
    branch_from: str | None = None
    if new_session:
        if mode.lower() != "fresh":
            release_fanout_slot(sid, aid)
            return "[agent error] new_session=true starts a standalone session cleanly; leave start_from='fresh'."
        title = label or " ".join((prompt or "").split())[:60] or "New session"
        created_sid, create_error = _create_standalone_session(
            parent_sid=sid,
            chosen_agent=chosen_agent,
            title=title,
            working_dir=(working_dir or "").strip(),
            outside_model=outside,
            helper_model=helper_model,
            spec=spec,
        )
        if create_error or not created_sid:
            release_fanout_slot(sid, aid)
            return create_error or "[agent error] failed to create standalone session."
        run_session = created_sid
        branch_from = None
        context_mode = "clean"
    elif mode.lower() in ("fresh", "fork"):
        mode = mode.lower()
        if mode == "fork" and chosen_agent != (parent_agent or "main"):
            # A fork shares the caller's cached prompt only when the bytes
            # match, and another Agent's prompt and tools differ.
            mode = "fresh"
            note = ("[agent note] start_from='fork' needs your own Agent; this agent "
                    "started fresh and saw only your prompt.")
        branch_from = aid if mode == "fork" else None
        context_mode = "inherit" if mode == "fork" else "clean"
    elif ":" in mode:
        fork_sid, _, fork_msg = mode.partition(":")
        fork_sid = fork_sid.strip()
        fork_msg = fork_msg.strip()
        if not fork_sid or not fork_msg:
            release_fanout_slot(sid, aid)
            return (
                f"[agent error] start_from {start_from!r} — a node address needs "
                "both parts: 'SID:MSG_ID'."
            )
        from openprogram.runtime.context.session_database import default_db
        store = default_db()
        if store.get_session(fork_sid) is None:
            release_fanout_slot(sid, aid)
            return (
                f"[agent error] start_from {start_from!r} — session "
                f"{fork_sid!r} not found (see list_agents)."
            )
        if not store.message_exists(fork_sid, fork_msg):
            release_fanout_slot(sid, aid)
            return (
                f"[agent error] start_from {start_from!r} — message "
                f"{fork_msg!r} not found in session {fork_sid!r}."
            )
        run_session = fork_sid
        branch_from = fork_msg
        context_mode = "inherit"  # fork = inherit the chain up to the node
    else:
        release_fanout_slot(sid, aid)
        return (
            f"[agent error] unknown start_from {start_from!r} — use 'fresh' "
            "(default, only your prompt), 'fork' (a copy of this "
            "conversation) or 'SID:MSG_ID' (fork off that exact node)."
        )

    chain_ancestors = (
        [*current_chain_ancestors(), sid]
        if run_session != sid
        else [*current_chain_ancestors()]
    )

    # Isolation: the call's own value, else the Agent's, else the default
    # rule (a background helper that edits files gets its own worktree).
    from openprogram.runtime.agent_registry.delegation import isolation_for
    wanted, by_default = isolation_for(
        spec, requested=isolation, background=bool(run_in_background),  # type: ignore[arg-type]
    )
    worktree = None
    isolated_job_id = None
    if wanted == "worktree" and run_session != sid:
        if not by_default:
            release_fanout_slot(sid, aid)
            return ("[agent error] isolation='worktree' runs a sub-agent of this "
                    "conversation; it cannot fork into another session.")
        wanted = ""
    if wanted == "worktree":
        from openprogram.runtime.jobs.types import mint_job_id as _mint_job_id
        isolated_job_id = _mint_job_id()
        worktree, worktree_error = _isolated_worktree(sid, label, isolated_job_id)
        if worktree_error:
            if not by_default:
                release_fanout_slot(sid, aid)
                return worktree_error
            # Not a git repository: the default rule shares the folder.
            isolated_job_id = None

    def _drop_worktree() -> None:
        if worktree is None:
            return
        try:
            from openprogram.state.worktree.manager import get_manager as _wt_manager
            # The spawn failed, so no helper writes there.
            _wt_manager().discard_worktree(worktree.id, force=True, owner_done=True)
        except Exception:
            _log.debug("isolated worktree not removed after a failed spawn", exc_info=True)

    if run_in_background:
        # Background path: submit and return the execution id. The runner is
        # responsible for state transitions and attach card updates.
        try:
            from openprogram.runtime.conversation.peer_agents.sub_agent_run import (
                run_agent_turn_async,
                write_attach_placeholder_for_spawn,
            )
            from openprogram.runtime.jobs.types import mint_job_id
            from openprogram.runtime.agent.scopes.state import current_tool_call_id
            import uuid as _uuid

            job_id = isolated_job_id or mint_job_id()
            attach_id = _uuid.uuid4().hex[:12]
            tool_call_id = current_tool_call_id() or None

            # Admission owns the first external side effect. Persist the
            # placeholder, including its durable job id, before the runner is
            # allowed to dispatch the job; the transcript publishes the card.
            def _on_accepted(job) -> None:
                written_id = write_attach_placeholder_for_spawn(
                    session_id=sid,
                    caller_msg_id=aid,
                    label=label or None,
                    prompt=prompt,
                    chosen_agent=chosen_agent,
                    node_id=attach_id,
                    job_id=job.id,
                    target_session_id=run_session,
                    tool_call_id=tool_call_id,
                )
                if written_id != attach_id:
                    raise RuntimeError("failed to persist agent attach placeholder")

            caller_ws = (
                str(caller_authority.get("workspace_id") or "").strip() or None
                if isinstance(caller_authority, dict)
                else None
            )
            caller_org = (
                str(caller_authority.get("org_id") or "").strip() or None
                if isinstance(caller_authority, dict)
                else None
            )
            bg_tracker: SubagentEnvelopeTracker | None = None
            if eff_env is not None or parent_tracker is not None:
                bg_tracker = SubagentEnvelopeTracker(
                    eff_env or SubagentBudgetEnvelope(),
                    execution_id=job_id,
                    parent=parent_tracker,
                    workspace_id=caller_ws,
                )
                register_envelope_tracker(job_id, bg_tracker)
            try:
                from openprogram.runtime.security.taint import inherit_session_taint
                from openprogram.state.safeguards.taint_ledger import get_taint_ledger

                should_inherit = True
                try:
                    should_inherit = bool(
                        get_taint_ledger().get_policy(org_id=caller_org, workspace_id=caller_ws).inherit_to_subagents
                    )
                except Exception:
                    should_inherit = True
                if should_inherit:
                    inherit_session_taint(sid, run_session, workspace_id=caller_ws, org_id=caller_org)
            except Exception:
                _log.debug("skipped subagent taint inheritance", exc_info=True)

            ret_job_id = run_agent_turn_async(
                session_id=run_session,
                prompt=prompt,
                agent_id=chosen_agent,
                branch_from=branch_from,
                label=label or None,
                subject=description or prompt[:60],
                description=description or prompt,
                context_mode=context_mode,
                # Anchor the spawned branch to THIS turn (a fresh start gets
                # its root's caller from this via the runner) and carry the
                # chain counts so the guards above trip in the child too.
                caller_msg_id=aid,
                # A fork or standalone session must return its reply to the caller's session.
                caller_session_id=sid if run_session != sid else None,
                chain_messages=messages + 1,
                # The child IS the new generation; the reply turn back
                # here is not, so it gets this turn's count.
                chain_generations=generations + 1,
                caller_chain_generations=generations,
                archive_when_done=archive_when_done,
                attach_pointer_id=attach_id,
                job_id=job_id,
                spawn_caller=aid,
                advance_head=bool(new_session),
                on_accepted=_on_accepted,
                authority=caller_authority,
                worktree_id=worktree.id if worktree is not None else None,
                # On the Job too, so a card rebuilt after a crash pairs
                # with this call (jobs/handoff.ensure_attach_placeholder).
                tool_call_id=tool_call_id,
                chain_ancestors=chain_ancestors or None,
                model_override=helper_model,
                **(
                    {"profile_snapshot": preset_profile_snapshot}
                    if preset_profile_snapshot is not None
                    else {}
                ),
            )
            if bg_tracker is not None and ret_job_id and str(ret_job_id) != str(job_id):
                bg_tracker.execution_id = str(ret_job_id)
                register_envelope_tracker(str(ret_job_id), bg_tracker)
            job_id = ret_job_id
            try:
                from openprogram.runtime.conversation.peer_agents.dispatch import hold_for_relay
                hold_for_relay(job_id)
            except Exception:
                _log.debug("relay hold for background agent %s skipped", job_id, exc_info=True)
        except Exception as e:  # noqa: BLE001
            if bg_tracker is not None:
                bg_tracker.mark_finished()
            _drop_worktree()
            _release_after_spawn_failure(sid, aid, e)
            return f"[agent error] {type(e).__name__}: {e}"
        where = (
            f"\nIt works in worktree {worktree.id} at {worktree.worktree_path} "
            f"(branch {worktree.branch_name}); review its diff and run the tests "
            "before merging it with worktree_merge."
            if worktree is not None else ""
        )
        session_note = f" session_id={run_session}" if new_session else ""
        return (
            f"[agent started in background] execution_id={job_id}{session_note}\n"
            "Its result comes back to you automatically as a notice; end your "
            "turn or keep working. read_conversation with this id shows its "
            f"progress.{where}" + (f"\n{note}" if note else "")
        )

    # Write the running card BEFORE the run: a synchronous spawn blocks
    # this tool call for as long as the sub-agent runs, so without the
    # placeholder the caller's turn shows nothing until it finishes. The
    # id is minted here and reused for the end write, so the card is
    # updated in place.
    import uuid as _uuid
    from openprogram.runtime.agent.scopes.state import current_tool_call_id
    _card_id = _uuid.uuid4().hex[:12]
    _tool_call_id = current_tool_call_id() or None
    accepted: dict[str, object] = {}
    try:
        from openprogram.runtime.conversation.peer_agents.sub_agent_run import (
            AgentTurnResult,
            run_agent_turn,
            write_attach_placeholder_for_spawn,
            write_attach_pointer_for_spawn,
        )

        def _on_accepted(job) -> None:
            accepted["job_id"] = job.id
            # The running card carries its job from its first write. If the
            # write fails the spawn still runs and the end write adds the row.
            write_attach_placeholder_for_spawn(
                session_id=sid,
                caller_msg_id=aid,
                label=label or None,
                prompt=prompt,
                chosen_agent=chosen_agent,
                node_id=_card_id,
                job_id=job.id,
                target_session_id=run_session,
                tool_call_id=_tool_call_id,
                delivery="tool_result",
            )

        # Bind both counts + 1 for the child turn (same-context
        # synchronous run), mirroring what the async runner does from
        # the Task's chain_messages / chain_generations.
        caller_ws = (
            str(caller_authority.get("workspace_id") or "").strip() or None
            if isinstance(caller_authority, dict)
            else None
        )
        sync_exec_id = isolated_job_id or _card_id
        sync_tracker: SubagentEnvelopeTracker | None = None
        if eff_env is not None or parent_tracker is not None:
            sync_tracker = SubagentEnvelopeTracker(
                eff_env or SubagentBudgetEnvelope(),
                execution_id=sync_exec_id,
                parent=parent_tracker,
                workspace_id=caller_ws,
            )
            register_envelope_tracker(sync_exec_id, sync_tracker)

        def _on_accepted_envelope(job) -> None:
            _on_accepted(job)
            if sync_tracker is not None and getattr(job, "id", None):
                sync_tracker.execution_id = str(job.id)
                register_envelope_tracker(str(job.id), sync_tracker)

        _chain_tokens = [
            set_chain_messages(messages + 1),
            set_chain_generations(generations + 1),
            set_chain_ancestors(chain_ancestors),
        ]
        try:
            caller_org = (
                str(caller_authority.get("org_id") or "").strip() or None
                if isinstance(caller_authority, dict)
                else None
            )
            try:
                from openprogram.runtime.security.taint import inherit_session_taint
                from openprogram.state.safeguards.taint_ledger import get_taint_ledger

                should_inherit = True
                try:
                    should_inherit = bool(
                        get_taint_ledger().get_policy(org_id=caller_org, workspace_id=caller_ws).inherit_to_subagents
                    )
                except Exception:
                    should_inherit = True
                if should_inherit:
                    inherit_session_taint(sid, run_session, workspace_id=caller_ws, org_id=caller_org)
            except Exception:
                _log.debug("skipped subagent taint inheritance", exc_info=True)
            with bind_subagent_envelope(sync_tracker):
                result = run_agent_turn(
                    session_id=run_session,
                    prompt=prompt,
                    agent_id=chosen_agent,
                    branch_from=branch_from,
                    label=label or None,
                    # fresh = new branch → its root's caller = the spawning
                    # node, so the DAG attaches the branch to this turn instead of
                    # forking it from ROOT (dag/overview.md §2.3).
                    spawn_caller=(
                        aid if branch_from is None or run_session != sid else None
                    ),
                    caller_msg_id=aid,
                    caller_session_id=sid if run_session != sid else None,
                    # The child turn runs as its own execution, which the
                    # context variables above do not reach: its Job carries
                    # the counts, as a background helper's does.
                    chain_messages=messages + 1,
                    chain_generations=generations + 1,
                    caller_chain_generations=generations,
                    advance_head=bool(new_session),  # standalone session advances its own head
                    authority=caller_authority,
                    on_accepted=_on_accepted_envelope,
                    attach_pointer_id=_card_id,
                    job_id=isolated_job_id,
                    worktree_id=worktree.id if worktree is not None else None,
                    tool_call_id=_tool_call_id,
                    chain_ancestors=chain_ancestors or None,
                    model_override=helper_model,
                    **(
                        {"profile_snapshot": preset_profile_snapshot}
                        if preset_profile_snapshot is not None
                        else {}
                    ),
                )
        finally:
            for _token in _chain_tokens:
                _token.var.reset(_token)
            if sync_tracker is not None:
                sync_tracker.mark_finished()
            if sync_tracker is not None or eff_env is not None:
                emit_safe(
                    "subagent.stop",
                    "agent",
                    {
                        "agent": chosen_agent,
                        "execution_id": str(accepted.get("job_id") or sync_exec_id),
                        "snapshot": sync_tracker.snapshot() if sync_tracker is not None else None,
                    },
                )
    except Exception as e:  # noqa: BLE001
        # The card is already on screen in "running" — close it out, or
        # it spins forever.
        write_attach_pointer_for_spawn(
            session_id=sid,
            caller_msg_id=aid,
            result=AgentTurnResult(failed=True, error=f"{type(e).__name__}: {e}"),
            label=label or None,
            prompt=prompt,
            chosen_agent=chosen_agent,
            node_id=_card_id,
            target_session_id=run_session,
            tool_call_id=_tool_call_id,
        )
        _drop_worktree()
        _release_after_spawn_failure(sid, aid, e)
        return f"[agent error] {type(e).__name__}: {e}"

    # Write an attach pointer node so the DAG paints a `function=attach`
    # square_outline on the caller's lane referencing the sub-branch tip.
    try:
        write_attach_pointer_for_spawn(
            session_id=sid,
            caller_msg_id=aid,
            result=result,
            label=label or None,
            prompt=prompt,
            chosen_agent=chosen_agent,
            node_id=_card_id,
            target_session_id=run_session,
            tool_call_id=_tool_call_id,
        )
    except Exception:
        # The result is returned regardless; only the attach pointer is missing.
        _log.warning("spawn attach pointer not written session=%s", sid, exc_info=True)

    # Spawn-branch meta, after the result is in hand: archive on
    # request. Best-effort — the result below flows back regardless.
    if result.head_id and archive_when_done:
        try:
            import time as _time
            from openprogram.runtime.context.session_database import default_db
            default_db().set_branch_meta(
                run_session, result.head_id,
                archived=True, archived_at=_time.time(),
            )
        except Exception:
            _log.debug("spawn branch archive stamp failed", exc_info=True)

    return _sync_result(
        result, run_session=run_session, job_id=str(accepted.get("job_id") or isolated_job_id or ""),
        label=label, chosen_agent=chosen_agent, worktree=worktree, note=note,
    )


def _sync_result(result, *, run_session: str, job_id: str, label: str,
                 chosen_agent: str, worktree, note: str = "") -> str:
    """The waited-for result in the one result shape (agent_result.render)."""
    from openprogram.runtime.jobs.agent_result import render
    from openprogram.runtime.jobs.types import Job, JobStatus
    job = None
    if job_id:
        try:
            from openprogram.runtime.jobs.store import load_job
            job = load_job(run_session, job_id)
        except Exception:
            job = None
    if job is None:
        job = Job(id=job_id or "?", parent_session_id=run_session, prompt="",
                  agent_id=chosen_agent, label=label or None)
    failed = bool(result.error and not result.final_text) or (result.failed and not result.final_text)
    if failed and job.status not in (JobStatus.CANCELLED, JobStatus.ERRORED):
        job.status = JobStatus.ERRORED
    elif not failed and job.status != JobStatus.COMPLETED:
        job.status = JobStatus.COMPLETED
    job.head_id = result.head_id or job.head_id
    reply = result.final_text or ""
    body = None
    if job.status == JobStatus.CANCELLED and not result.final_text:
        # Stopped, by the person or a limit: no result is coming, and what
        # it wrote stays on its branch (the same line a stopped background
        # helper's notice carries).
        body = f"(no reply) Its work so far: read_conversation(\"{job.id}\")."
    elif failed:
        reply = f"[agent error: head={job.head_id or '?'}] {result.error or 'the agent ended without a reply'}"
    elif result.error:
        reply = f"{reply}\n\n[agent warning] {result.error}"
    lines = [note] if note else []
    if worktree is not None:
        lines.append(_worktree_outcome(worktree))
    out = render(job, reply=reply or "(spawned agent returned no text)",
                 body=body, note="\n".join(lines))
    tail = f"[spawned agent branch={run_session}:{job.head_id or '?'}]"
    return f"{out}\n{tail}"


_PARAMETERS = {
    "type": "object",
    "properties": {
        "prompt": {"type": "string", "description": "Self-contained task brief."},
        "description": {"type": "string", "description": "Short name (addressable via send_message)."},
        "agent": {"type": "string", "description": "Saved Agent or external harness; empty = own Agent."},
        "start_from": {"type": "string", "description": "'fresh' (default), 'fork', or 'SID:MSG_ID'."},
        "run_in_background": {"type": "boolean", "description": "Return execution_id immediately."},
        "isolation": {"type": "string", "description": "'worktree', 'none', or empty."},
        "archive_when_done": {"type": "boolean", "description": "Archive on completion."},
        "budget": {
            "type": "object",
            "description": "max_cost_usd, max_tokens, max_turns, max_tool_calls, max_wall_seconds, allowed_tools, denied_tools, read_only.",
        },
        "node_id": {
            "type": "string",
            "description": "Remote mesh node_id.",
        },
        "new_session": {"type": "boolean", "description": "Create standalone session instead of sub-branch."},
        "working_dir": {"type": "string", "description": "Folder for standalone session (with new_session=true)."},
    },
    "required": ["prompt"],
}


def _describe() -> dict:
    """The description with the roster of Agents other agents may start."""
    from .prompt import roster_text
    try:
        from openprogram.runtime.agent_registry.delegation import roster
        saved = roster()
        names = {(name or agent_id).casefold() for agent_id, name, _ in saved}
        extra = [row for row in outside_roster() if row[1].casefold() not in names and row[0] not in names]
        return {"description": DESCRIPTION + roster_text(sorted(saved + extra, key=lambda row: row[0]))}
    except Exception:
        _log.debug("agent roster not rendered", exc_info=True)
        return {"description": DESCRIPTION}


@function(
    name="agent",
    description=DESCRIPTION,
    parameters=_PARAMETERS,
    toolset=["core"],
    describe=_describe,
    # Present while the chain may still create agents; a helper at the
    # depth limit has no agent tool (depth.delegation_budget_left).
    can_use=_delegation_budget_left,
)
def agent(
    prompt: str,
    description: str = "",
    agent: str = "",
    start_from: str = "fresh",
    run_in_background: bool = False,
    isolation: str = "",
    archive_when_done: bool = False,
    new_session: bool = False,
    working_dir: str = "",
    agent_id: str = "",
    to: str = "",
    budget: dict[str, Any] | None = None,
    node_id: str = "",
    preset: str = "",
) -> str | ToolReturn:
    """Start a new agent for a bounded task.

    ``run_in_background=False`` (default) blocks until it finishes and
    returns its result block; ``run_in_background=True`` returns an
    execution id at once and the result comes back as a notice.
    ``new_session=True`` creates a standalone session visible in the
    sidebar and ``list_agents(scope='all')``; ``working_dir`` picks its folder.
    ``preset`` selects a built-in read-only specialist ('explorer', 'verifier').
    ``agent_id`` is the older name of ``agent`` and is still accepted;
    ``to`` is refused with a pointer to send_message.
    """
    out = _agent_impl(
        prompt=prompt, description=description,
        agent=agent, agent_id=agent_id, start_from=start_from,
        run_in_background=run_in_background,
        to=to,
        archive_when_done=archive_when_done,
        isolation=isolation,
        budget=budget,
        node_id=node_id,
        new_session=new_session,
        working_dir=working_dir,
        preset=preset,
    )
    # A spawn that never started is a failed call, not a reply.
    if isinstance(out, str) and out.startswith("[agent error]"):
        return ToolReturn(text=out, is_error=True)
    return out
