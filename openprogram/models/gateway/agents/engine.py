"""Connecting an agent to the gateway and putting it back, for every agent alike.

After yetone/magpie ``internal/agent`` (``stash.go``, ``applied.go``,
``agents.go`` ``beforeMagpie``, ``Disconnect``; MIT License, Copyright (c)
yetone). Connecting:

1. asks the agent what it writes for the picks (:attr:`Agent.wire`);
2. reads every file first and works out each edit; one that cannot be made
   (a file that does not parse, an edit that would change anything else)
   leaves every file alone;
3. stashes each key's value before OpenProgram first writes it, and, for an
   agent that asks (``before_copy``), a copy of the file whole;
4. writes the files, putting back the ones already written when a later one
   fails (magpie's ``atomic``);
5. records what was written, the picks, the gateway address and the time, so
   later edits by others show as drift and a moved port is rewired;
6. runs the agent's route hook (the Codex app's history and app-server)
   and its after hook (what else follows the change).

Disconnecting puts back each stashed value whose key still holds what
OpenProgram wrote; a key changed since is the user's and stays. A parent
object OpenProgram had to add goes again once it is empty, a file that was
not there before goes again once nothing is left in it, and a copy taken
whole is put back where what is left reads the same. The agent is then
marked disconnected here (``marks.py``) until its next connect: its row
says what to do now it is off (``Agent.notice_off``) and offers a restart
of an app still running on what it read before.
"""
from __future__ import annotations

import copy
import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.language import chinese_of, said, tr

from .. import edit, stash
from ..edit import ConfigText, ConfigUnreadable, Explained, get_path
from .base import Agent, Wiring, Write

_log = logging.getLogger(__name__)


class AgentConfigError(Explained):
    """An agent's config was left alone; the message says why."""


def strip_ref(model_ref: str) -> str:
    """``provider/model`` from a ref that may carry ``openprogram:``."""
    from ..conversion import REF_PREFIX
    value = (model_ref or "").strip()
    return value[len(REF_PREFIX):] if value.startswith(REF_PREFIX) else value


def _find(agent_id: str) -> Agent:
    from . import find
    agent = find(agent_id)
    if agent is None:
        raise AgentConfigError(f"unknown agent {agent_id!r}", zh=f"没有名为 {agent_id!r} 的 Agent")
    return agent


def agent_key(agent: Agent) -> str:
    """The key an agent is given: one that names it (``keys.token_for``),
    never the gateway key itself, which no agent's file holds."""
    from ..keys import token_for
    return token_for(agent.key_of or agent.id)


def key_mark(key: str) -> str:
    """What the stash keeps of the key an agent was given: enough to tell it changed."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def key_stale(agent: Agent, record: dict[str, Any]) -> bool:
    """The agent's files hold another key than the one it is given now (one
    connected before every agent had a key of its own): its next sync, or
    the Worker's start (``lifecycle.rewire``), writes it all again."""
    return record.get("key") != key_mark(agent_key(agent))


def wiring(agent: Agent, values: dict[str, str], options: Optional[dict[str, Any]] = None, *,
           syncing: bool = False) -> Wiring:
    from ..address import worker_base_url
    from ..conversion import enabled_model_refs
    return Wiring(agent=agent, values=values, worker=worker_base_url(stable=True), key=agent_key(agent),
                  models=enabled_model_refs(), options=dict(options or {}),
                  previous=copy.deepcopy(stash.entry(agent.id) or {}), syncing=syncing)


# Plans

@dataclass
class _Plan:
    write: Write
    text: ConfigText
    new: str
    originals: dict[str, tuple[bool, Any]] = field(default_factory=dict)
    parents: list[str] = field(default_factory=list)
    wrote: dict[str, dict[str, Any]] = field(default_factory=dict)
    kept: dict[str, Any] = field(default_factory=dict)


def _ancestors(dotted: str) -> list[str]:
    parts = edit.split_path(dotted)
    escaped = [p.replace(".", "\\.") for p in parts]
    return [".".join(escaped[:i]) for i in range(1, len(parts))]


def _plans(writes: list[Write]) -> list[_Plan]:
    """A plan per write; a second write to a file edits what the first leaves
    (an agent's model list and its model in one file, the list alone synced)."""
    plans: list[_Plan] = []
    latest: dict[Path, _Plan] = {}
    for write in writes:
        before = latest.get(Path(write.path))
        text = None
        if before is not None:
            was = before.text
            text = ConfigText(was.path, before.new, was.exists, was.newline, was.bom)
        if text is None:
            text = ConfigText.read(write.path)
        plan = _plan(write, text)
        latest[Path(write.path)] = plan
        plans.append(plan)
    return plans


