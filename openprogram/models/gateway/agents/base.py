"""What an outside agent is to OpenProgram: a description, not a process driver.

After yetone/magpie ``internal/agent/agent.go`` (MIT License, Copyright (c)
yetone). An :class:`Agent` says where the agent's config lives, how it is
found on this computer, which fields OpenProgram sets (its model, its tiers),
what it writes into the agent's own files to put it on the gateway
(:attr:`Agent.wire`), which of those writes are the model list kept in step
with the catalog (``Write.listing``), how its requests are told apart at the
gateway (:attr:`Agent.ua`, a key of its own, a path of its own) and what is
worth saying after a change (:attr:`Agent.notice`, a running app to restart).
The engine (``engine.py``) does every write, the stash of what was there
before, drift and putting it all back; an agent describes, it never writes.
"""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from openprogram.host._platform.language import tr


@dataclass(frozen=True)
class Field:
    """One setting OpenProgram sets in an agent (magpie ``Field``).

    ``quiet`` fields are left out while empty: they follow ``follows`` until
    set (Claude Code's per-tier models follow its model). A field with
    ``options`` (``() -> [(value, label)]``) is a choice, not a model: it is
    picked from those, and a model leaving the catalog never moves it
    (magpie ``Field.Options`` of a non-model field: Codex's "applies to").
    An option may carry a note as a third item, ``(value, label, note)``,
    shown with the choice before it is made (magpie ``Option.Note``)."""

    key: str
    label: str
    quiet: bool = False
    follows: str = ""
    options: Optional[Callable[[], list[tuple[str, ...]]]] = None
    kept: bool = False
    """A choice that is the user's own setting, not wiring (magpie
    ``Field.Own``: Claude Code's effort): kept by agent outside the
    stash (``kept_picks.py``), so it outlives disconnecting and comes back
    with the next connect. It is set connected or not (:func:`engine.set_kept`)."""
    multi: bool = False
    """A choice of several of its options at once, one per line (magpie's
    multi-pick: Codex's Accounts in Turn); the Models card shows it as a
    menu of checks."""
    with_catalog: bool = False
    """The model field's ``options`` are the agent's own models offered beside
    OpenProgram's, not in their place (magpie's ``Direct`` options: DeepSeek
    Harness's DeepSeek models): its pick is either, and a reseat moves only a
    pick of OpenProgram's."""


@dataclass(frozen=True)
class Pick:
    """Keys of a pick the agent's own picker rewrites as one: written, but a
    change there is neither drift nor a sign another OpenProgram took the
    file over. Disconnecting puts back every one of them while the key ``on``
    still says OpenProgram's (``want``: a value, or ``{"prefix": p}`` for a
    string beginning with ``p``), and leaves them all once it names the
    user's own, so a pair never comes back half (magpie's Disconnect
    resetting a field still on magpie, as a pair)."""

    keys: tuple[str, ...]
    on: str
    want: Any


@dataclass
class Write:
    """One file's part of an agent's wiring.

    ``format`` is one of ``edit.FORMATS``, or ``"file"`` for a file
    OpenProgram writes whole (``content``) and removes again on disconnect
    (Codex's model catalog). ``sets`` and ``deletes`` are dotted key paths;
    their originals are stashed and put back. ``keep`` are dotted keys
    written but never restored (Codex's provider table, which threads started
    on it still name). ``listing`` marks the agent's copy of the model list,
    rewritten alone when the catalog changes (magpie ``Sync``).

    ``owns`` are keys of ``sets`` holding an object that is OpenProgram's
    whole (its provider entry, magpie ``DelJSON`` of its own entry): what the
    user added inside it is kept while connected, a field the user changed is
    drift, and disconnecting takes the whole object out (or puts back the
    user's own of that name), edited or not. ``loose`` are dotted keys (in
    ``sets``, ``keep`` or inside an owned object) written but not checked:
    the agent rewrites them itself."""

    path: Path
    format: str
    sets: dict[str, Any] = field(default_factory=dict)
    deletes: list[str] = field(default_factory=list)
    keep: dict[str, Any] = field(default_factory=dict)
    content: Optional[str] = None
    listing: bool = False
    owns: tuple[str, ...] = ()
    loose: tuple[str, ...] = ()
    picks: tuple[Pick, ...] = ()
    shared: bool = False
    """A file several agents write alike (one Claude Code folder reached from
    two rows): the first to connect stashes what was there before, the
    others take that record, and it is put back only when the last agent
    whose stash names the file disconnects."""
    wired: bool = False
    """The file holds an earlier connection of OpenProgram's, known to the
    agent by another sign than the gateway's address or key in it (Claude
    Desktop's profile id): with no record of that connection, a value equal
    to one written now is not kept as the user's."""


