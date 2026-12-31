"""Machines: the devices OpenProgram reaches, and the one a conversation runs on.

A device is a computer with its own operating system: this computer, an
SSH host, a WSL distribution, a Docker machine, a virtual machine, another computer's own
OpenProgram. It is an id, a name, a switch, and exactly one connection:
how it is reached. The connection's kind is its connection method
(``openprogram.host.machines.kinds``): ``local``, ``ssh``, ``wsl``, ``docker``,
``openprogram`` or ``osworld``.

The device layer knows nothing about what can be done once connected. Each
feature decides that from the method: commands and files
(``openprogram.host.backend``) run through ``local``, ``ssh``, ``wsl`` and
``docker``; ``computer_use`` operates this computer's windows, screen and
browsers through ``local``, a virtual machine's screen through ``osworld``
and another computer through ``openprogram``; ``bash`` and ``agent`` with
``device`` work there too (``programs/tools/paired_computer.py``), and its
conversations are listed here and forwarded there through ``openprogram``
(``peer``).

This computer is built in as ``local``, reached by the method ``local``,
and never stored. Users add more in ``config.json``::

    "machines": {
      "items": [
        {"id": "devbox", "name": "Dev box",
         "connection": {"kind": "ssh", "target": "me@devbox", "workdir": "/srv/app"}},
        {"id": "ubuntu", "name": "Ubuntu",
         "connection": {"kind": "docker", "image": "ubuntu:24.04"}},
        {"id": "lab", "name": "Lab VM",
         "connection": {"kind": "osworld", "url": "http://192.168.64.2:5000"}}
      ]
    }

Two bindings sit on this one registry and stay apart:

* The **environment** is a role: the machine a conversation's commands and
  file tools run on. It needs a method the shell feature runs commands
  through. The conversation's project decides it: a project is a folder on
  one machine (``machine_id`` on the project record), and every
  conversation in it runs on that machine, in that folder. The home
  project is always this computer. A project whose machine was removed,
  switched off or cannot run commands is refused, never replaced by this
  computer.
* The **targets** of ``computer_use`` are listed per turn and chosen per
  call, from what ``computer_use`` offers on each device. Being the
  environment never makes a machine the default target.

Channels are a third axis: a channel decides where a conversation's messages
are mirrored, never where its tools execute.

Design: docs/reference/design/integrations/computer-use/machines-and-targets.html
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import re
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.host._platform.language import Both, chinese_of
from openprogram.host.backend import docker as _docker
from openprogram.host.machines import here, kinds
from openprogram.host.machines.kinds import Kind, KindError
from openprogram.state.user import config as user_config


_log = logging.getLogger(__name__)

LOCAL_ID = "local"
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
# What a stored secret leaves in the configuration file.
SECRET_MARKER = {"secret": True}
# What ``Machine.public`` adds to the connection for display; never stored.
_DISPLAY_KEYS = ("label", "label_zh", "where", "known")
# What an entry holds beside what a client edits: what the computer said of itself, the earlier ids of the
# entry (``also``), whether it has proved itself (``machines.proof``), the rows of credentials it gave
# before, to be ended there (``stale``), whose credential this is in a copied data folder (``copy_of``,
# ``holder``), the key it has proved (``key``) and whether it is the owner's own (``mine``, false included).
_KEPT_KEYS = ("system", "host_id", "host_machine", "host_profile", "proves", "stale", "copy_of", "holder", "key",
              "mine")
# Beside a machine's secrets: credentials it had before of which a copy is not renewed yet.
_OWED = "replaced"
_DEFAULT_PORTS = {"http": 80, "https": 443, "vnc": 5900, "ssh": 22}


class MachineError(ValueError):
    """A request names a machine that is invalid, missing, or cannot do what is asked of it.

    ``code`` and ``machine`` (its name) are set where a client says the reason in its own language:
    a project's machine that is ``removed``, ``switched_off`` or runs ``no_commands``."""

    def __init__(self, message: str = "", *, code: str = "", machine: str = "", zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh
        self.code = code
        self.machine = machine


@dataclass(frozen=True)
class Connection:
    kind: str
    settings: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)

    def get(self, key: str, default: Any = "") -> Any:
        value = self.settings.get(key)
        return default if value in (None, "") else value

    def raw(self) -> dict[str, Any]:
        return {"kind": self.kind, **self.settings}


