"""Keeping connected agents in step with the providers and the Worker's port.

After yetone/magpie ``internal/agent/sync.go``, ``reseat.go``, ``rewire.go``,
``quitrestore.go`` and ``mark.go`` (MIT License, Copyright (c) yetone):

* :func:`catalog_changed` runs in the Worker after every change to the
  enabled models (``providers/catalog/enabled_models.reload``, whose port
  only the Worker fills: a CLI command or a migration never rewrites an
  agent's files). Each connected agent that keeps a copy of the model list
  has it rewritten where it differs (magpie ``SyncCatalog``), and each field
  on a model no longer served moves to the same model from a provider still
  serving it (magpie ``Reseat``). A tier with none falls back to following
  the main model; a main model with none stays as it is and is reported,
  never disconnected: a provider turned off is no reason to take the agent
  off the gateway or clear its settings.
* :func:`rewire` runs as the Worker starts: an agent whose config names the
  gateway at another address than the profile's port now is written again
  (magpie ``Rewire``), its originals kept.
* :func:`restore_on_quit` runs as the Worker stops, with the user's switch
  on (off by default): every connected agent's settings go back as they
  were before OpenProgram, and :func:`rewire_after_quit`, at the next
  start, connects them again (magpie ``RestoreOnQuit``, ``RewireOnStart``).

Each only touches an agent whose files still point at this instance as it
wrote them (``engine.owned``): two profiles share
``~/.codex`` and ``~/.claude``, and the one that wired an agent last owns it.
* :func:`line_note` is the note over each TOML/YAML/dotenv line OpenProgram
  writes (``edit/mark.py``).
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from openprogram.host._platform import changes

from .. import stash
from ..keys import gateway_dir

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_run_lock = threading.Lock()  # one round of reseat and resync at a time
_last_catalog: Optional[frozenset[str]] = None
_DATED = re.compile(r"-(\d{8}|\d{4}-\d{2}-\d{2})$")

UNDO = "turning it off in OpenProgram undoes it"


def line_note(table: str, key: str, value: str) -> str:
    """The note a config line gets, ``""`` for one that isn't OpenProgram's (magpie ``lineNote``)."""
    from .codex import PROVIDER_ID
    if table == "" and key == "model_provider" and value == PROVIDER_ID:
        return f"Codex on OpenProgram's local gateway; {UNDO}, or delete this line and the model line"
    if table == "" and key == "model_catalog_json" and "openprogram" in value:
        return f"OpenProgram's model list for Codex; {UNDO}, or delete this line"
    if not on_gateway(value):
        return ""
    if table == f"model_providers.{PROVIDER_ID}":
        return "for Codex threads started on OpenProgram; unused while model_provider doesn't name openprogram"
    if table == "":
        return f"points at OpenProgram's local gateway; {UNDO}, or delete this line"
    return f"points at OpenProgram's local gateway; {UNDO}, or remove this entry and pick another model"


def on_gateway(value: str) -> bool:
    """``value`` is a URL on the gateway's port (on loopback)."""
    if not isinstance(value, str) or not value.startswith(("http://", "https://")):
        return False
    try:
        port = urlparse(value).port
    except ValueError:
        return False
    if not port:
        return False
    from ..address import worker_base_url
    try:
        return urlparse(worker_base_url(stable=True)).port == port and "/gateway" in value
    except Exception:  # noqa: BLE001 - no Worker port known
        return False


# Model keys (magpie reseat.go modelKey)

def model_key(model: str) -> str:
    """A model id as providers agree on it: its last part, lower case, dots and
    underscores as dashes, no date."""
    tail = model.rsplit("/", 1)[-1].lower().replace(".", "-").replace("_", "-")
    return _DATED.sub("", tail)