@dataclass
class Wiring:
    """What :attr:`Agent.wire` is given: the picks and where the gateway is."""

    agent: "Agent"
    values: dict[str, str]
    worker: str                      # http://127.0.0.1:<port>
    key: str                         # the key this agent sends
    models: list[dict[str, Any]]     # the enabled models (conversion.enabled_model_refs)
    options: dict[str, Any] = field(default_factory=dict)
    previous: dict[str, Any] = field(default_factory=dict)
    """The agent's stash record before this connect, ``{}`` when it was off."""
    syncing: bool = False
    """A sync of the model list (magpie ``Sync``), not a connect."""
    record: dict[str, Any] = field(default_factory=dict)
    """Facts of the agent's own :attr:`Agent.wire` keeps in its stash record
    after a connect and after a sync of its model list."""

    def base(self, protocol: str) -> str:
        """The gateway's base URL for ``protocol`` as this agent is given it."""
        from ..address import PROTOCOL_PATHS
        return self.worker + "/gateway" + PROTOCOL_PATHS[protocol]

    @property
    def model(self) -> str:
        return self.values.get("model", "")

    @property
    def same_pick(self) -> bool:
        """A connect again on the model the agent is connected with already
        (``lifecycle.rewire`` after a moved port or a new key): an app that
        keeps its own pick is given only the address and key, and a model
        picked in the app since stays."""
        return bool(self.previous) and bool(self.model) and (
            (self.previous.get("values") or {}).get("model") == self.model)


#: Every macOS bundle id an :class:`App` names, asked of Spotlight in one
#: query (``desktop_apps.spotlight_apps``, magpie ``spotlightIDs``).
KNOWN_BUNDLE_IDS: set[str] = set()


@dataclass(frozen=True)
class App:
    """A desktop app of the agent's (magpie ``desktopApp``): its macOS bundle
    id and the names it is installed under. Where one app runs as two (Claude
    Desktop beside its copy on a folder of its own), ``instance`` says which
    running command line is the one OpenProgram wired, and ``reopen``, given
    that run, restarts it its own way (``None``: the usual Quit and open).

    How it is found elsewhere (``desktop_apps.py``): ``win`` is its
    executable under %LOCALAPPDATA%\\Programs, where a per-user installer
    puts it ("DeepSeek Harness/DeepSeek Harness.exe"); ``guid`` the key an
    electron-builder installer registers it under (its install folder and
    version, wherever the user put it); ``store`` and ``publisher`` a
    Microsoft Store package's name and publisher id. ``linux`` is the folder
    the vendor's own Linux package installs it to; ``linux_dirs``,
    ``linux_exe``, ``linux_name`` and ``linux_scheme`` find one others
    package for Linux (magpie ``linuxApp``): a folder holding the program
    and an Electron app's resources, or a desktop entry of that Name
    handling that scheme's links (an AppImage's)."""

    bundle_id: str
    names: tuple[str, ...]
    instance: Optional[Callable[[str], bool]] = None
    reopen: Optional[Callable[[Any], Optional[str]]] = None
    win: str = ""
    guid: str = ""
    store: str = ""
    publisher: str = ""
    linux: str = ""
    linux_dirs: tuple[str, ...] = ()
    linux_exe: str = ""
    linux_name: str = ""
    linux_scheme: str = ""

    def __post_init__(self) -> None:
        if self.bundle_id:
            KNOWN_BUNDLE_IDS.add(self.bundle_id)


