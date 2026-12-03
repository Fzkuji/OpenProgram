"""Air in JetBrains IDEs for projects in a WSL distro: an OpenProgram agent per distro.

After yetone/magpie ``internal/agent/air_wsl.go`` (MIT License, Copyright (c)
yetone). An IDE opens a project that lives in a WSL distro through that
distro's environment, and Air's agent, ``opencode acp``, is started inside
it. The OpenProgram entry in the Windows ``~/.jetbrains/acp.json`` is a
Windows command with a Windows path in ``OPENCODE_CONFIG``, which the IDE
refuses there ("ACP executable belongs to a different environment"), and an
entry's env values are passed as they are, so no one entry serves both.

So each running distro with OpenCode gets an entry of its own, "OpenProgram
(WSL Ubuntu)": its command is OpenCode's path in the distro as Windows opens
it (``\\\\wsl.localhost\\Ubuntu\\home\\me\\.opencode\\bin\\opencode``), which
the IDE turns back into the Linux path, and ``OPENCODE_CONFIG`` is a Linux
path to an ``openprogram-opencode.json`` in the distro's ``~/.jetbrains``,
with OpenProgram's provider at the address the distro reaches the gateway at
(the gateway's own in mirrored networking, Windows as the distro reaches it
under NAT: its address on the WSL network, or the WSL via found in its place
where a firewall keeps WSL off that, and under bridged networking Windows'
own address on the bridge's adapter; ``wsl_net.py``). A stopped distro is
never opened: that would start it.
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from . import claude_science_wsl as wsl
from .base import Wiring

_log = logging.getLogger(__name__)

#: A distro name an entry can be named for.
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
#: How long a probe of the distros is trusted.
FRESH = 60.0

#: Asks a distro for its home, its own OpenCode (not one on Windows' drives,
#: which WSL puts on its PATH), its default route, nameserver and networking mode.
PROBE = (
    'wm=$(awk \'$1 ~ /^[A-Za-z]:/ {print $2}\' /proc/mounts 2>/dev/null); '
    'wslwin() { case "$1" in /mnt/[A-Za-z]/*) return 0;; esac; for m in $wm; do case "$1/" in "$m"/*) return 0;; esac; done; return 1; }; '
    'wslcmd() { p=$(command -v "$1" 2>/dev/null) && case "$p" in /*) wslwin "$p" || { echo "$p"; return 0; };; esac; '
    'for d in "$HOME/.opencode/bin" "$HOME/.bun/bin" "$HOME/.local/bin" "$HOME/.npm-global/bin" "$HOME/.volta/bin" '
    '"$HOME/.local/share/pnpm"; do [ -x "$d/$1" ] && { echo "$d/$1"; return 0; }; done; return 1; }; '
    'echo "home:$HOME"; '
    'p=$(wslcmd opencode) && echo "bin:opencode $p"; '
    "ip route show default 2>/dev/null | head -n1 | sed 's/^/route:/'; "
    "grep -m1 '^nameserver' /etc/resolv.conf 2>/dev/null | sed 's/^/ns:/'; "
    'command -v wslinfo >/dev/null 2>&1 && echo "net:$(wslinfo --networking-mode 2>/dev/null)"; true'
)


@dataclass(frozen=True)
class Place:
    """A running distro's OpenProgram entry (magpie ``airWSL``)."""

    distro: wsl.Distro
    opencode: str        # OpenCode's Linux path there, "" when not known

    @property
    def name(self) -> str:
        """The name the IDE lists."""
        from .air import AIR_AGENT
        return f"{AIR_AGENT} (WSL {self.distro.name})"

    @property
    def entry(self) -> str:
        """``agent_servers.<name>``, the dots of the name escaped."""
        return "agent_servers." + self.name.replace(".", "\\.")

    @property
    def linux(self) -> str:
        """The distro's OpenCode config as the distro opens it."""
        from .air import OPENCODE_FILE
        return self.distro.home.rstrip("/") + "/.jetbrains/" + OPENCODE_FILE

    @property
    def cfg(self) -> Path:
        """And as OpenProgram does, through ``\\\\wsl.localhost``."""
        return self.distro.local(self.linux)

    @property
    def bin(self) -> str:
        """OpenCode's command, through ``\\\\wsl.localhost``; ``opencode`` when not known."""
        return str(self.distro.local(self.opencode)) if self.opencode.startswith("/") else "opencode"