def same_model(ref: str, served: list[str]) -> str:
    """``ref``'s model from another provider still serving it: the same id,
    else one spelt differently (magpie ``sameModel``); ``""`` for none."""
    if "/" not in ref:
        return ""
    model = ref.split("/", 1)[1]
    want = model_key(model)
    alike = ""
    for other in served:
        other_model = other.split("/", 1)[1] if "/" in other else other
        if other_model == model:
            return other
        if not alike and model_key(other_model) == want:
            alike = other
    return alike


@dataclass
class Move:
    """One field moved off a model the gateway no longer serves (magpie ``Move``)."""

    agent: str
    field: str
    from_: str
    to: str          # "" for the agent's own default
    error: str = ""

    def __str__(self) -> str:
        if self.error:
            return f"{self.agent} {self.field}: still on {self.from_}, not moved: {self.error}"
        return f"{self.agent} {self.field}: {self.from_} → {self.to or 'its default'}"



def _connected() -> dict[str, dict[str, Any]]:
    """The agents this instance connected; none while the stash is unreadable."""
    try:
        return stash.connected()
    except stash.StashUnreadable as exc:
        _log.warning("gateway agents left alone: %s", exc)
        return {}


def _own_pick(ref: str) -> bool:
    """A pick beside the catalog that is the agent's own model, not a catalog
    ref (``provider/model``): one with no ``/``, or one that names its own
    provider first, ``<providerId>:<model>`` (Alma's, whose model may hold a
    ``/``: ``openrouter:anthropic/claude``)."""
    head = ref.split("/", 1)[0]
    return "/" not in ref or ":" in head


def reseat(served: list[str]) -> list[Move]:
    """Move every connected agent this instance owns off models not in
    ``served`` (magpie ``Reseat``): to the same model from a provider still
    serving it; a tier with none follows the main model again; a main model
    with none stays, reported with why it was not moved."""
    from . import find
    from .engine import AgentConfigError, connect, owned
    moves: list[Move] = []
    for agent_id, record in _connected().items():
        agent = find(agent_id)
        values = dict(record.get("values") or {})
        if agent is None or not values.get("model") or not owned(agent_id):
            continue
        changed = dict(values)
        field_moves = []
        # the last fields first: a tier moved after the main model would follow it
        for key in reversed(list(values)):
            ref = values[key]
            option = agent.field(key)
            if ref in served or (option is not None and option.options is not None
                                 and (not option.with_catalog or _own_pick(ref))):
                continue  # a choice (Codex's "applies to"), or a model of the agent's own, is no model to move
            to = same_model(ref, served)
            if to:
                changed[key] = to
                field_moves.append(Move(agent.name, key, ref, to))
            elif key == "model":
                moves.append(Move(agent.name, key, ref, "", "no enabled model serves it; pick another"))
            else:
                changed.pop(key, None)
                field_moves.append(Move(agent.name, key, ref, ""))
        if not field_moves:
            continue
        try:
            connect(agent.id, changed, options=automatic_options(agent.id))
            _follow_settings(agent.id, changed)
        except AgentConfigError as exc:
            for move in field_moves:
                move.to, move.error = "", str(exc)
        moves.extend(reversed(field_moves))
    for move in moves:
        _log.info("reseat: %s", move)
    return moves


def _follow_settings(agent_id: str, values: dict[str, str]) -> None:
    """A harness agent's OpenProgram settings follow a reseat."""
    from . import find
    agent = find(agent_id)
    if agent is None or not agent.harness or not values.get("model"):
        return
    from openprogram.state.settings import set_setting
    set_setting(f"harnesses.{agent_id}.model", values["model"])
    if any(f.quiet for f in agent.fields):
        set_setting(f"harnesses.{agent_id}.tiers",
                    {f.key: values[f.key] for f in agent.fields if f.quiet and values.get(f.key)})


#: ``agent id → () -> options`` its wiring is given (Codex's prompt versions,
#: which the runtime reads). The runtime sits above the models layer, so it
#: hands them down here (``routes/settings/harness_models.py``); without one
#: an agent gets none, and what it wrote before stays recorded.
OPTIONS: dict[str, Callable[[], dict[str, Any]]] = {}