@dataclass(frozen=True)
class Machine:
    id: str
    name: str
    # How it is reached; its kind is the connection method.
    connection: Optional[Connection] = None
    enabled: bool = True
    # Found without configuration (a booted simulator), never stored.
    discovered: bool = False
    # The system it runs (``windows``, ``macos``, ``linux``), kept from when it last said so; "" unknown.
    system: str = ""
    # The permanent id of the OpenProgram it is (``handshake.host_identity``), kept from when it last said so;
    # "" unknown. It tells that a machine found at another address is this one.
    host_id: str = ""
    # The computer that OpenProgram runs on and its profile there ("" the usual one), as it said them.
    host_machine: str = ""
    host_profile: str = ""
    # The ids of entries merged into this one: each still names it.
    also: tuple[str, ...] = ()
    # The other OpenProgram has proved that it gave the credential, so an address that does not is not it.
    proves: bool = False
    # Rows of earlier credentials that the other OpenProgram may still list.
    stale: tuple[str, ...] = ()
    # The computer that this one's data folder was copied from, when the other OpenProgram knows the credential
    # as that one's: it is not ended there from here.
    copy_of: str = ""
    # The computer and profile that the credential was given to (``peer.holder``); "" from an older version.
    holder: str = ""
    # The other OpenProgram's own key (``host/my_devices/key.py``) once it has proved it, "" until then.
    key: str = ""
    # Whether the owner counts it among their own devices; None when never asked, False for this computer only.
    mine: Optional[bool] = None

    @property
    def method(self) -> str:
        """The connection method's name: ``local``, ``ssh``, ``wsl``, ``docker``, ``openprogram``, ``osworld``."""
        return self.connection.kind if self.connection is not None else ""

    @property
    def kind(self) -> Optional[Kind]:
        """The registered connection method, or None when this installation does not have it loaded."""
        return kinds.get(self.method) if self.connection is not None else None

    @property
    def is_local(self) -> bool:
        """This computer, where the worker and the App run."""
        return self.id == LOCAL_ID

    # The shell feature's answers for this device. ``openprogram.host.backend`` owns which methods run
    # commands and how; these only ask it.

    @property
    def has_shell(self) -> bool:
        return _shell(self) is not None

    @property
    def remote_shell(self) -> bool:
        """Commands run somewhere other than this computer's own shell."""
        return self.has_shell and not self.is_local

    @property
    def remote_files(self) -> bool:
        """File tools must go through the shell, not this computer's disk."""
        shell = _shell(self)
        return bool(shell and shell.remote_files)

    @property
    def instance_scope(self) -> str:
        """``machine`` when there is one of it, ``conversation`` when each conversation gets its own."""
        shell = _shell(self)
        return shell.instance_scope if shell else "machine"

    def instance(self, conversation: Optional[str] = None) -> str:
        """The key of the instance a conversation uses: what state and locks are kept under."""
        if self.instance_scope == "conversation" and conversation:
            return f"{self.id}/{conversation}"
        return self.id

    def where(self) -> str:
        """The detail that tells this connection from another of its method ("me@devbox", an image), or "".

        It is the same in every language; a reader puts it after the method's label.
        """
        kind = self.kind
        if self.connection is None or kind is None or kind.where is None:
            return ""
        return str(kind.where(dict(self.connection.settings)) or "")

    def describe(self) -> str:
        """The connection in English, for the model and the command line: "SSH host me@devbox"."""
        if self.connection is None:
            return ""
        kind = self.kind
        return " ".join(part for part in (kind.label if kind else self.connection.kind, self.where()) if part)

    def public(self) -> dict[str, Any]:
        """The machine as clients read it: secrets stay markers."""
        data: dict[str, Any] = {"id": self.id, "name": self.name, "enabled": self.enabled}
        if self.connection is not None:
            kind = self.kind
            raw = self.connection.raw()
            for key in (kind.secrets() if kind is not None else ()):
                if key in raw:
                    raw[key] = dict(SECRET_MARKER)
            data["connection"] = {**raw, "label": kind.label if kind else self.connection.kind,
                                  "label_zh": (kind.label_zh or kind.label) if kind else self.connection.kind,
                                  "where": self.where(), "known": kind is not None}
        if self.system:
            data["system"] = self.system
        if self.host_id:
            data["host_id"] = self.host_id
        if self.host_profile:
            data["host_profile"] = self.host_profile
        if self.also:
            data["also"] = list(self.also)
        if self.copy_of:
            data["copy_of"] = self.copy_of
        if self.mine is not None:
            data["mine"] = self.mine
        if self.discovered:
            data["discovered"] = True
        return data


def _shell(machine: Machine):
    from openprogram.host.backend import shell_for
    return shell_for(machine)


# ---- configuration -----------------------------------------------------------


def _section(cfg: Optional[dict[str, Any]]) -> dict[str, Any]:
    section = user_config.read_config_value("machines") if cfg is None else cfg.get("machines")
    return section if isinstance(section, dict) else {}


def _connection(raw: Any) -> Optional[Connection]:
    """A stored connection, kept as written: an unknown method is carried, never dropped."""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip().lower()
    if not kind:
        return None
    return Connection(kind, {key: value for key, value in raw.items() if key != "kind"})


def _local() -> Machine:
    return Machine(LOCAL_ID, "This computer", Connection("local"), system=here.own_system())


def _texts(raw: Any) -> tuple[str, ...]:
    return tuple(item for item in raw if isinstance(item, str) and item) if isinstance(raw, list) else ()