def parse(name: str, out: str) -> tuple[wsl.Distro, str]:
    """A distro as :data:`PROBE` describes it, and its OpenCode."""
    distro = wsl.parse_probe(name, out)
    opencode = ""
    for line in out.splitlines():
        key, _, value = line.strip().partition(":")
        if key == "bin":
            command, _, where = value.partition(" ")
            if command == "opencode":
                opencode = where.strip()
    return distro, opencode


_state: dict[str, Any] = {"at": 0.0, "places": []}
_mu = threading.Lock()


def probe() -> list[Place]:
    """Ask the running distros now: those with OpenCode, named so an entry can be."""
    found = []
    for name in wsl.distro_names("--running") or []:
        if not NAME.match(name):
            continue
        try:
            out = wsl.decode(wsl.science_wsl_run(name, 30, PROBE))
        except (OSError, subprocess.SubprocessError) as exc:
            _log.info("Air in WSL %s: the probe failed: %s", name, exc)
            continue
        distro, opencode = parse(name, out)
        if distro.home.startswith("/") and opencode:
            found.append(Place(distro, opencode))
    with _mu:
        _state["places"], _state["at"] = found, time.monotonic()
    return found


def places(fresh: bool = True) -> list[Place]:
    """The distros Air's entries are made for: the running ones with OpenCode
    (magpie ``airWSLDistros``). ``fresh``: probed now unless a probe is
    newer than :data:`FRESH`; else only what was last found."""
    if not wsl.wsl_on():
        return []
    with _mu:
        stale = not _state["at"] or time.monotonic() - _state["at"] > FRESH
        last = list(_state["places"])
    if fresh and stale:
        return probe()
    return last


def base(place: Place, at: Wiring, cfg: Optional[str] = None) -> str:
    """The gateway's Chat Completions base as the distro reaches it: the
    gateway's own in mirrored networking (or with no route known), else at
    Windows as the distro reaches it (magpie ``distro.base``, ``distro.host``)."""
    own = at.base("openai-chat")
    cfg = wsl.wsl_config() if cfg is None else cfg
    if place.distro.mirrored(cfg) or not place.distro.gateway:
        return own
    parts = urlsplit(own)
    host = place.distro.host()
    host = f"[{host}]" if ":" in host else host
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return f"{parts.scheme}://{host}:{port}{parts.path}"


def _read(path: Path) -> dict[str, Any]:
    from .model_rows import read_doc
    return read_doc("json", path)


def _edit(path: Path, sets: Optional[dict[str, Any]] = None, deletes: Optional[list[str]] = None) -> None:
    from .. import edit
    text = edit.ConfigText.read(path)
    new = edit.edit("json", text.text if text.exists else "", sets=sets or {}, deletes=deletes or [], where=str(path))
    if new != text.text:
        text.write(new)


def _provider(place: Place, at: Wiring) -> dict[str, Any]:
    from .opencode_format import kept, provider_block
    return kept(_read(place.cfg), provider_block(at.models, base(place, at), at.key))


def _chmod(place: Place) -> None:
    """The distro's config holds the gateway's key: owner-only there. A
    failure is logged; the next pick or sync tries again."""
    try:
        wsl.wsl_run(30, "-d", place.distro.name, "-e", "chmod", "go-rwx", place.linux)
    except (OSError, subprocess.SubprocessError) as exc:
        _log.info("chmod go-rwx %s in %s: %s", place.linux, place.distro.name, exc)


def entry(place: Place) -> dict[str, Any]:
    """The distro's entry in acp.json."""
    return {"command": place.bin, "args": ["acp"], "env": {"OPENCODE_CONFIG": place.linux}}


def entries(at: Wiring) -> dict[str, Any]:
    """Every running distro's entry, by its key in acp.json: written with the
    Windows one, and so taken out with it."""
    return {place.entry: entry(place) for place in places()}


def put_config(place: Place, at: Wiring, model: str) -> None:
    """Write the distro's OpenCode config for ``model``."""
    from .opencode_format import LEGACY_KEY, PROVIDER_ID
    _edit(place.cfg, {LEGACY_KEY: _provider(place, at), "enabled_providers": [PROVIDER_ID],
                      "small_model": model, "model": model, "$schema": "https://opencode.ai/config.json"})
    _chmod(place)


def put(place: Place, acp: Path, at: Wiring, model: str) -> None:
    """Write the distro's OpenCode config for ``model`` and its entry."""
    put_config(place, at, model)
    _edit(acp, {place.entry: entry(place)})