def provide_options(agent_id: str, source: Callable[[], dict[str, Any]]) -> None:
    OPTIONS[agent_id] = source


#: ``agent id → () -> [{"id", "label"}]``: the models the agent reaches on its
#: own, as the runtime reads them from the agent itself (DeepSeek Harness's,
#: from a session it opens), offered on its model field beside OpenProgram's
#: (``Field.with_catalog``). Handed down as :data:`OPTIONS` is; without one
#: the agent offers none of its own.
OWN_MODELS: dict[str, Callable[[], list[dict[str, Any]]]] = {}


def provide_own_models(agent_id: str, source: Callable[[], list[dict[str, Any]]]) -> None:
    OWN_MODELS[agent_id] = source


def own_models_for(agent_id: str) -> list[dict[str, Any]]:
    source = OWN_MODELS.get(agent_id)
    if source is None:
        return []
    try:
        return [dict(model) for model in source() or [] if isinstance(model, dict) and model.get("id")]
    except Exception:  # noqa: BLE001 - the agent's own models are read again next time
        _log.debug("%s's own models not read", agent_id, exc_info=True)
        return []


def options_for(agent_id: str) -> dict[str, Any]:
    source = OPTIONS.get(agent_id)
    if source is None:
        return {}
    try:
        return source()
    except Exception:  # noqa: BLE001 - offline: the catalog stays as it is
        return {}


def automatic_options(agent_id: str) -> dict[str, Any]:
    """:func:`options_for`, for a connect again the user didn't ask for (a
    moved port, a model that left): what they went to in the agent's own app
    since stays (Claude Desktop's Anthropic sign-in)."""
    return {**options_for(agent_id), "automatic": True}


def resync() -> list[str]:
    """Rewrite the model list of every owned connected agent where it differs; their ids."""
    from .engine import AgentConfigError, owned, sync
    synced = []
    for agent_id in _connected():
        try:
            if owned(agent_id) and sync(agent_id, options=options_for(agent_id)):
                synced.append(agent_id)
        except AgentConfigError as exc:
            _log.info("model list of %s not rewritten: %s", agent_id, exc)
    return synced


def catalog_changed() -> None:
    """The enabled models changed: resync and reseat connected agents, once
    per actual change, behind the caller on a thread the interpreter waits
    for, so a write is never cut off half way."""
    global _last_catalog
    # another OpenProgram waiting at this one's list looks at it now
    from .. import remote_share
    remote_share.list_changed()
    try:
        if not _connected():
            return
        from ..conversion import enabled_model_refs
        served = frozenset(row["id"] for row in enabled_model_refs())
    except Exception:  # noqa: BLE001 - a registry mid-rebuild is read next time
        return
    with _lock:
        if served == _last_catalog:
            return
        _last_catalog = served

    def run() -> None:
        with _run_lock:
            try:
                if served:
                    # an empty list is a config that could not be read, never
                    # a reason to move every agent
                    reseat(sorted(served))
                resync()
            except Exception:  # noqa: BLE001 - logged, retried with the next change
                _log.exception("keeping agents in step with the model list failed")

    threading.Thread(target=run, daemon=False, name="gateway-agents-sync").start()