def _plan(write: Write, text: Optional[ConfigText] = None) -> _Plan:
    text = text if text is not None else ConfigText.read(write.path)
    where = str(write.path)
    if write.format == "file":
        return _Plan(write, text, write.content or "", wrote={"": {"sha": _sha(write.content or "")}})
    doc = edit.load(write.format, text.text, where)
    # a delete inside an object OpenProgram owns takes the field out of the
    # object written (OpenCode's model list, which its plugin then fetches)
    inside = {key: [d[len(key) + 1:] for d in write.deletes if d.startswith(key + ".")] for key in write.owns}
    deletes = [key for key in write.deletes if get_path(doc, key)[0]
               and not any(key.startswith(owner + ".") for owner in write.owns)]
    originals = {key: get_path(doc, key) for key in [*write.sets, *deletes]}
    parents = sorted({parent for key in [*write.sets, *write.keep] for parent in _ancestors(key)
                      if not get_path(doc, parent)[0]})
    sets = dict(write.sets)
    for key in write.owns:
        # what the user added inside OpenProgram's own object stays (magpie theirsKept)
        present, current = get_path(doc, key)
        if present and isinstance(current, dict) and isinstance(sets.get(key), dict):
            merged = copy.deepcopy({**current, **sets[key]})
            for inner in inside.get(key) or []:
                edit.delete_path(merged, inner)
            sets[key] = merged
    new = edit.edit(write.format, text.text, sets={**write.keep, **sets}, deletes=deletes, where=where)
    wrote: dict[str, Any] = {}
    picks = {key: pick for pick in write.picks for key in pick.keys}
    for key, value in write.sets.items():
        record: dict[str, Any] = {"set": value}
        if key in picks:
            record["pick"] = {"on": picks[key].on, "want": picks[key].want}
        elif key in write.owns:
            record["owns"] = True
            inside = sorted(loose[len(key) + 1:] for loose in write.loose if loose.startswith(key + "."))
            if inside:
                record["loose"] = inside
        elif key in write.loose:
            record["loose"] = True
        wrote[key] = record
    wrote.update({key: {"deleted": True} for key in deletes})
    kept = {key: value for key, value in write.keep.items() if key not in write.loose}
    return _Plan(write, text, new, originals, parents, wrote, kept)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


#: The largest file whose text the stash keeps to put back byte for byte.
TEXT_KEPT = 256 * 1024


def _copy_path(path: Path) -> Path:
    return path.with_name(path.name + ".before-openprogram")


# A connection whose record is gone: the files still hold OpenProgram's
# values, which are never kept as the user's and are taken out by a disconnect

#: An agent's gateway key, or a gateway's address on this computer.
_GATEWAY = re.compile(r"opgw-|https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?/gateway(/|$)")
#: What only an OpenProgram gives, whichever state folder it runs on: an
#: agent's gateway key, or the address that carries one.
_ANY_OPENPROGRAM = re.compile(r"opgw-|https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?/gateway/agent/")


def _this_gateway(value: Any) -> bool:
    """``value`` is, or holds, this gateway's address or a key it takes."""
    from ..keys import verify_gateway_key
    from .lifecycle import on_gateway
    if isinstance(value, dict):
        return any(map(_this_gateway, value.values()))
    return isinstance(value, str) and (on_gateway(value) or verify_gateway_key(value))


def _any_openprogram(value: Any) -> bool:
    """``value`` is, or holds, a key or an address only an OpenProgram gives."""
    if isinstance(value, dict):
        return any(map(_any_openprogram, value.values()))
    return isinstance(value, str) and _ANY_OPENPROGRAM.match(value) is not None


def _openprograms(values: dict[str, Any], *, wired: bool = False, sign_in: str = "") -> Optional[set[str]]:
    """The keys of one file's ``values`` that hold OpenProgram's; ``None``
    when the file is on no gateway of its. For an agent whose sign-in a
    connection replaces (``sign_in``) another OpenProgram's counts too (two
    profiles), whose gateway is not where the sign-in is."""
    if not wired and not any(_this_gateway(value) or (sign_in and _any_openprogram(value)) for value in values.values()):
        return None
    from ..conversion import asked_at, enabled_model_refs
    served = {row["id"] for row in enabled_model_refs()}

    def ours(value: Any) -> bool:
        if isinstance(value, dict):
            return any(map(ours, value.values()))
        return isinstance(value, str) and (_GATEWAY.match(value) is not None or _this_gateway(value)
                                           or asked_at(value.removesuffix("[1m]"))[0] in served)
    return {key for key, value in values.items() if ours(value)}


def _left_over(plans: list[_Plan], sign_in: str = "") -> Optional[set[str]]:
    """The keys of one file, among those ``plans`` write, that hold a value of
    OpenProgram's from a connection with no record; ``None`` when the file is
    on no such connection. A list is never one: it may hold the user's entries."""
    present = {key: value for plan in plans for key, (had, value) in plan.originals.items()
               if had and not isinstance(value, list)}
    found = _openprograms(present, wired=any(plan.write.wired for plan in plans), sign_in=sign_in)
    if found is None:
        return None
    return found | {key for plan in plans for key in plan.write.sets
                    if key in present and present[key] == plan.write.sets[key]}


def _forget_own_originals(record: dict[str, Any], sign_in: str) -> None:
    """Take out of ``record`` what an earlier version recorded as the user's
    though it was a gateway's of OpenProgram's: a disconnect ends in the
    agent's own sign-in, not on that gateway."""
    for kept in (record.get("files") or {}).values():
        originals = kept.get("originals") or {}
        had = {key: original.get("value") for key, original in originals.items()
               if original.get("had") and not isinstance(original.get("value"), list)}
        for key in _openprograms(had, sign_in=sign_in) or ():
            originals[key] = {"had": False}


