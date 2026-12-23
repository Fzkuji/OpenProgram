"""The models another OpenProgram's agents are on: told to it, and followed here.

After yetone/magpie ``internal/agent/remote_picks.go`` (``SharedModels``,
``remotePickFor``, ``FollowRemotePicks``, ``connectFromRemote``,
``followRemote``, ``onPick``; MIT License, Copyright (c) yetone).

* This OpenProgram tells another that uses it, for each agent connected
  here, the model each of its model fields is on (:func:`shared_models`,
  ``GET /gateway/openprogram/agent-models``).
* Here, a field of a connected agent that is on a remote's pick, or was set
  from one, is recorded (``<agent>.<field>.remote`` in
  ``<state>/gateway/remote-picks.json``); while it still holds that value,
  a change on the remote is followed (:func:`follow`, every five minutes,
  ``remote_openprogram.PICKS_EVERY``). A value the user picks here is
  theirs: the record goes, and the field is left alone until it is on the
  remote's pick again.
* A remote whose ``connect_agents`` switch is on (off by default) has the
  agents installed here that it has connected, and that aren't connected
  here, connected on its picks. One the user disconnected here is never
  connected again (its disconnected mark, or ``<agent>.remote.auto`` set to
  ``off`` once it was seen connected and then not); one a quit put back is
  the next start's to connect; connecting it by hand ends the ``off``.

A pick is a model of the remote's catalog (``anthropic/claude-sonnet-4-5``),
which is ``<remote id>/<ref>`` here when this OpenProgram serves it.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from .. import stash

_log = logging.getLogger(__name__)
_lock = threading.Lock()


def _path() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "remote-picks.json"


def _load() -> dict[str, str]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _save(changes: dict[str, str | None]) -> None:
    with _lock:
        data = _load()
        for key, value in changes.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
        from openprogram.host._platform.filesystem import write_json_atomic
        write_json_atomic(_path(), data, sort_keys=True, trailing_newline=True)


def remote_key(agent_id: str, key: str) -> str:
    return f"{agent_id}.{key}.remote"


def auto_key(agent_id: str) -> str:
    return f"{agent_id}.remote.auto"


def _model_fields(agent: Any) -> list[Any]:
    """The fields that hold a model of the catalog: not a choice of the
    agent's own, nor the user's kept setting (magpie ``f.Own``, ``Options``)."""
    return [f for f in agent.fields if not f.kept and (f.options is None or f.with_catalog)]


def _catalog_ref(ref: str) -> bool:
    from .lifecycle import _own_pick
    return bool(ref) and not _own_pick(ref)


def shared_models() -> dict[str, dict[str, str]]:
    """By agent id, the catalog ref of each model field of every agent
    connected here: what another OpenProgram with this one as its provider
    starts its agents on (magpie ``SharedModels``)."""
    from . import find
    try:
        connected = stash.connected()
    except stash.StashUnreadable:
        return {}
    out: dict[str, dict[str, str]] = {}
    for agent_id, record in connected.items():
        agent = find(agent_id)
        if agent is None or agent.id != agent_id or not agent.gateway:
            continue
        values = dict((record or {}).get("values") or {})
        fields = {f.key: values[f.key] for f in _model_fields(agent)
                  if _catalog_ref(str(values.get(f.key) or ""))}
        if fields:
            out[agent_id] = fields
    return out


def _served() -> set[str]:
    from ..conversion import enabled_model_refs
    return {row["id"] for row in enabled_model_refs()}


def follow() -> None:
    """Put each connected agent's field that is on a remote's pick onto that
    pick's change, and connect what the remotes' switches ask (magpie
    ``followRemote``)."""
    from ..remote_openprogram import agent_picks
    picks = agent_picks(0)
    if not picks:
        return
    served = _served()
    connect_from_remote(picks, served)
    from . import find
    try:
        connected = stash.connected()
    except stash.StashUnreadable:
        return
    for agent_id, record in connected.items():
        agent = find(agent_id)
        if agent is None or agent.id != agent_id or not agent.gateway or agent.link is not None:
            continue
        follow_one(agent, dict((record or {}).get("values") or {}), picks, served)


def _on_pick(current: str, pick: str) -> bool:
    """``current`` is the model ``pick`` is (magpie ``onPick``)."""
    from .lifecycle import model_key
    return current == pick or (bool(current) and model_key(current) == model_key(pick)
                               and current.split("/", 1)[0] == pick.split("/", 1)[0])


def follow_one(agent: Any, values: dict[str, str], picks: list, served: set[str]) -> bool:
    """:func:`follow` for one agent; whether it was moved."""
    from ..remote_openprogram import pick_for
    record = _load()
    changed = dict(values)
    notes: dict[str, str | None] = {}
    for field in _model_fields(agent):
        pick = pick_for(agent.id, field.key, picks, served)
        if not pick:
            continue
        key = remote_key(agent.id, field.key)
        kept, current = record.get(key, ""), values.get(field.key, "")
        if _on_pick(current, pick):
            # on the remote's pick: followed from now on
            if kept != current:
                notes[key] = current
        elif kept and current == kept:
            # still what was taken from the remote: the remote changed it
            changed[field.key] = pick
            notes[key] = pick
        elif kept:
            # picked here since: the user's own from now on
            notes[key] = None
    moved = changed != values
    if moved:
        from .engine import AgentConfigError, connect
        from .lifecycle import _follow_settings, automatic_options
        try:
            connect(agent.id, changed, options=automatic_options(agent.id))
            _follow_settings(agent.id, changed)
        except AgentConfigError as exc:
            _log.info("%s's models from the remote OpenProgram: %s", agent.name, exc)
            return False
        _log.info("%s follows the remote OpenProgram's picks", agent.name)
    if notes:
        _save(notes)
    return moved


def _restored() -> set[str]:
    from . import marks
    return set(marks._section(marks._load(), "quit_restored"))


def connect_from_remote(picks: list, served: set[str]) -> list[str]:
    """Connect each agent installed here that a remote with its
    ``connect_agents`` switch on has connected, on that remote's picks
    (magpie ``connectFromRemote``); the ids connected."""
    from ..remote_openprogram import pick_for, remotes
    on = {pid for pid, pcfg in remotes().items() if pcfg.get("connect_agents")}
    if not on:
        return []
    from . import all_agents, marks
    from .engine import AgentConfigError, connect
    from .lifecycle import _follow_settings, options_for
    record = _load()
    restored = _restored()
    done = []
    for agent in all_agents():
        if not agent.gateway or agent.link is not None or agent.switch or agent.field("model") is None:
            continue
        if not any(pid in on and (agents.get(agent.id) or {}) for pid, agents in picks):
            continue
        auto = record.get(auto_key(agent.id), "")
        try:
            wired = stash.entry(agent.id) is not None
        except stash.StashUnreadable:
            continue
        if wired:
            if auto != "on":
                _save({auto_key(agent.id): "on"})
            continue
        if auto == "on" and agent.id not in restored:
            # connected, now not: disconnected here, by the user's hand
            _save({auto_key(agent.id): "off"})
            continue
        if auto == "off" or marks.disconnected_at(agent.id) is not None or agent.id in restored:
            continue
        try:
            if not agent.installed():
                continue
        except Exception:  # noqa: BLE001 - an agent that can't be looked for isn't here
            continue
        own = [(pid, agents) for pid, agents in picks if pid in on]
        values = {}
        for field in _model_fields(agent):
            pick = pick_for(agent.id, field.key, own, served)
            if pick:
                values[field.key] = pick
        if not values.get("model"):
            continue
        try:
            connect(agent.id, values, options=options_for(agent.id))
            _follow_settings(agent.id, values)
            if agent.harness:
                from openprogram.state.settings import set_setting
                set_setting(f"harnesses.{agent.id}.terminal", True)
        except AgentConfigError as exc:
            _log.info("%s, connected as the remote OpenProgram's: %s", agent.name, exc)
            continue
        _save({auto_key(agent.id): "on",
               **{remote_key(agent.id, key): value for key, value in values.items()}})
        _log.info("%s connected as the remote OpenProgram's", agent.name)
        done.append(agent.id)
    return done