@dataclass
class Agent:
    """One outside agent (magpie ``Agent``)."""

    id: str
    name: str
    icon: str
    path: Callable[[], Path]                     # the config file OpenProgram edits
    wire: Callable[[Wiring], list[Write]]        # what connecting with ``values`` writes
    fields: list[Field] = field(default_factory=lambda: [Field("model", "Model")])
    kind: str = "cli"                            # cli | app | ide | bot
    protocol: str = "openai-chat"                # what it speaks to the gateway
    aliases: tuple[str, ...] = ()
    bin: str = ""                                # its command, for detection
    dir: Optional[Callable[[], Path]] = None     # its config folder, for detection
    ua: tuple[str, ...] = ()                     # User-Agent prefixes, lower case
    harness: bool = False                        # OpenProgram also runs it in its own chats
    named_key: bool = True                       # given token_for(id); every agent is (engine.agent_key)
    key_of: str = ""
    """The agent whose key this one is given, where both are one program
    (Claude Code in a WSL distro): one key there."""
    before_copy: bool = False                    # copy its files whole before the first write
    notice: Optional[Callable[[], str]] = None   # advice after a change
    start_notice: Optional[Callable[[], str]] = None
    """How to start it on its settings where typing its command doesn't,
    ``""`` where it does; its row shows this for as long as it is connected."""
    notice_off: Optional[Callable[[], str]] = None
    """Advice right after a disconnect, shown until the next change (magpie's
    notice after any pick, Disconnect too: "quit and reopen
    Claude Desktop to sign in with Anthropic again")."""
    wired: Optional[Callable[[], bool]] = None
    """On OpenProgram with no record of OpenProgram's: a connection whose
    record is gone (Claude Desktop's profile, magpie ``Wired``). Its row is
    connected, and a Disconnect takes it out by what the files hold."""
    sign_in: str = ""
    """The account whose sign-in its connection replaces ("Anthropic"). Its
    row and ``openprogram gateway connect`` say so before it is connected; it
    counts as connected while its file holds this gateway's address or key,
    recorded or not (unless :attr:`wired` tells)."""
    read_back: Optional[Callable[[], dict[str, str]]] = None
    """What its picks are as the agent itself has them now, laid over the
    picks its row shows (magpie ``Field.Get``)."""
    app: Optional[App] = None
    """Its desktop app that reads its config only as it starts: a sign it is
    here, and, for the apps ``running.RESTART_APPS`` names (magpie
    ``restartApps``), one its row offers to restart."""
    held_at: Callable[[], list[Path]] = lambda: []  # where its vendor installs it off PATH
    detect: Optional[Callable[[], bool]] = None  # its own sign it is here, beside the others (magpie ``detect``)
    loose: tuple[str, ...] = ()
    """Dotted keys the agent's app itself rewrites or drops as it runs (Claude
    Desktop drops Claude-3p's ``deploymentMode`` at start): written and put
    back like any other, but not drift, and not a sign another instance owns
    the files. :attr:`check` says when they matter."""
    check: Optional[Callable[[], str]] = None
    """What keeps a connected agent off the gateway, as its app reads its
    files, ``""`` for nothing (magpie ``Agent.Check``)."""
    keep: Optional[Callable[[], None]] = None    # run every few seconds while connected (magpie's keepers)
    unwire: Optional[Callable[[dict[str, Any]], None]] = None
    """Run first on disconnect with the stash record: takes the agent's own
    entries out of what its app may have rewritten since (magpie
    ``Unwire``), before the stashed values
    go back where they still read as written. Raises ``ConfigUnreadable``
    for a file it cannot change."""
    detect_only: bool = False
    """:attr:`detect` is the whole answer, in place of its file, folder,
    command and app (magpie's ``detect`` does replace them)."""
    sign: Optional[Callable[[], bool]] = None
    """Something besides its command that says it is installed (magpie
    ``sign``); it is then never "CLI gone"."""
    on_route: Optional[Callable[[Path, bool, dict[str, Any]], None]] = None
    """Run after the agent is connected (True) or disconnected (False): the
    Codex app's thread move and app-server restart."""
    after: Optional[Callable[[bool, dict[str, Any]], None]] = None
    """Run after every change to its files: written (True, by a connect or a
    sync that changed them, or a connect that changed its picks) or put back
    (False), with its stash record."""
    apply_kept: Optional[Callable[[dict[str, str]], None]] = None
    """Carry out the agent's kept choices (``Field.kept``), as they are now,
    whether it is connected or not (magpie ``Field.Own``'s ``Set``)."""

    def config_dir(self) -> Optional[Path]:
        return self.dir() if self.dir else None

    def field(self, key: str) -> Optional[Field]:
        lowered = key.lower()
        return next((f for f in self.fields if f.key.lower() == lowered or f.label.lower() == lowered), None)

    # Detection (magpie Detected, agentDir, binAt; gone.go)

    def bin_path(self) -> str:
        return find_tool(self.bin) if self.bin else ""

    def installed(self) -> bool:
        """The agent seems to be here: its config file, its folder, or its command."""
        if self.detect is not None and self.detect_only:
            return self.detect()
        if self.sign is not None and self.sign():
            return True
        folder = self.config_dir()
        if folder is not None and taken(folder):
            return False
        try:
            if self.path().is_file():
                return True
        except OSError:
            pass
        if folder is not None and agent_dir(folder):
            return True
        if self.bin and self.bin_path():
            return True
        if self.detect is not None and self.detect():
            return True
        return self.has_app()

    def has_app(self) -> bool:
        """Its desktop app is installed here, on any system (magpie ``HasApp``)."""
        from .desktop_apps import has_app
        return has_app(self)

    def cli_gone(self) -> bool:
        """Its folder is left but nothing here runs it any more (magpie ``cliHeld``)."""
        if not self.bin or not self.installed():
            return False
        if self.bin_path():
            return False
        if self.has_app():
            return False
        if self.sign is not None and self.sign():
            return False
        if any(path.exists() for path in self.held_at()):
            return False
        # On Windows a desktop app installs to any folder the user picks and
        # puts its command where the user says: a folder such an app reads is
        # never taken for a leftover there (magpie gone.go)
        from .desktop_apps import apps_of
        return not (sys.platform == "win32" and bool(apps_of(self.id)))