def _wired(agent: Agent) -> bool:
    """The agent's files are on OpenProgram, whatever is recorded here."""
    try:
        if agent.wired is not None:
            return bool(agent.wired())
        return bool(agent.sign_in) and _this_gateway(edit.load("json", ConfigText.read(agent.path()).text, agent.id))
    except Exception:  # noqa: BLE001 - not known to be on
        return False


def _record_from_files(agent: Agent) -> dict[str, Any]:
    """The record of a connection whose own is gone, for a disconnect: what a
    connect would write now, where the files hold OpenProgram's values, with
    nothing known of what was there before. A file that can't be read is left
    out, so it doesn't keep the others from being put back."""
    from ..conversion import enabled_model_refs
    model = next((row["id"] for row in enabled_model_refs()), "openprogram/none")
    by_path: dict[str, list[_Plan]] = {}
    for write in agent.wire(wiring(agent, {"model": model})):
        try:
            plan = _plan(write)
        except ConfigUnreadable as exc:
            _log.warning("%s left as it is: %s", agent.name, exc)
            continue
        by_path.setdefault(str(plan.text.path), []).append(plan)
    files: dict[str, Any] = {}
    for path, plans in by_path.items():
        keys = _left_over(plans)
        if keys is None:
            continue
        wrote: dict[str, Any] = {}
        for plan in plans:
            for key in keys & set(plan.originals):
                wrote[key] = {"set": plan.originals[key][1], **({"owns": True} if key in plan.write.owns else {})}
        files[path] = {"format": plans[0].write.format, "originals": {key: {"had": False} for key in keys},
                       "wrote": wrote, "parents": sorted({parent for key in wrote for parent in _ancestors(key)}),
                       "shared": any(plan.write.shared for plan in plans)}
    return {"files": files, "values": {}}


def sign_in_note(agent: Agent) -> str:
    """What connecting does to the agent's own sign-in and where to undo it,
    ``""`` for an agent whose sign-in stays."""
    if not agent.sign_in:
        return ""
    return tr(f"While it is connected, {agent.name} runs on OpenProgram instead of your {agent.sign_in} sign-in; "
              f"\"openprogram gateway disconnect {agent.id}\" gives the sign-in back.",
              f"连接期间，{agent.name} 使用 OpenProgram，不使用你的 {agent.sign_in} 登录；"
              f"运行 openprogram gateway disconnect {agent.id} 可以恢复该登录。")


def _merged_wrote(plan: _Plan, previous: dict[str, Any]) -> dict[str, Any]:
    """What OpenProgram holds in the file after ``plan``: its own writes, and
    every earlier one the file still holds as written (a re-apply that sets
    fewer keys never forgets one it left in place)."""
    wrote = dict(plan.wrote)
    if plan.write.format == "file":
        return wrote
    try:
        doc = edit.load(plan.write.format, plan.new, str(plan.text.path))
    except ConfigUnreadable:
        doc = {}
    for key, value in previous.items():
        if key not in wrote and key != "" and _ours(value, *get_path(doc, key)):
            wrote[key] = value
    return wrote