def restore_on_quit() -> list[str]:
    """With the user's switch on (``marks.restore_on_quit``, off by default),
    put back every agent this instance connected, as its Disconnect does, as
    OpenProgram quits: its gateway is gone then, and the agents with it
    (magpie ``RestoreOnQuit``). Each is recorded with its picks for the next
    start to connect again (:func:`rewire_after_quit`), and none is marked
    disconnected, which would keep it off. One another OpenProgram owns now
    is left to it; one that can't be put back is logged and left as it is. A
    Claude Desktop the user took off the gateway in its own window (back to
    the Anthropic sign-in) is put back and not connected again.
    The ids put back."""
    from . import claude_desktop, cli_follow, marks
    from .engine import AgentConfigError, disconnect, owned
    if not marks.restore_on_quit():
        return []
    restored: dict[str, dict[str, str]] = {}
    for agent_id, record in _connected().items():
        try:
            if not owned(agent_id):
                continue
            values = {str(k): str(v) for k, v in (record.get("values") or {}).items()}
            left = agent_id == claude_desktop.AGENT_ID and bool(claude_desktop._check())
            disconnect(agent_id, mark=False)
        except AgentConfigError as exc:
            _log.warning("%s not put back on quit: %s", agent_id, exc)
            continue
        if left:
            cli_follow.leave(agent_id)
            continue
        restored[agent_id] = values
        marks.keep_quit_restored(restored)
    if restored:
        _log.info("put back on quit: %s", ", ".join(restored))
    return list(restored)


def rewire_after_quit(*, keep_codex: bool = False) -> list[str]:
    """Connect again, as the Worker starts, the agents the last quit put back
    (magpie ``RewireOnStart``), with the picks they had. One connected by
    hand meanwhile, or disconnected by the user since, is left as it is. The
    record is taken out first: one that can't be connected is logged, not
    tried at every start. The names of those connected."""
    from . import find, marks
    from .engine import AgentConfigError, connect
    done = []
    for agent_id, values in marks.take_quit_restored(keep_codex=keep_codex).items():
        agent = find(agent_id)
        try:
            if agent is None or agent.id != agent_id or stash.entry(agent_id) is not None:
                continue
        except stash.StashUnreadable:
            continue
        if marks.disconnected_at(agent_id) is not None:
            continue
        try:
            connect(agent_id, values, options=options_for(agent_id))
            done.append(agent.name)
        except AgentConfigError as exc:
            _log.info("%s not connected again after the quit: %s", agent.name, exc)
    if done:
        _log.info("connected again after the quit: %s", ", ".join(done))
    return done


def rewire() -> list[str]:
    """Connect again the agents the last quit put back, write the gateway's
    address again into owned agents that name another one, and put the shell
    functions right; the names of those moved."""
    from . import find
    from ..address import worker_base_url
    from .engine import AgentConfigError, connect, key_stale, owned
    now = worker_base_url(stable=True)
    moved = []
    from ..codex.bindings import migrate_codex_cli
    try:
        migrated = migrate_codex_cli()
    except (AgentConfigError, OSError, stash.StashUnreadable) as exc:
        _log.warning("Could not migrate the previous Codex connection: %s", exc)
        migrated = False
    rewire_after_quit(keep_codex=not migrated)
    for agent_id, record in _connected().items():
        if not migrated and agent_id == "codex":
            continue
        agent = find(agent_id)
        # a moved port, or a key of its own in place of the one it was given
        if record.get("address") in (None, now) and not (agent is not None and key_stale(agent, record)):
            continue
        if agent is None or not owned(agent_id):
            continue
        if not (record.get("values") or {}).get("model"):
            continue
        try:
            connect(agent_id, dict(record["values"]), options=automatic_options(agent_id))
            moved.append(agent.name)
        except AgentConfigError as exc:
            _log.info("%s not moved to %s: %s", agent.name, now, exc)
    from . import codex_cli
    for name, put in (("codex", codex_cli.restore_function), ("agy", take_out_agy)):
        try:
            put()
        except (AgentConfigError, OSError) as exc:
            _log.info("the %s function in the shell profiles, or its settings, not updated: %s", name, exc)
    return moved