# Detection helpers

#: Folders an agent writes as it runs, not as it is set up: a folder holding
#: only these (and skills) is no sign it is here (magpie ``leftover``).
LEFTOVER = frozenset({"logs", "log", "debug", "diagnostics", "cache"})


def agent_dir(path: Path, *own: str) -> bool:
    """Whether ``path`` is a folder an agent itself made (magpie ``agentDir``)."""
    try:
        entries = list(os.scandir(path))
    except OSError:
        return path.is_dir()
    if not entries:
        return True
    for entry in entries:
        name = entry.name
        if name in ("skills", ".DS_Store"):
            continue
        if entry.is_dir() and name.lower() in LEFTOVER:
            continue
        if not entry.is_dir() and name in own:
            continue
        return True
    return False


def taken(path: Path) -> bool:
    """Something that isn't a folder is where ``path``, or a folder it is in, would be."""
    current = Path(path)
    while True:
        if current.exists():
            return not current.is_dir()
        if current.parent == current:
            return False
        current = current.parent


def _tool_dirs() -> list[Path]:
    """The folders beside PATH where users' tools are."""
    if sys.platform == "win32":
        from openprogram.host._platform.tool_folders import registry_path, windows_user_tools
        on_path = {os.path.normcase(folder.rstrip("\\")) for folder in os.environ.get("PATH", "").split(os.pathsep)}
        return [Path(folder) for folder in dict.fromkeys((*registry_path(), *windows_user_tools()))
                if os.path.normcase(folder.rstrip("\\")) not in on_path]
    home = Path.home()
    return [home / ".local" / "bin", home / ".npm-global" / "bin", home / ".bun" / "bin",
            home / ".volta" / "bin", home / "Library" / "pnpm", home / ".cargo" / "bin",
            Path("/opt/homebrew/bin"), Path("/usr/local/bin")]


def worded(choices: Iterable[tuple[str, ...]], chinese: Mapping[str, tuple[str, ...]]) -> list[tuple[str, ...]]:
    """``(value, label, note)`` choices in the reader's language; ``chinese`` has the label and the note by value."""
    return [(value, *map(tr, said, chinese.get(value, said))) for value, *said in choices]


def picked(agent_id: str) -> dict[str, str]:
    """A connected agent's picks, ``{}`` while it is off: what a choice's
    options that depend on them read."""
    from .. import stash
    try:
        return dict((stash.entry(agent_id) or {}).get("values") or {})
    except stash.StashUnreadable:
        return {}


def find_tool(name: str) -> str:
    """Where command ``name`` is: on PATH, else where users' tools are installed
    (magpie ``binAt`` / ``proc.FindTool``) — a Worker started from the desktop
    app has no login shell's PATH."""
    found = shutil.which(name)
    if found:
        return found
    if sys.platform == "win32":
        # which knows the extensions of a program: npm's folder also holds a
        # shell script without one, which Windows cannot start
        folders = os.pathsep.join(map(str, _tool_dirs()))
        return shutil.which(name, path=folders) or "" if folders else ""
    for folder in _tool_dirs():
        candidate = folder / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return ""


def tool_env(**own: str) -> dict[str, str]:
    """The environment to run a tool :func:`find_tool` found in, with ``own``
    set. On Windows its PATH ends with the folders tools are looked for in:
    npm's batch file runs ``node``, which a Worker started before Node was
    installed doesn't have on its PATH."""
    env = {**os.environ, **own}
    if sys.platform == "win32":
        env["PATH"] = os.pathsep.join([env.get("PATH", ""), *map(str, _tool_dirs())])
    return env


def app_bundles(app: App) -> list[Path]:
    """The installed bundles of a macOS app whose Info.plist names its id:
    under one of its names in /Applications or ~/Applications, or a folder of
    theirs one level down (/Applications/AI/…), then wherever Spotlight knows
    its bundle id to be, the Trash aside (magpie ``macBundles``). Read on
    every status, so what each folder and Info.plist said is kept while it
    stays as it was (``desktop_apps``)."""
    if sys.platform != "darwin":
        return []
    from .desktop_apps import bundle_info, mac_bundles
    found = []
    for bundle in mac_bundles(app):
        info = bundle_info(bundle)
        if info is not None and info.get("id") == app.bundle_id and info.get("exe"):
            found.append(bundle)
    return found