def _apply(agent: Agent, plans: list[_Plan]) -> bool:
    """Stash, then write every plan; whether any file changed. A failure puts
    back the files written so far and the stash records this call added."""
    before = copy.deepcopy(stash.entry(agent.id))
    copies: list[Path] = []
    written: list[tuple[ConfigText, str, bool]] = []
    recorded = (before or {}).get("files") or {}
    leftovers: dict[str, Optional[set[str]]] = {}
    try:
        for plan in plans:
            path = str(plan.text.path)
            kept = ((stash.entry(agent.id) or {}).get("files") or {}).get(path)
            absent = not plan.text.exists
            # another agent wrote a shared file first: what was there before it is the original
            first = _shared_record(agent.id, path) if plan.write.shared and kept is None else None
            if first is not None:
                # only for the keys it wrote: one this agent alone writes
                # (OpenCode's model) is as the file has it now, which is the
                # user's once an earlier disconnect put it back
                theirs = set(first.get("wrote") or {})
                stash.remember(agent.id, path, {k: (bool(v.get("had")), v.get("value"))
                                                for k, v in (first.get("originals") or {}).items() if k in theirs},
                               fmt=plan.write.format, absent=bool(first.get("absent")), copy=first.get("copy"),
                               parents=list(first.get("parents") or []))
                absent = bool(first.get("absent"))
                if first.get("made"):
                    stash.update_file(agent.id, path, made=list(first["made"]))
                if isinstance(first.get("text"), str):
                    stash.update_file(agent.id, path, text=first["text"])
            if path not in leftovers:
                leftovers[path] = None if path in recorded or first is not None else _left_over(
                    [other for other in plans if other.text.path == plan.text.path], agent.sign_in)
            left = leftovers[path]
            copy_to = None
            if kept is None and first is None and plan.text.exists and (
                    agent.before_copy or plan.write.format == "file"):
                if left is None:
                    copy_to = str(_copy_path(plan.text.path))
                    edit.write_atomic(Path(copy_to), plan.text.text)
                    copies.append(Path(copy_to))
                elif _copy_path(plan.text.path).exists():
                    copy_to = str(_copy_path(plan.text.path))  # the one the earlier connect took
            # a table OpenProgram added and now takes out again was never the user's
            added = set((kept or {}).get("parents") or [])
            added |= left or set()
            originals = {key: ((False, None) if key in added else value) for key, value in plan.originals.items()}
            parents = [*plan.parents, *(parent for key in left or () for parent in _ancestors(key))]
            stash.remember(agent.id, path, originals, fmt=plan.write.format, absent=absent,
                           copy=copy_to, parents=parents, keep=list(plan.write.keep))
            if plan.write.shared:
                stash.update_file(agent.id, path, shared=True)
            if (kept is None and first is None and left is None and copy_to is None and plan.text.exists
                    and plan.write.format != "file"
                    and len(plan.text.text) <= TEXT_KEPT):
                # the file as the user had it, put back byte for byte where
                # disconnect leaves the same settings (beforeMagpie, for every file)
                stash.update_file(agent.id, path, text=plan.text.text)
            if kept is None and not plan.text.exists:
                # the folders this write makes, gone again with the file (magpie desktopMade)
                made = [str(p) for p in plan.text.path.parents if not p.exists()]
                if made:
                    stash.update_file(agent.id, path, made=made)
        for plan in plans:
            # recorded before the first file changes: a connect cut off
            # between two files is put back by the next disconnect
            path = str(plan.text.path)
            previous = (((stash.entry(agent.id) or {}).get("files") or {}).get(path) or {}).get("wrote") or {}
            if set(plan.wrote) - set(previous):
                stash.update_file(agent.id, path, wrote={**plan.wrote, **previous})
        for plan in plans:
            if plan.new != plan.text.text or not plan.text.exists:
                was, existed = plan.text.text, plan.text.exists
                plan.text.write(plan.new)
                written.append((plan.text, was, existed))
        for plan in plans:
            path = str(plan.text.path)
            files = ((stash.entry(agent.id) or {}).get("files") or {})
            previous = (files.get(path) or {})
            stash.update_file(agent.id, path, wrote=_merged_wrote(plan, previous.get("wrote") or {}),
                              kept_set=plan.kept)
    except (OSError, stash.StashUnreadable) as exc:
        for text, was, existed in reversed(written):
            try:
                if existed:
                    text.write(was)
                else:
                    text.path.unlink(missing_ok=True)
            except OSError:
                pass
        for made in copies:
            made.unlink(missing_ok=True)
        try:
            stash.put(agent.id, before)
        except (OSError, stash.StashUnreadable):
            pass
        raise AgentConfigError(f"{exc}; nothing was changed", zh=f"{chinese_of(exc) or exc}；未作更改") from exc
    if written:
        stash.update(agent.id, at=time.time())
    return bool(written)