def _from_item(raw: Any) -> Optional[Machine]:
    if not isinstance(raw, dict):
        return None
    machine_id = str(raw.get("id") or "").strip()
    if not _ID_RE.match(machine_id) or machine_id == LOCAL_ID:
        return None
    connection = _connection(raw.get("connection"))
    if connection is None:
        return None
    return Machine(machine_id, str(raw.get("name") or machine_id).strip() or machine_id, connection,
                   enabled=raw.get("enabled") is not False, system=here.system_name(raw.get("system")),
                   host_id=str(raw.get("host_id") or ""), host_machine=str(raw.get("host_machine") or ""),
                   host_profile=str(raw.get("host_profile") or ""), also=_texts(raw.get("also")),
                   proves=raw.get("proves") is True, stale=_texts(raw.get("stale")),
                   copy_of=str(raw.get("copy_of") or ""), holder=str(raw.get("holder") or ""),
                   key=str(raw.get("key") or ""), mine=raw["mine"] if isinstance(raw.get("mine"), bool) else None)


def list_machines(cfg: Optional[dict[str, Any]] = None) -> list[Machine]:
    """This computer first, then the configured machines in their order, switched-off ones included."""
    section = _section(cfg)
    items: list[Machine] = [_local()]
    seen = {LOCAL_ID}
    for raw in section.get("items") or []:
        machine = _from_item(raw)
        if machine is not None and machine.id not in seen:
            items.append(machine)
            seen.add(machine.id)
    return items


def get_machine(machine_id: Optional[str], cfg: Optional[dict[str, Any]] = None) -> Optional[Machine]:
    """The machine with this id, or the one that the machine with this id became part of (``merge_machines``)."""
    if not machine_id:
        return None
    known = list_machines(cfg)
    return next((machine for machine in known if machine.id == machine_id), None) or next(
        (machine for machine in known if machine_id in machine.also), None)


def canonical_id(machine_id: str) -> str:
    """The id its machine has now; an id that names none stays as it is. Two ids are compared by this."""
    machine = get_machine(machine_id)
    return machine.id if machine is not None else machine_id


def _ids(cfg: Optional[dict[str, Any]] = None) -> set[str]:
    """Every id that names a machine, earlier ones included."""
    return {machine_id for machine in list_machines(cfg) for machine_id in (machine.id, *machine.also)}


def local_machine(cfg: Optional[dict[str, Any]] = None) -> Machine:
    return _local()


def discovered_machines(cfg: Optional[dict[str, Any]] = None) -> list[Machine]:
    """Machines the methods find without configuration (a booted simulator), never stored.

    A method's ``discover()`` may cost a process or two, so this is asked
    where a list is built for a person or a turn, not on every tool call.
    A discovered machine whose id a configured one already uses is left out.
    """
    taken = _ids(cfg)
    found: list[Machine] = []
    for kind in kinds.all_kinds():
        if kind.discover is None:
            continue
        try:
            machines = list(kind.discover())
        except Exception:
            _log.warning("discovery by the method %s failed", kind.name, exc_info=True)
            continue
        for machine in machines:
            if machine.id in taken:
                continue
            taken.add(machine.id)
            found.append(dataclasses.replace(machine, discovered=True))
    return found


def usable_as_environment(machine: Optional[Machine]) -> bool:
    """A conversation can run on it: it is switched on and the shell feature runs commands through its method."""
    return bool(machine and machine.enabled and machine.has_shell)


def list_environments(cfg: Optional[dict[str, Any]] = None) -> list[Machine]:
    """The machines a project can be on, this computer first."""
    return [machine for machine in list_machines(cfg) if usable_as_environment(machine)]


def get_environment(machine_id: Optional[str], cfg: Optional[dict[str, Any]] = None) -> Optional[Machine]:
    machine = get_machine(machine_id, cfg)
    return machine if usable_as_environment(machine) else None


# ---- secrets -------------------------------------------------------------------


def _secrets_path(machine_id: str):
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "auth" / "machines" / f"{machine_id}.json"