def ours(place: Place, acp: Path) -> bool:
    """The distro's entry is there, on its config."""
    from ..edit import get_path
    present, value = get_path(_read(acp), place.entry + ".env.OPENCODE_CONFIG")
    return present and value == place.linux


def put_all(at: Wiring, model: str) -> None:
    """Give every distro with OpenCode its config for ``model`` (magpie
    ``airWSLPut``; the entries go in with the Windows one, :func:`entries`).
    One that can't be written is logged, not failed: the Windows agent is
    set all the same."""
    for place in places():
        try:
            put_config(place, at, model)
        except Exception as exc:  # noqa: BLE001 - one distro never fails the pick
            _log.warning("Air's OpenProgram agent for WSL %s: %s", place.distro.name, exc)


def sync_all(acp: Path, at: Wiring, model: Callable[[], str]) -> None:
    """Keep each distro's provider at the address and key it reaches the
    gateway with now (under NAT it changes with a restart), and give a
    distro found since its entry, once: an entry the user took out, whose
    config is still there, stays out (magpie ``airWSLSync``)."""
    from ..edit import get_path
    from .opencode_format import LEGACY_KEY
    for place in places():
        try:
            if ours(place, acp):
                block = _provider(place, at)
                if get_path(_read(place.cfg), LEGACY_KEY)[1] != block:
                    _edit(place.cfg, {LEGACY_KEY: block})
            elif not place.cfg.exists() and model():
                put(place, acp, at, model())
        except Exception as exc:  # noqa: BLE001 - one distro never fails the sync
            _log.warning("Air's OpenProgram agent for WSL %s: %s", place.distro.name, exc)


def drop_all(acp: Path) -> None:
    """Take OpenProgram's entries for distros out of acp.json, and the config
    of each distro that runs (a stopped one isn't opened; magpie ``airWSLDrop``)."""
    from .air import AIR_AGENT
    prefix = f"{AIR_AGENT} (WSL "
    servers = _read(acp).get("agent_servers")
    names = [name for name in (servers if isinstance(servers, dict) else {}) if name.startswith(prefix)]
    if names:
        _edit(acp, deletes=["agent_servers." + name.replace(".", "\\.") for name in names])
    for place in places():
        try:
            place.cfg.unlink(missing_ok=True)
        except OSError as exc:
            _log.warning("Air's OpenProgram agent for WSL %s: %s", place.distro.name, exc)


def check(acp: Path, at: Wiring) -> list[str]:
    """What is off in a distro's entry: its provider on another address or
    key than the distro reaches the gateway with (magpie ``airWSLCheck``).
    Read from the last probe only: a status never waits on wsl.exe."""
    from ..edit import get_path
    from .opencode_format import LEGACY_KEY
    off = []
    for place in places(fresh=False):
        if not ours(place, acp):
            continue
        doc = _read(place.cfg)
        for key, want in (("baseURL", base(place, at)), ("apiKey", at.key)):
            if get_path(doc, f"{LEGACY_KEY}.options.{key}")[1] != want:
                off.append(f"WSL {place.distro.name}: {LEGACY_KEY}.options.{key}")
    return off


def model_of(acp: Path) -> str:
    """The model the Windows agent's tasks start on, from OpenProgram's own file."""
    from .air import OPENCODE_FILE
    return str(_read(acp.parent / OPENCODE_FILE).get("model") or "")


def live(acp: Callable[[], Path]):
    """The distros' configs as live hooks of the IDE's Air row: put on
    connect (their entries are among its writes, :func:`entries`), followed
    on sync, dropped on disconnect, checked with the rest."""
    from .base import Live

    def connect(at: Wiring, kept: dict[str, Any]) -> dict[str, Any]:
        from .opencode_format import ref
        put_all(at, ref(at.model))
        return kept

    def disconnect(kept: dict[str, Any]) -> None:
        try:
            drop_all(acp())
        except Exception as exc:  # noqa: BLE001 - the Windows agent goes all the same
            _log.warning("Air's OpenProgram agents for WSL: %s", exc)

    def sync(at: Wiring, kept: dict[str, Any]) -> dict[str, Any]:
        from .opencode_format import ref
        sync_all(acp(), at, lambda: ref(at.model) if at.model else model_of(acp()))
        return kept

    def check_(at: Wiring, kept: dict[str, Any]) -> list[str]:
        return check(acp(), at)

    return Live(connect=connect, disconnect=disconnect, sync=sync, check=check_)