def connect(agent_id: str, values: dict[str, str], *, options: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Point the agent's own config at the gateway with ``values`` (field → model ref)."""
    agent = _find(agent_id)
    picks = {key: strip_ref(value) for key, value in (values or {}).items() if strip_ref(value or "")}
    if not picks.get("model"):
        raise AgentConfigError("pick a model first", zh="请先选择模型")
    kept_keys = [f.key for f in agent.fields if f.kept]
    if kept_keys:
        # the user's own choices outlive disconnecting (magpie Field.Own)
        from ..kept_picks import keep
        keep(agent.id, {key: picks.get(key, "") for key in kept_keys})
    try:
        previous = stash.entry(agent.id)
        was = previous is not None
        context = wiring(agent, picks, options)
        changed = _apply(agent, _plans(agent.wire(context)))
        stash.update(agent.id, values=picks, address=context.worker, key=key_mark(context.key), **context.record)
        from . import marks
        marks.forget_disconnected(agent.id)  # its off-state advice goes with the change
    except (ConfigUnreadable, stash.StashUnreadable) as exc:
        raise AgentConfigError(f"{exc}; it was left unchanged", zh=f"{chinese_of(exc) or exc}；保持原样") from exc
    if not was and agent.on_route is not None:
        try:
            agent.on_route(agent.path().parent, True, stash.entry(agent.id) or {})
        except AgentConfigError:
            # the route could not be taken: what was written goes again, the agent stays off
            disconnect(agent.id, mark=False)
            raise
    # a choice its files don't carry is a change too
    repicked = was and dict(previous.get("values") or {}) != picks
    if (changed or not was or repicked) and agent.after is not None:
        agent.after(True, stash.entry(agent.id) or {})
    return status(agent.id)


def set_kept(agent_id: str, picks: dict[str, str]) -> dict[str, Any]:
    """Set the agent's kept choices (``Field.kept``) among ``picks``, connected
    or not, and carry them out (magpie ``Field.Own``)."""
    agent = _find(agent_id)
    kept_keys = [f.key for f in agent.fields if f.kept]
    given = {key: str(picks[key] or "") for key in kept_keys if key in picks}
    if given:
        from ..kept_picks import keep, kept
        keep(agent.id, given)
        if agent.apply_kept is not None:
            agent.apply_kept(kept(agent.id))
    return status(agent.id)


def sync(agent_id: str, *, options: Optional[dict[str, Any]] = None) -> bool:
    """Rewrite the model list a connected agent keeps (magpie ``Sync``); whether it did."""
    agent = _find(agent_id)
    try:
        record = stash.entry(agent.id)
        if record is None:
            return False
        context = wiring(agent, dict(record.get("values") or {}), options, syncing=True)
        # files holding an older key are written whole, the new key with them
        stale = key_stale(agent, record) and bool((record.get("values") or {}).get("model"))
        plans = _plans([write for write in agent.wire(context) if write.listing or stale])
        changed = bool(plans) and _apply(agent, plans)
        if stale:
            stash.update(agent.id, key=key_mark(context.key))
        if context.record and plans:
            # what the agent keeps between writes follows the list, written or not
            stash.update(agent.id, **context.record)
    except (ConfigUnreadable, stash.StashUnreadable) as exc:
        raise AgentConfigError(f"{exc}; it was left unchanged", zh=f"{chinese_of(exc) or exc}；保持原样") from exc
    if changed and agent.after is not None:
        agent.after(True, stash.entry(agent.id) or {})
    return changed


def owned(agent_id: str) -> bool:
    """The agent's files still point at this instance's gateway as it wrote
    them: every key it set and every key it keeps (address, key) holds its
    value. Another OpenProgram (two profiles share
    ``~/.codex`` and ``~/.claude``) that wired the agent since owns it now,
    and this one leaves its files alone."""
    agent = _find(agent_id)
    try:
        record = stash.entry(agent.id)
    except stash.StashUnreadable:
        return False
    if record is None:
        return False
    for path, kept in (record.get("files") or {}).items():
        wrote = kept.get("wrote") or {}
        if "sha" in (wrote.get("") or {}):
            continue
        try:
            doc = edit.load(kept.get("format") or "json", ConfigText.read(Path(path)).text, path)
        except ConfigUnreadable:
            return False
        if not all(_ours(value, *get_path(doc, key)) for key, value in wrote.items() if key and key not in agent.loose):
            return False
        if not all(get_path(doc, key) == (True, value) for key, value in (kept.get("kept_set") or {}).items()):
            return False
    return True


def _ours(written: dict[str, Any] | None, present: bool, current: Any) -> bool:
    if not written:
        return False
    if "pick" in written:
        # the agent's own picker rewrites it: what it holds is no sign of anything
        return True
    if written.get("owns"):
        want = written.get("set")
        if not isinstance(want, dict):
            return present and current == want
        if not (present and isinstance(current, dict)):
            return False
        loose = [edit.split_path(path) for path in written.get("loose") or []]
        return _holds_in(_loosened(current, loose), _loosened(want, loose))
    if written.get("loose") is True:
        return present
    if written.get("deleted"):
        return not present
    if present and isinstance(current, str) and current.lstrip().startswith(SEALED) and isinstance(written.get("set"), str):
        return True
    return present and current == written.get("set")


def _holds_in(current: Any, want: Any) -> bool:
    """Whether ``current`` still says each thing ``want`` says: objects alike,
    field by field, with what the user added at any depth theirs; anything
    else equal."""
    if isinstance(want, dict) and isinstance(current, dict):
        return all(k in current and _holds_in(current[k], v) for k, v in want.items())
    return current == want


def _loosened(value: Any, paths: list[list[str]]) -> Any:
    """``value`` without the fields at ``paths`` (split dotted paths inside an
    owned object, ``*`` any key): what is left is what must still read as written."""
    if not isinstance(value, dict) or not paths:
        return value
    out = {}
    for key, item in value.items():
        inner = [path[1:] for path in paths if path and path[0] in (key, "*")]
        if any(not path for path in inner):
            continue
        out[key] = _loosened(item, inner)
    return out


#: A value an agent's app seals at rest in place of the one written (Claude
#: Desktop's configLibrary secrets, magpie ``desktopseal.go``): what it holds
#: can't be read here, which is not the same as changed.
SEALED = ("__sealed__:v1:",)


def remove_made(kept: dict[str, Any]) -> None:
    """The folders a file's first write made, deepest first, each while empty."""
    for folder in kept.get("made") or []:
        try:
            Path(folder).rmdir()
        except OSError:
            pass


def _empty(value: Any) -> bool:
    """An object holding nothing but empty objects (magpie ``emptyJSON``)."""
    return isinstance(value, dict) and all(_empty(v) for v in value.values())


def _restore_file(path: Path, kept: dict[str, Any], fmt: str, held: frozenset[str] = frozenset()) -> None:
    """Put one file back as :func:`disconnect` says. ``held`` are keys of a
    shared file another connected agent wrote too: they stay, and so does the
    file and the copy of it taken whole, which are that agent's to put back."""
    text = ConfigText.read(path)
    wrote = kept.get("wrote") or {}
    if "" in wrote:  # a file written whole; an earlier version's record may own it, edited since or not
        if text.exists and (wrote[""].get("owns") or _sha(text.text) == wrote[""].get("sha")):
            copy_path = kept.get("copy")
            if copy_path and Path(copy_path).exists():
                text.write(Path(copy_path).read_text(encoding="utf-8"))
            else:
                path.unlink()
                remove_made(kept)
        if kept.get("copy"):
            Path(kept["copy"]).unlink(missing_ok=True)
        return
    if not text.exists:
        return
    where = str(path)
    doc = edit.load(fmt, text.text, where)
    sets: dict[str, Any] = {}
    deletes: list[str] = []
    owned_keys = {key for key, written in wrote.items() if written.get("owns")}
    for key in owned_keys - held:
        # OpenProgram's own object goes whole, edited inside or not
        present, _current = get_path(doc, key)
        original = (kept.get("originals") or {}).get(key) or {}
        if original.get("had"):
            sets[key] = original.get("value")
        elif present:
            deletes.append(key)
    for key, original in (kept.get("originals") or {}).items():
        if key in owned_keys or key in held:
            continue
        present, current = get_path(doc, key)
        if "pick" in (wrote.get(key) or {}):
            # a pick goes back whole while it still says OpenProgram's, and
            # stays whole once the user picked their own
            if not _picked_ours(doc, wrote[key]["pick"]):
                continue
        elif not _ours(wrote.get(key), present, current):
            continue
        if original.get("had"):
            sets[key] = original.get("value")
        elif present:
            deletes.append(key)
    after = copy.deepcopy(doc)
    for key, value in sets.items():
        edit.set_path(after, key, value)
    for key in deletes:
        edit.delete_path(after, key)
    for parent in sorted(kept.get("parents") or [], key=len, reverse=True):
        present, current = get_path(after, parent)
        if present and _empty(current):
            deletes.append(parent)
            edit.delete_path(after, parent)
    new = edit.edit(fmt, text.text, sets=sets, deletes=deletes, where=where) if sets or deletes else text.text
    if new != text.text:
        text.write(new)
    if held:
        return
    if kept.get("absent") and _empty(after):
        text.path.unlink(missing_ok=True)
        remove_made(kept)
        return
    copy_path = kept.get("copy")
    was = kept.get("text") if isinstance(kept.get("text"), str) else None
    if copy_path:
        try:
            was = Path(copy_path).read_text(encoding="utf-8")
        except OSError:
            was = None
    if was is not None and was != new:
        # the same settings as before OpenProgram: the user's own bytes,
        # their order and layout
        try:
            if edit.load(fmt, was, where) == after:
                text.write(was)
        except ConfigUnreadable:
            pass
    if copy_path:
        Path(copy_path).unlink(missing_ok=True)


def _picked_ours(doc: Any, pick: dict[str, Any]) -> bool:
    """Whether a pick's key ``on`` still says OpenProgram's (``Pick.want``)."""
    present, value = get_path(doc, pick.get("on") or "")
    want = pick.get("want")
    if isinstance(want, dict):
        return present and isinstance(value, str) and value.startswith(want["prefix"])
    return present and value == want


def disconnect(agent_id: str, *, mark: bool = True) -> dict[str, Any]:
    """Put back the values OpenProgram replaced, except ones changed since.

    The agent is then marked disconnected here, with the time (magpie
    ``disconnectedKey``): its row shows its off-state advice
    (``Agent.notice_off``) and offers a restart of an app still on what it
    read before, until it is connected again. A quit putting it back
    (``mark=False``, ``lifecycle.restore_on_quit``) leaves no mark, which
    would keep the next start from connecting it again.

    An agent whose sign-in the connection replaced ends off the gateway: what
    its file still holds of OpenProgram's after the record is put back (a
    connect cut off, a record of OpenProgram's own values) is taken out too."""
    agent = _find(agent_id)
    try:
        record = stash.entry(agent.id)
        recorded = record is not None
        if record is None:
            if not _wired(agent):
                return status(agent.id)
            record = _record_from_files(agent)
        elif agent.sign_in:
            _forget_own_originals(record, agent.sign_in)
        if agent.unwire is not None:
            # the agent's own entries out first, however its app has changed
            # them since (magpie ``Unwire``): what is stashed goes back after
            agent.unwire(record)
        _put_back(agent.id, record)
        if mark:
            from . import marks
            marks.mark_disconnected(agent.id, time.time())
    except (ConfigUnreadable, stash.StashUnreadable) as exc:
        raise AgentConfigError(f"{exc}; the original settings are kept to restore later",
                               zh=f"{chinese_of(exc) or exc}；原设置已保留，可以稍后恢复") from exc
    if agent.on_route is not None:
        agent.on_route(agent.path().parent, False, record)
    if agent.after is not None:
        agent.after(False, record)
    if recorded and agent.sign_in and _wired(agent):
        return disconnect(agent.id, mark=mark)
    return status(agent.id)


def _put_back(agent_id: str, record: dict[str, Any]) -> None:
    """Restore every file of ``record``, then forget it."""
    formats = _formats(record)
    # a shared file last: the agent's own files are back first, so a scan
    # for agents still naming it sees this one's put back (magpie unwire).
    # Otherwise the last file written goes back first: cut off in between,
    # the first ones still say that the agent is on OpenProgram
    files = sorted(reversed((record.get("files") or {}).items()), key=lambda pair: bool(pair[1].get("shared")))
    for path, kept in files:
        if not (kept.get("shared") and _shared_record(agent_id, path) is not None):
            _restore_file(Path(path), kept, formats[path])
        elif "" not in (kept.get("wrote") or {}):
            # another connected agent still uses the shared file: what it
            # wrote too stays, and it puts the file back last; keys only
            # this agent wrote go now
            _restore_file(Path(path), kept, formats[path], _held(agent_id, path))
            if kept.get("made"):
                _hand_made(agent_id, path, list(kept["made"]))
        stash.forget_file(agent_id, path)
    stash.forget(agent_id)


def _files_say_all(record: dict[str, Any]) -> bool:
    """Whether putting back the files of ``record`` undoes the connection: an
    earlier version also changed running apps (``live``), rows of a SQLite
    table and entries in a list of the user's (``members``)."""
    return not record.get("live") and all(
        "#sqlite:" not in path and (kept.get("format") or "json") in (*edit.FORMATS, "file")
        and not any("members" in written for written in (kept.get("wrote") or {}).values())
        for path, kept in (record.get("files") or {}).items())


def disconnect_unknown(agent_id: str) -> None:
    """Disconnect an agent an earlier version connected and this one doesn't
    know, from its record alone. One that says more than its files is kept."""
    try:
        record = stash.entry(agent_id)
        if record is None:
            return
        if not _files_say_all(record):
            raise AgentConfigError("an earlier version of OpenProgram connected it, and this one can't put its "
                                   "settings back; its record is kept",
                                   zh="它由较早版本的 OpenProgram 连接，当前版本无法恢复它的设置；记录已保留")
        _put_back(agent_id, record)
    except (ConfigUnreadable, stash.StashUnreadable) as exc:
        raise AgentConfigError(f"{exc}; the original settings are kept to restore later",
                               zh=f"{chinese_of(exc) or exc}；原设置已保留，可以稍后恢复") from exc


def _shared_record(agent_id: str, path: str) -> Optional[dict[str, Any]]:
    """Another agent's record of a shared file, while one's stash names it."""
    for other, record in stash.load().items():
        kept = ((record or {}).get("files") or {}).get(path)
        if other != agent_id and kept and kept.get("shared"):
            return kept
    return None


def _hand_made(agent_id: str, path: str, made: list[str]) -> None:
    """The folders a shared file's first write made, to each agent still
    keeping the file that doesn't know them: the last to go takes them out."""
    for other, record in stash.load().items():
        kept = ((record or {}).get("files") or {}).get(path)
        if other != agent_id and kept and kept.get("shared") and not kept.get("made"):
            stash.update_file(other, path, made=made)


def _held(agent_id: str, path: str) -> frozenset[str]:
    """The keys of a shared file other connected agents wrote."""
    held: set[str] = set()
    for other, record in stash.load().items():
        kept = ((record or {}).get("files") or {}).get(path)
        if other != agent_id and kept and kept.get("shared"):
            held.update(key for key in (kept.get("wrote") or {}) if key)
    return frozenset(held)


def _formats(record: dict[str, Any]) -> dict[str, str]:
    """Each recorded file's format."""
    return {path: kept.get("format") or "json" for path, kept in (record.get("files") or {}).items()}


def disconnect_all() -> list[str]:
    """Disconnect every agent, one on OpenProgram with no record here and one
    only an earlier version knew too; the messages of those that were left alone."""
    from . import all_agents
    from .lifecycle import take_out_agy
    errors = []
    try:
        ids = stash.agents()
    except stash.StashUnreadable as exc:
        return [said(exc)]
    agents = all_agents()
    known = {agent.id for agent in agents}
    ids += [agent.id for agent in agents if agent.id not in ids and _wired(agent)]
    for agent_id in ids:
        try:
            if agent_id in known:
                disconnect(agent_id)
            elif agent_id == "agy":
                take_out_agy()
            else:
                disconnect_unknown(agent_id)
        except (AgentConfigError, OSError) as exc:
            errors.append(f"{agent_id}{tr(': ', '：')}{said(exc)}")
    return errors


def drift(agent: Agent, record: dict[str, Any]) -> tuple[list[str], Optional[str]]:
    """The keys of the agent's files no longer as OpenProgram wrote them, and an error."""
    found: list[str] = []
    formats = _formats(record)
    for path, kept in (record.get("files") or {}).items():
        wrote = kept.get("wrote") or {}
        if "sha" in (wrote.get("") or {}):
            continue
        try:
            doc = edit.load(formats.get(path, "json"), ConfigText.read(Path(path)).text, path)
        except ConfigUnreadable as exc:
            return found, said(exc)
        for key, written in wrote.items():
            if not key:
                continue
            present, current = get_path(doc, key)
            if key not in agent.loose and not _ours(written, present, current):
                found.append(key)
        for key in kept.get("keep") or []:
            if not get_path(doc, key)[0]:
                owner = (_ancestors(key) or [key])[-1]
                if owner not in found:
                    found.append(owner)
    return found, None


def _field_row(f: Any) -> dict[str, Any]:
    row = {"key": f.key, "label": f.label, "quiet": f.quiet, "follows": f.follows, "kept": f.kept}
    if f.multi:
        row["multi"] = True
    if f.with_catalog:
        row["withCatalog"] = True
    if f.options is not None:
        try:
            row["options"] = [{"value": option[0], "label": option[1], **({"note": option[2]} if len(option) > 2 and option[2] else {})}
                              for option in f.options()]
        except Exception:  # noqa: BLE001 - a choice that cannot be listed now offers none
            row["options"] = []
    return row


def changed_at(agent_id: str) -> Optional[float]:
    """When OpenProgram last changed what the agent's app reads at start: its
    last connect's write, or its disconnect here (magpie ``AppBehind``'s
    ``Wired() || Disconnected()``); ``None`` for neither."""
    from . import marks
    record = stash.entry(agent_id)
    return record.get("at") if record is not None else marks.disconnected_at(agent_id)


def _desktop_copy(agent: Agent, result: dict[str, Any], record: Optional[dict[str, Any]]) -> None:
    """Claude Desktop's isolated copy in ``result`` (magpie ``state()``):
    while Desktop runs in the copy its row is named after the copy, the only
    app it wires then; and the Claude Code row of the copy's Code tab folder,
    not wired itself, is on OpenProgram through the copy while the copy is
    (``twinCode``, magpie ``DesktopTwinCode``)."""
    from . import claude_desktop
    if agent.id == claude_desktop.AGENT_ID:
        if claude_desktop.isolated_on(dict(result["values"])):
            result["label"] = claude_desktop.LAUNCHER_NAME
            result["signIn"] = ""  # the user's own Desktop stays signed in
    elif record is None and agent.id.startswith("claude_code#") and claude_desktop.twin_code(agent.id):
        result["twinCode"] = True
        result["through"] = tr(f"On OpenProgram through {claude_desktop.LAUNCHER_NAME}",
                               f"通过 {claude_desktop.LAUNCHER_NAME} 使用 OpenProgram")


def status(agent_id: str) -> dict[str, Any]:
    """The agent as its row shows it: here or not, connected, its picks,
    drift, its desktop app's version. After a disconnect here, until the next
    change, it carries the agent's off-state advice (magpie's notice after
    any pick, Disconnect too) and a restart of an app still on what it read
    before."""
    from . import marks
    from .desktop_apps import app_version
    from .running import app_behind
    agent = _find(agent_id)
    unreadable = None
    try:
        record = stash.entry(agent.id)
    except stash.StashUnreadable as exc:
        record, unreadable = None, said(exc)
    try:
        path = str(agent.path())
    except Exception:  # noqa: BLE001 - a path that cannot be worked out is shown empty
        path = ""
    result: dict[str, Any] = {
        "id": agent.id, "label": agent.name, "icon": agent.icon, "kind": agent.kind,
        "protocol": agent.protocol, "harness": agent.harness,
        # a choice with nothing to choose now (no https address for Desktop) is not shown
        "fields": [row for row in map(_field_row, agent.fields) if row.get("options", True) != [] or row.get("withCatalog")],
        "installed": agent.installed(), "cliGone": agent.cli_gone(), "appVersion": app_version(agent),
        "config": {"path": path, "applied": record is not None or _wired(agent), "drift": [], "error": unreadable},
        "values": dict((record or {}).get("values") or {}),
        "notice": agent.notice() if agent.notice and record is not None else "",
        "startNotice": agent.start_notice() if agent.start_notice and record is not None else "",
        "restart": False, "through": "", "signIn": agent.sign_in,
    }
    kept_keys = [f.key for f in agent.fields if f.kept]
    if kept_keys:
        # kept choices show, and go to the next connect, while it is off too
        from ..kept_picks import kept
        saved = kept(agent.id)
        for key in kept_keys:
            result["values"].pop(key, None)
            if saved.get(key):
                result["values"][key] = saved[key]
    if agent.read_back is not None:
        # the picks as the agent has them now (magpie Field.Get)
        try:
            result["values"].update({k: v for k, v in (agent.read_back() or {}).items() if v})
        except Exception:  # noqa: BLE001 - what OpenProgram set stands
            _log.debug("%s's picks not read back", agent.id, exc_info=True)
    _desktop_copy(agent, result, record)
    if record is None:
        off = marks.disconnected_at(agent.id) if unreadable is None else None
        if off is not None:
            result["notice"] = agent.notice_off() if agent.notice_off else ""
        at = changed_at(agent.id) if unreadable is None else None
        if at is not None:
            result["restart"] = app_behind(agent, at) is not None
        return result
    result["config"]["drift"], result["config"]["error"] = drift(agent, record)
    if agent.check is not None and not result["config"]["error"]:
        result["config"]["error"] = agent.check() or None
    result["restart"] = app_behind(agent, changed_at(agent.id)) is not None
    return result