def _read_secrets(machine_id: str) -> dict[str, str]:
    try:
        data = json.loads(_secrets_path(machine_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_secrets(machine_id: str, values: dict[str, str]) -> None:
    from openprogram.state.files.private import _private_atomic_write
    path = _secrets_path(machine_id)
    if not values:
        with contextlib.suppress(OSError):
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
    data = json.dumps(values).encode("utf-8")
    _private_atomic_write(path, lambda handle: handle.write(data), root=path.parent)


def secret(machine: Machine, key: str) -> str:
    """A secret setting of the machine's connection, read from the state directory's ``auth/machines``."""
    return str(_read_secrets(machine.id).get(key) or "")


def owed(machine: Machine) -> list[str]:
    """Credentials the machine had before of which a copy could not be renewed: they are not ended yet."""
    return secret(machine, _OWED).split()


def _with_owed(values: dict[str, str], tokens: list[str]) -> dict[str, str]:
    rest = {key: value for key, value in values.items() if key != _OWED}
    return {**rest, _OWED: " ".join(dict.fromkeys(tokens))} if tokens else rest


def owe(machine: Machine, tokens: list[str]) -> None:
    _write_secrets(machine.id, _with_owed(_read_secrets(machine.id), tokens))


# ---- changes -------------------------------------------------------------------


def _stored_item(machine_id: str) -> dict[str, Any]:
    section = _section(None)
    for raw in section.get("items") or []:
        if isinstance(raw, dict) and raw.get("id") == machine_id:
            return raw
    return {}


def _normalize_connection(raw: dict[str, Any], stored: Any,
                          held: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    """The connection to store, and its secrets, from what a client sent.

    A secret setting left out or sent back as the marker keeps the stored
    value. A connection whose method this process does not have loaded is
    kept exactly as stored when the client sends it back unchanged, so a
    process that knows fewer methods never rewrites what another wrote.
    """
    kind_name = str(raw.get("kind") or "").strip().lower()
    kind = kinds.get(kind_name)
    # A client may send back what ``Machine.public`` added for display.
    own = set((kind.settings.get("properties") or {}) if kind is not None else ())
    raw = {key: value for key, value in raw.items() if key not in _DISPLAY_KEYS or key in own}
    if kind is None and isinstance(stored, dict) and str(stored.get("kind") or "").lower() == kind_name:
        unchanged = {key: value for key, value in raw.items() if value != SECRET_MARKER} == \
            {key: value for key, value in stored.items() if value != SECRET_MARKER}
        if unchanged:
            return dict(stored), dict(held)
    if kind is not None and kind.local_only:
        raise MachineError(f"{kind.label} is how this computer is reached; another machine cannot use it",
                           zh=f"“{kind.label_zh or kind.label}”是这台电脑自己的连接方式，其他机器不能使用")
    hidden = kind.secrets() if kind is not None else ()
    full = {key: value for key, value in raw.items() if key not in hidden}
    for key in hidden:
        value = raw.get(key)
        if isinstance(value, str) and value:
            full[key] = value
        elif value in (None, "", SECRET_MARKER) and held.get(key):
            full[key] = held[key]
    try:
        stored_now = kinds.validated(full)
    except KindError as exc:
        raise MachineError(str(exc), zh=chinese_of(exc)) from None
    secrets: dict[str, str] = {}
    for key in hidden:
        value = stored_now.get(key)
        if isinstance(value, str) and value:
            secrets[key] = value
            stored_now[key] = dict(SECRET_MARKER)
    return stored_now, secrets


def _normalize_payload(payload: dict[str, Any], held: dict[str, str],
                       stored: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """The item to store and the secrets to keep beside it, from what a client sent."""
    machine_id = str(payload.get("id") or "").strip().lower()
    if machine_id == LOCAL_ID:
        raise MachineError("'local' is this computer; it is built in and cannot be changed",
                           zh="local 是这台电脑，它是内置的，不能修改")
    if not _ID_RE.match(machine_id):
        raise MachineError("id must be 1-48 characters: lowercase letters, digits, '-' or '_'",
                           zh="id 必须有 1 到 48 个字符，只能包含小写字母、数字、- 和 _")
    item: dict[str, Any] = {"id": machine_id, "name": str(payload.get("name") or "").strip() or machine_id}
    if payload.get("enabled") is False:
        item["enabled"] = False
    raw = payload.get("connection")
    if raw in (None, "", {}):
        raise MachineError("a machine needs a connection: how it is reached (ssh, docker, osworld, ...)",
                           zh="机器需要一个 connection，说明如何连接它（ssh、docker、osworld 等）")
    if not isinstance(raw, dict):
        raise MachineError("connection must be an object with a kind", zh="connection 必须是带有 kind 的对象")
    item["connection"], secrets = _normalize_connection(raw, stored.get("connection"), held)
    return item, secrets


def _keep(item: dict[str, Any], stored: dict[str, Any]) -> None:
    """Take over from the stored entry what a client does not edit; what a computer said of itself only while
    it is reached the same way."""
    same = item["connection"].get("kind") == (stored.get("connection") or {}).get("kind")
    item.update({key: stored[key] for key in (*(_KEPT_KEYS if same else ()), "also") if _says(stored, key)})


def _says(raw: dict[str, Any], key: str) -> bool:
    """Whether an entry says something under ``key``: of ``mine``, "no" is an answer too."""
    return bool(raw.get(key)) or key == "mine" and raw.get(key) is False


def _writable(cfg: dict[str, Any]) -> dict[str, Any]:
    section = cfg.get("machines")
    if not isinstance(section, dict):
        section = cfg["machines"] = {}
    if not isinstance(section.get("items"), list):
        section["items"] = []
    return section


def new_machine_id(name: str) -> str:
    """An id for a machine added without one: its name in id form, made unique."""
    base = re.sub(r"[^a-z0-9_-]+", "-", str(name or "").strip().lower()).strip("-_")[:40] or "machine"
    taken = _ids() | {machine.id for machine in _discovered_safely()}
    candidate, number = base, 2
    while candidate in taken:
        candidate, number = f"{base}-{number}", number + 1
    return candidate


def _normal_address(address: Any) -> str:
    """An address as two machines' addresses are compared: lower-case, without scheme, path or a default port,
    and every loopback spelling the same."""
    text = str(address or "").strip().lower()
    if not text:
        return ""
    parts = urlsplit(text if "://" in text else f"//{text}")
    try:
        port = parts.port
    except ValueError:
        port = None
    host = parts.hostname or text
    if port is None and parts.scheme in _DEFAULT_PORTS:
        port = _DEFAULT_PORTS[parts.scheme]
    if here.is_loopback(host):
        host = "localhost"
    return f"{host}:{port}" if port is not None else host


def connection_address(machine: Machine) -> str:
    """The screen a machine's connection reaches, as its method says, normalized; "" when it does not say."""
    kind = machine.kind
    if machine.connection is None or kind is None or kind.address is None:
        return ""
    try:
        return _normal_address(kind.address(dict(machine.connection.settings)))
    except Exception:
        return ""


def _refuse_shared_screen(machine_id: str, item: dict[str, Any]) -> None:
    """Two machines may not share one screen address: they would be one screen with two names."""
    raw = item.get("connection")
    if not isinstance(raw, dict):
        return
    kind = kinds.get(str(raw.get("kind") or ""))
    if kind is None or kind.address is None:
        return
    address = _normal_address(kind.address({key: value for key, value in raw.items() if key != "kind"}))
    if not address:
        return
    for other in list_machines():
        if other.id != machine_id and address == connection_address(other):
            raise MachineError(f"Refused: machine {other.id!r} already has the screen address {address}, and two "
                               "machines may not share one screen address.",
                               zh=f"已拒绝：机器 {other.id!r} 已经使用屏幕地址 {address}，两台机器不能使用同一个屏幕地址。")


def _admit(item: dict[str, Any], secrets: dict[str, str]) -> None:
    """Ask the connection's method whether it reaches this computer, which is built in and never added again."""
    raw = item.get("connection")
    kind = kinds.get(str(raw.get("kind") or "")) if isinstance(raw, dict) else None
    if kind is None or kind.admit is None:
        return
    settings = {key: value for key, value in raw.items() if key != "kind" and value != SECRET_MARKER}
    settings.update(secrets)
    try:
        kind.admit(settings)
    except KindError as exc:
        raise MachineError(str(exc), zh=chinese_of(exc)) from None


def save_machine(payload: dict[str, Any]) -> Machine:
    """Create or replace one machine (matched by id). Its id never changes; only its name is edited.

    A payload without an id adds a machine, with an id made from its name.
    A machine that is this computer under another name is refused: an SSH
    target that resolves here, a screen another machine already has, a
    screen that shows this computer's own display.
    """
    if not str(payload.get("id") or "").strip():
        if not str(payload.get("name") or "").strip():
            raise MachineError("a machine needs a name", zh="机器需要一个名称")
        payload = {**payload, "id": new_machine_id(payload["name"])}
    machine_id = str(payload.get("id") or "").strip().lower()
    known = _ID_RE.match(machine_id) is not None
    held = _read_secrets(machine_id) if known else {}
    item, secrets = _normalize_payload(payload, held, _stored_item(machine_id) if known else {})
    if any(found.id == item["id"] for found in _discovered_safely()):
        raise MachineError(f"{item['id']!r} is the name of a discovered device; choose another id",
                           zh=f"{item['id']!r} 是一台自动发现的设备的名称，请选择其他 id")
    _refuse_shared_screen(item["id"], item)
    _admit(item, secrets)

    def mutate(cfg: dict[str, Any]) -> None:
        owner = get_machine(item["id"], cfg)
        if owner is not None and owner.id != item["id"]:
            raise MachineError(f"{item['id']!r} is an earlier id of machine {owner.id!r}; choose another id",
                               zh=f"{item['id']!r} 是机器 {owner.id!r} 以前的 id，请选择其他 id")
        section = _writable(cfg)
        _keep(item, next((raw for raw in section["items"]
                          if isinstance(raw, dict) and raw.get("id") == item["id"]), {}))
        kept = [raw for raw in section["items"] if not (isinstance(raw, dict) and raw.get("id") == item["id"])]
        position = next((index for index, raw in enumerate(section["items"])
                         if isinstance(raw, dict) and raw.get("id") == item["id"]), len(kept))
        kept.insert(position, item)
        section["items"] = kept

    cfg = user_config.update_config(mutate)
    _write_secrets(item["id"], _with_owed(secrets, held.get(_OWED, "").split()))
    machine = get_machine(item["id"], cfg)
    assert machine is not None
    if not machine.enabled:
        _remove_instances_later(machine.id)
    return machine


def change_entry(machine_id: str, change: Callable[[dict[str, Any]], None]) -> None:
    """Apply ``change`` to a machine's stored entry as it is on disk now."""
    def mutate(cfg: dict[str, Any]) -> None:
        for raw in _writable(cfg)["items"]:
            if isinstance(raw, dict) and raw.get("id") == machine_id:
                change(raw)
                for key in _KEPT_KEYS:
                    if not _says(raw, key):
                        raw.pop(key, None)

    user_config.update_config(mutate)


def note_host(machine_id: str, *, name: str = "", system: str = "", host_id: str = "", host_machine: str = "",
              host_profile: str = "") -> bool:
    """Keep what a machine said about itself, so it shows while it is away too. Its name replaces the stored
    one only where the caller found that nobody chose it. True when something changed."""
    stored = _stored_item(machine_id)
    fresh = {key: value for key, value in (("name", name.strip()), ("system", here.system_name(system)),
                                           ("host_id", host_id.strip())) if value}
    if host_id.strip():
        fresh.update(host_machine=host_machine, host_profile=host_profile)
    if not stored or all((stored.get(key) or "") == value for key, value in fresh.items()):
        return False
    change_entry(machine_id, lambda raw: raw.update(fresh))
    return True


# Told ``(the old one, the new one, the computer's addresses)`` when the credential for another OpenProgram is
# replaced, before the old one is ended there: the layers above that kept a copy put the new one in its place.
# The old one is "" for a computer that had no entry; its addresses are given when it was just paired.
credential_listeners: list[Callable[[str, str, list[str]], None]] = []


def credential_replaced(old: str, new: str, routes: list[str] | None = None) -> bool:
    """False when a copy was not renewed, so the old credential must not end yet (``owe``)."""
    done = True
    if old == new:
        return done
    for listener in list(credential_listeners):
        try:
            listener(old, new, routes or [])
        except Exception:
            _log.warning("a copy of a replaced credential was not renewed", exc_info=True)
            done = False
    return done


#: Held while the entry of another OpenProgram is made, renewed or merged, so two at once do not lose a credential.
pairing_lock = threading.Lock()


def merge_machines(keep: str, gone: str, *, credential_of: str = "", said: str = "") -> Machine:
    """Make one entry of two that lead to the same OpenProgram; returns it.

    The entry ``keep`` keeps its id and place, and the id ``gone`` names it
    from then on (``also``), so what was written down under either still
    works. It has the addresses of both, the credential of ``credential_of``
    (the one that has just worked; ``keep`` when left out) and the name a
    person typed: one that is neither read off an address nor ``said``, the
    computer's own. The other credential is only noted (``stale``);
    ``peer.end_stale`` ends it with the kept one.
    """
    from openprogram.host.machines import peer

    with pairing_lock:
        kept, other = get_machine(keep), get_machine(gone)
        if kept is None or other is None:
            raise MachineError(f"unknown machine {(gone if kept else keep)!r}", zh=f"没有机器 {(gone if kept else keep)!r}")
        if kept.id == other.id:
            return kept  # Merged already.
        if not (peer.is_paired(kept) and peer.is_paired(other)):
            raise MachineError("only two pairings with one OpenProgram become one device",
                               zh="只有与同一个 OpenProgram 的两次配对才能合并为一台设备")
        worked, replaced = (other, kept) if canonical_id(credential_of) == other.id else (kept, other)
        token, old = secret(worked, "token"), secret(replaced, "token")
        routes = peer.routes_of({"routes": [*peer.routes_of(worked.connection.settings),
                                            *peer.routes_of(replaced.connection.settings)]})
        # A credential in a copied data folder is the other computer's, which goes on using it.
        stale = sorted({row for machine in (kept, other) if not peer.is_copied(machine)
                        for row in (*machine.stale, *peer.rows_of(machine))} - {peer.own_row(worked)})

        # A name a person typed, else the one the computer said, else one read off an address.
        def worth(machine: Machine) -> int:
            return 1 if machine.name == said else 0 if peer.named_by_address(machine) else 2

        named = max((kept, other), key=worth)
        # A computer that has lost its data has a new key, which is seen at its next connection.
        proved = worked.key or (replaced.key if peer.same_id(worked, replaced) or not worked.host_id else "")
        told = worked if worked.host_id else replaced

        def mutate(cfg: dict[str, Any]) -> None:
            section = _writable(cfg)
            raws = {raw["id"]: raw for raw in section["items"] if isinstance(raw, dict) and raw.get("id")}
            if kept.id not in raws or other.id not in raws:
                raise MachineError("one of the two devices was removed", zh="两台设备中有一台已被移除")
            raw = raws[kept.id]
            connection = {**raws[worked.id]["connection"], "url": routes[0], "routes": routes[1:],
                          "device_id": peer.own_row(worked)}
            if not routes[1:]:
                del connection["routes"]
            raw.update(name=named.name, connection=connection, stale=stale, proves=worked.proves,
                       copy_of=worked.copy_of, holder=worked.holder, key=proved,
                       mine=worked.mine if worked.mine is not None else replaced.mine,
                       system=worked.system or replaced.system, host_id=told.host_id,
                       host_machine=told.host_machine, host_profile=told.host_profile,
                       also=list(dict.fromkeys([*kept.also, other.id, *other.also])))
            if kept.enabled or other.enabled:
                raw.pop("enabled", None)
            for key in _KEPT_KEYS:
                if not _says(raw, key):
                    raw.pop(key, None)
            section["items"] = [item for item in section["items"] if item is not raws[other.id]]

        left = [*owed(kept), *owed(other)]
        if not credential_replaced(old, token):
            left.append(old)
        # The kept entry has a credential that works at every moment: first that, then the entries, then the
        # file of the other one goes. The copies are renewed before: once the entry is written the old one ends.
        _write_secrets(kept.id, _with_owed(_read_secrets(worked.id), left))
        cfg = user_config.update_config(mutate)
        _write_secrets(other.id, {})
    machine = get_machine(kept.id, cfg)
    assert machine is not None
    return machine


def _discovered_safely() -> list[Machine]:
    try:
        return discovered_machines()
    except Exception:
        return []


def delete_machine(machine_id: str, *, wait: bool = False) -> None:
    """Remove a machine; its instances go too, in the background unless ``wait`` (a CLI process would
    exit before a background removal ends)."""
    if machine_id == LOCAL_ID:
        raise MachineError("'local' is this computer; it is built in and cannot be removed",
                           zh="local 是这台电脑，它是内置的，不能移除")
    machine_id = canonical_id(machine_id)

    def mutate(cfg: dict[str, Any]) -> None:
        section = _writable(cfg)
        section["items"] = [raw for raw in section["items"]
                            if not (isinstance(raw, dict) and raw.get("id") == machine_id)]

    user_config.update_config(mutate)
    _write_secrets(machine_id, {})
    if wait:
        remove_instances(machine=machine_id)
    else:
        _remove_instances_later(machine_id)


def set_enabled(machine_id: str, enabled: bool, *, wait: bool = False) -> Machine:
    """Switch a machine on or off. Off, no feature uses it and no conversation starts on it; its
    instances go, in the background unless ``wait``."""
    if machine_id == LOCAL_ID:
        raise MachineError("this computer cannot be switched off", zh="不能关闭这台电脑")
    if get_machine(machine_id) is None:
        raise MachineError(f"unknown machine {machine_id!r}", zh=f"没有机器 {machine_id!r}")
    machine_id = canonical_id(machine_id)

    def mutate(cfg: dict[str, Any]) -> None:
        section = _writable(cfg)
        for raw in section["items"]:
            if isinstance(raw, dict) and raw.get("id") == machine_id:
                if enabled:
                    raw.pop("enabled", None)
                else:
                    raw["enabled"] = False

    machine = get_machine(machine_id, user_config.update_config(mutate))
    assert machine is not None
    if not enabled:
        if wait:
            remove_instances(machine=machine_id)
        else:
            _remove_instances_later(machine_id)
    return machine


# Run first when a machine is switched off or removed (``machine``) and when a conversation is deleted
# (``conversation``), as ``releaser(machine=..., conversation=...)``: the layers above that keep state
# for a machine or a conversation let running calls finish and close it. Filled by those layers when they
# load (``computer_use`` closes its providers); the host imports none of them.
releasers: list[Callable[..., None]] = []
# How long a machine switched off or removed waits for the commands running on it: the bound an action
# call of ``computer_use`` has, so nothing a call started outlives the removal.
RELEASE_WAIT = 300.0


def remove_instances(*, machine: Optional[str] = None, conversation: Optional[str] = None) -> None:
    """Release what a machine or a conversation holds, then remove the shell feature's instances scoped to
    the conversation, by their labels.

    Asked when a conversation is deleted, and when a machine is deleted or
    switched off; it finds them whether or not the machine is still configured.
    It may wait for running calls, so it runs off the caller's thread.
    """
    if not machine and not conversation:
        return
    if machine and _back(machine):
        return
    for release in list(releasers):
        try:
            release(machine=machine, conversation=conversation)
        except Exception:
            _log.warning("releasing %s failed", machine or conversation, exc_info=True)
    from openprogram.host.backend import SHELLS, wait_idle
    if machine:
        # Commands already running on it finish first; ``current_environment`` refuses new ones meanwhile.
        if not wait_idle(machine, RELEASE_WAIT):
            _log.warning("commands on machine %s still ran after %.0f s; its instances are removed anyway",
                         machine, RELEASE_WAIT)
        if _back(machine):
            # Switched on or added again while its commands finished: what runs now on it is in use.
            return
        methods = list(SHELLS)
    else:
        # A conversation has instances only on a machine configured now (a machine's removal took its
        # own): no ``docker ps`` per conversation for someone without a Docker machine.
        methods = sorted({m.method for m in list_machines() if m.method in SHELLS})
    for method in methods:
        remove = SHELLS[method].remove_instances
        if remove is None:
            continue
        try:
            remove(machine, conversation)
        except Exception:
            _log.warning("removing the %s instances of %s failed", method, machine or conversation,
                         exc_info=True)


def _back(machine_id: str) -> bool:
    """The machine is configured and on again: a removal asked before is stale."""
    machine = get_machine(machine_id)
    return machine is not None and machine.enabled


def _remove_instances_later(machine_id: str) -> None:
    """Remove a machine's instances in the background: a container can take seconds to stop."""
    threading.Thread(target=remove_instances, kwargs={"machine": machine_id},
                     name=f"remove-instances-{machine_id}", daemon=True).start()


def _not_an_environment(machine: Machine) -> Both:
    if not machine.enabled:
        return Both(f"machine {machine.id!r} is switched off", "它已关闭")
    if machine.kind is None:
        return Both(f"machine {machine.id!r} uses a connection method this installation does not have ({machine.method})",
                    f"当前安装不支持它的连接方式 {machine.method}")
    return Both(f"machine {machine.id!r} is reached through {machine.kind.label}, which runs no commands",
                f"它通过“{machine.kind.label_zh or machine.kind.label}”连接，不能运行命令")


# ---- projects --------------------------------------------------------------


def _project_for_session(session_id: Optional[str]):
    """The session's project record, the home project when it names none; None outside a store."""
    try:
        from openprogram.state.store.project import project_store as projects
        if session_id:
            found = projects.project_for_session(session_id)
            if found is not None:
                return found
        return projects.get_project(projects.DEFAULT_PROJECT_ID)
    except Exception:
        return None


def project_machine_id(project) -> str:
    """The machine a project's folder is on: ``local`` for the home project and for a record that names none."""
    if project is None or getattr(project, "is_default", False):
        return LOCAL_ID
    return str(getattr(project, "machine_id", "") or "").strip() or LOCAL_ID


def resolve_for_project(project) -> Machine:
    """The machine a project's conversations run on.

    Raises :class:`MachineError` when the project names a machine that was
    removed, switched off or cannot run commands: running its commands
    somewhere else would be worse than refusing.
    """
    machine_id = project_machine_id(project)
    if machine_id == LOCAL_ID:
        return local_machine()
    return _pinned(machine_id, f"project {getattr(project, 'name', '') or machine_id!r}")


def resolve_for_session(session_id: Optional[str]) -> Machine:
    """The machine a session's commands and file tools run on: its project's."""
    return resolve_for_project(_project_for_session(session_id))


def _pinned(machine_id: str, owner: str) -> Machine:
    """A project's machine as configured now; refused when it cannot run commands."""
    machine = get_machine(machine_id)
    if machine is None:
        raise MachineError(
            f"{owner} is on machine {machine_id!r}, which no longer exists. "
            "Add it back in Settings > Devices.", code="removed", machine=machine_id,
            zh=f"这个对话的项目在机器 {machine_id} 上，但该机器已被移除。请在“设置 → 设备”中重新添加。")
    if not usable_as_environment(machine):
        why = _not_an_environment(machine)
        raise MachineError(
            f"{owner} is on machine {machine_id!r}, but {why}. "
            "Change it in Settings > Devices.",
            code="no_commands" if machine.enabled else "switched_off", machine=machine.name,
            zh=f"这个对话的项目在机器 {machine.name} 上，但{why.zh}。请在“设置 → 设备”中修改。")
    return machine


# ---- per-turn binding ------------------------------------------------------


_current_environment: ContextVar[Optional[Machine]] = ContextVar("_current_environment", default=None)


def bind_turn_environment(machine: Optional[Machine]):
    return _current_environment.set(machine)


def reset_turn_environment(token) -> None:
    with contextlib.suppress(Exception):
        _current_environment.reset(token)


def current_environment() -> Machine:
    """The machine the running tool call's commands run on.

    A turn binds its session's environment; outside a turn the current
    session's project decides, and with no session this computer. A bound machine
    that was switched off, removed or can no longer run commands is refused with
    :class:`MachineError`, never replaced by this computer.
    """
    machine = _current_environment.get()
    if machine is not None:
        if not machine.is_local:
            _pinned(machine.id, "this conversation's project")
        return machine
    from openprogram.state.standalone import is_standalone_run
    if is_standalone_run():
        # A script's run belongs to no project, so it runs on this computer.
        return local_machine()
    from openprogram.state.facts.execution import current_session_id
    return resolve_for_session(current_session_id())


def get_active_backend():
    """The backend for the running session's environment."""
    from openprogram.host.backend import UnavailableBackend, backend_for
    try:
        machine = current_environment()
    except MachineError as exc:
        return UnavailableBackend("unavailable", str(exc))
    from openprogram.state.facts.execution import current_session_id
    session_id = current_session_id()
    try:
        return backend_for(machine, session_id)
    except Exception as exc:
        return UnavailableBackend(machine.method or "unavailable", f"machine {machine.id!r}: {exc}")


def _container_refusal(machine_id: str) -> str | None:
    """Why no container may start for ``machine_id`` now, or None."""
    machine = get_machine(machine_id)
    if machine is None:
        return f"machine {machine_id!r} was removed"
    if not machine.enabled:
        return f"machine {machine_id!r} was switched off"
    return None


# A backend is bound to a machine only by a machine from here, so the Docker
# backend asks this before it starts a machine's container.
_docker.refuse_containers_with(_container_refusal)

__all__ = [
    "Connection",
    "Kind",
    "KindError",
    "LOCAL_ID",
    "Machine",
    "MachineError",
    "SECRET_MARKER",
    "bind_turn_environment",
    "canonical_id",
    "change_entry",
    "connection_address",
    "credential_listeners",
    "credential_replaced",
    "current_environment",
    "delete_machine",
    "discovered_machines",
    "get_environment",
    "get_active_backend",
    "get_machine",
    "kinds",
    "list_environments",
    "list_machines",
    "local_machine",
    "merge_machines",
    "new_machine_id",
    "releasers",
    "remove_instances",
    "reset_turn_environment",
    "project_machine_id",
    "resolve_for_project",
    "resolve_for_session",
    "save_machine",
    "secret",
    "set_enabled",
    "usable_as_environment",
]