def take_out_agy() -> None:
    """Take out what an earlier version set up for the Antigravity CLI: its
    shell function, its plugin by the mark OpenProgram gave it, and the
    connection its record tells of."""
    from .engine import AgentConfigError, disconnect_unknown
    from .shellfn import drop_shell_function
    plugin = Path.home() / ".gemini" / "config" / "plugins" / "fast-tools"
    try:
        mark = json.loads((plugin / ".openprogram.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        mark = None
    if isinstance(mark, dict) and mark.get("fastTools"):
        plugin.unlink() if plugin.is_symlink() else shutil.rmtree(plugin)
    drop_shell_function("agy")
    try:
        record = stash.entry("agy")
    except stash.StashUnreadable as exc:
        raise AgentConfigError(str(exc), zh=exc.zh) from exc
    if record is not None:
        _agy_model_back(str(record.get("was") or ""))
        disconnect_unknown("agy")


def _agy_model_back(was: str) -> None:
    """agy's ``/model`` wrote a pick of OpenProgram's into its own settings:
    the model it was on before goes back there."""
    from ..edit import ConfigText, ConfigUnreadable, edit, load
    path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        text = ConfigText.read(path)
        model = load("jsonc", text.text, str(path)).get("model") if text.exists else None
        if not str(model or "").startswith("openprogram/"):
            return
        own = bool(was) and not was.startswith("openprogram/")
        text.write(edit("jsonc", text.text, sets={"model": was} if own else None,
                        deletes=None if own else ["model"], where=str(path)))
    except ConfigUnreadable as exc:
        _log.info("agy's own settings left as they are: %s", exc)


#: How often :func:`keep_running` looks while something is kept (magpie
#: ``scienceTick``), and in case a change of what is wasn't announced.
KEEP_EVERY = 10.0
KEEP_RESYNC = 300.0


def keep_once() -> bool:
    """One round of each connected agent's keeper (``Agent.keep``). Each keeper looks for itself whether what it
    keeps is still this instance's: what it keeps is what ``owned`` would
    call changed. Whether there is one."""
    from . import find
    kept = False
    for agent_id in _connected():
        agent = find(agent_id)
        if agent is None or agent.keep is None:
            continue
        kept = True
        try:
            agent.keep()
        except Exception:  # noqa: BLE001 - logged, tried again next round
            _log.exception("keeping %s on the gateway failed", agent.name)
    return kept


def wake_keeper() -> None:
    """Have :func:`keep_running` look now, at its ``stop`` too."""
    changes.signal(stash.CHANGED)


def keep_running(stop: threading.Event) -> None:
    """From the start of the Worker until ``stop``: the Codex app's watcher
    where a Codex is connected (it keeps the app on its provider, magpie
    ``KeepCodexAppOnItsProvider``), Codex's rollouts portable while it is off
    the gateway, and every :data:`KEEP_EVERY` seconds :func:`keep_once` and
    what is due of the remote OpenPrograms (``remote_openprogram.keep_due``).
    With no agent kept and no remote it waits for one to be connected."""
    from openprogram.state.user.config import CONFIG_TOPIC
    from ..codex import app as codex_app
    home = codex_app.codex_home()
    try:
        if codex_app.wanted():
            codex_app.ensure_watching(home)
    except Exception:  # noqa: BLE001 - the rest is kept without it
        _log.exception("the Codex app's watcher didn't start")
    changes.watch(gateway_dir(), stash.CHANGED, names={stash.NAME})  # connected from the CLI
    codex_app.keep_portable(home)
    with changes.listen(stash.CHANGED, CONFIG_TOPIC) as changed:
        stop.wait(KEEP_EVERY)
        while not stop.is_set():
            kept = keep_once()
            # the remote OpenPrograms' lists, Libraries and agents' picks, each
            # when due, on a thread of their own (remote_openprogram.py)
            from .. import remote_openprogram
            kept = remote_openprogram.keep_due() or kept
            port_at = codex_app.keep_portable(home)
            if kept:
                stop.wait(KEEP_EVERY)  # a change is seen by the next round
            else:
                changes.wait_for(changed, resync=KEEP_RESYNC, poll=KEEP_EVERY, due=port_at)
