"""miniQ (LeadingThink/miniQ), a desktop AI coworker and its ``miniq`` client.

After yetone/magpie ``internal/agent/miniq.go`` (MIT License, Copyright (c)
yetone). Both are clients of one miniq-daemon, whose one provider is
settings.json's ``provider``, ``{baseUrl, apiKey, model, apiProtocol,
reasoningEffort?}``, in the daemon's data folder: ``$MINIQ_DATA_DIR``, else
the folder ``miniq-data-dir.json`` beside the default names, else
``%LOCALAPPDATA%\\miniq`` or ``~/.local/share/miniq`` (macOS too).

Connecting writes the provider as the gateway's Chat Completions base with
miniQ's own key (it sends no User-Agent of its own), the model's catalog id
and ``apiProtocol`` ``chat_completions``: ``auto`` would guess Responses or
Anthropic Messages from a model's name. The user's provider is stashed whole
and put back on disconnect; the rest of settings.json stays as it is.

The daemon reads settings.json once, at its start, and writes its own copy
back on every settings change, so a running one is told too: its
``settings.update`` RPC over the local WebSocket ``daemon.json`` names, as
the desktop's Settings does. A daemon that can't be told keeps the old
provider until it restarts, which the notice says, after a disconnect too.

miniQ in a WSL distro is an agent of its own, ``miniq@wsl:<distro>``
(:func:`agent_in`, magpie ``miniqIn``): its data folder is
``~/.local/share/miniq`` in the distro's home, whose variables and pointer
file are not read; where it, ``~/.local`` or ``~/.local/share`` is a link
there, it is opened where the distro says the link leads (``wsl.Distro.join``).
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

from openprogram.host._platform.language import tr

from .base import Agent, Field, Live, Wiring, Write

PROTOCOL = "chat_completions"
_log = logging.getLogger(__name__)


def data_dir(home: Optional[Path] = None) -> Path:
    """miniQ's data folder, as miniq-local's data_dir finds it; with
    ``home``, a WSL distro's home as OpenProgram opens it, its
    ``~/.local/share/miniq``, as the distro's variables and the pointer
    (which names a path of the distro's) are not read there."""
    if home is not None:
        return home / ".local" / "share" / "miniq"
    if os.environ.get("MINIQ_DATA_DIR"):
        return Path(os.environ["MINIQ_DATA_DIR"])
    default = Path.home() / ".local" / "share" / "miniq"
    if os.environ.get("LOCALAPPDATA"):
        default = Path(os.environ["LOCALAPPDATA"]) / "miniq"
    try:
        pointer = json.loads((default.parent / "miniq-data-dir.json").read_text(encoding="utf-8"))
        if isinstance(pointer, dict) and isinstance(pointer.get("data_dir"), str) and pointer["data_dir"]:
            return Path(pointer["data_dir"])
    except (OSError, ValueError):
        pass
    return default


def settings_path(folder: Optional[Path] = None) -> Path:
    return (folder or data_dir()) / "settings.json"


def rpc(folder: Path, method: str, params: Any) -> tuple[Any, bool]:
    """``(result, reached)`` of ``method`` on the daemon whose data folder is
    ``folder``; not reached is no daemon to ask (none running, or a
    daemon.json a daemon that didn't exit cleanly left behind). A refusal
    raises ``RuntimeError``."""
    try:
        info = json.loads((folder / "daemon.json").read_text(encoding="utf-8"))
        port, token = int(info.get("port") or 0), str(info.get("token") or "")
    except (OSError, ValueError, TypeError, AttributeError):
        return None, False
    if not port or not token:
        return None, False
    from websockets.sync.client import connect
    try:
        ws = connect(f"ws://127.0.0.1:{port}/ws?token={quote(token, safe='')}", open_timeout=3,
                     max_size=8 << 20, proxy=None)
    except Exception:  # noqa: BLE001 - nothing answers: no daemon
        return None, False
    with ws:
        ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
        while True:
            message = json.loads(ws.recv(timeout=3))
            if not isinstance(message, dict) or "jsonrpc" not in message or message.get("id") != 1:
                continue  # an event the daemon sends every client
            if message.get("error"):
                error = message["error"]
                raise RuntimeError(f"miniQ refused {method}: {error.get('message') if isinstance(error, dict) else error}")
            return message.get("result"), True


def push_of(provider: dict[str, Any]) -> dict[str, Any]:
    """settings.update's provider params for a provider as settings.json has it."""
    out = {"baseUrl": provider.get("baseUrl") or "", "model": provider.get("model") or "",
           "apiProtocol": provider.get("apiProtocol") or "auto"}
    if provider.get("apiKey"):
        out["apiKey"] = provider["apiKey"]
    else:
        out["clearApiKey"] = True
    return out


def _push(folder: Path, provider: dict[str, Any]) -> None:
    """Tell a running daemon the provider written; one that can't be told is left to the notice."""
    try:
        rpc(folder, "settings.update", {"provider": provider})
    except Exception as exc:  # noqa: BLE001 - logged; the notice says to restart
        _log.info("miniQ: %s", exc)


def _provider_in_file(folder: Optional[Path] = None) -> Optional[dict[str, Any]]:
    from .. import edit
    path = settings_path(folder)
    try:
        doc = edit.load("json", edit.ConfigText.read(path).text, str(path))
    except edit.ConfigUnreadable:
        return None
    value = doc.get("provider")
    return value if isinstance(value, dict) else None


def provider(at: Wiring) -> dict[str, Any]:
    return {"baseUrl": at.base("openai-chat"), "apiKey": at.key, "model": at.model, "apiProtocol": PROTOCOL}


def wanted(at: Wiring, folder: Optional[Path] = None) -> dict[str, Any]:
    """The provider written: a reconnect on the same pick (a new port, a new
    key) keeps a model picked in miniQ since."""
    want = provider(at)
    if at.same_pick:
        now = _provider_in_file(folder) or {}
        if isinstance(now.get("model"), str) and now["model"]:
            want["model"] = now["model"]
    return want


def daemon_behind(folder: Path) -> bool:
    """The running daemon, where one answers, keeps another provider than
    settings.json has: one that couldn't be told keeps what it started with
    (settings.update can't take a provider out, so after a disconnect to
    none of the user's it keeps OpenProgram's)."""
    try:
        result, reached = rpc(folder, "settings.get", {})
    except Exception:  # noqa: BLE001
        return False
    if not reached or not isinstance(result, dict):
        return False
    running = result.get("provider") if isinstance(result.get("provider"), dict) else {}
    written = _provider_in_file(folder) or {}
    return (str(running.get("baseUrl") or "").rstrip("/") != str(written.get("baseUrl") or "").rstrip("/")
            or running.get("model") != written.get("model"))


NOTICE = "Restart miniQ to use this: its running daemon keeps the provider it started with."
NOTICE_ZH = "请重启 miniQ：正在运行的守护进程仍使用启动时的服务商。"
NOTICE_WSL = ("miniQ in WSL {distro}: OpenProgram tells its running daemon; if it still answers with the old "
              "model, restart miniQ there.")
NOTICE_WSL_ZH = "WSL {distro} 中的 miniQ：OpenProgram 会通知正在运行的守护进程；如果它仍用旧模型回答，请在那里重启 miniQ。"


def _agent_at(folder: Callable[[], Path], agent_id: str, name: str, notice: Callable[[], str],
              bin_name: str = "miniq") -> Agent:
    """miniQ whose data folder is ``folder()`` (magpie ``miniqAt``)."""

    def path() -> Path:
        return settings_path(folder())

    def wire(at: Wiring) -> list[Write]:
        """OpenProgram's provider, its whole (``owns``), the model in it the one
        miniQ's own picker rewrites (``loose``)."""
        want = wanted(at, folder())
        return [Write(path(), "json", sets={"provider": want}, owns=("provider",), loose=("provider.model",))]

    def connect(at: Wiring, kept: dict[str, Any]) -> dict[str, Any]:
        kept = dict(kept)
        if "was" not in kept:
            # what the user had, for telling the daemon when it goes back
            kept["was"] = _provider_in_file(folder())
        # what wire writes (the file is read before it is written), so the
        # running daemon and the file agree
        _push(folder(), wanted(at, folder()))
        return kept

    def disconnect(kept: dict[str, Any]) -> None:
        # the file goes back through the stash; a running daemon is told the
        # user's provider (settings.update can't take one out, so with none
        # of theirs it keeps OpenProgram's until it restarts, which the
        # notice says)
        was = kept.get("was")
        if isinstance(was, dict):
            _push(folder(), push_of(was))

    return Agent(
        id=agent_id, name=name, icon="miniq-color", kind="app", protocol="openai-chat",
        bin=bin_name, dir=folder, path=path,
        fields=[Field("model", "Model")], wire=wire, notice=notice, notice_off=notice,
        live=Live(connect=connect, disconnect=disconnect),
    )


def _notice() -> str:
    return tr(NOTICE, NOTICE_ZH) if daemon_behind(data_dir()) else ""


def agent() -> Agent:
    return _agent_at(data_dir, "miniq", "miniQ", _notice)


WSL_PREFIX = "miniq@wsl:"


def extra_agents() -> list[Agent]:
    """miniQ in each running WSL distro that has it, and in each one of a
    connected row stopped since (Windows only, magpie ``wslKinds``' miniq)."""
    from .wsl_rows import rows
    return rows(WSL_PREFIX, ".local/share/miniq", "miniq",
                lambda distro, live=True: agent_in(distro.name, distro.local(distro.home), live=live, noted=distro))


def _wsl_data_dir(home: Path, noted: Any) -> Path:
    """miniQ's ``~/.local/share/miniq`` in a distro, opened where it leads
    when it, or a folder on the way, is a link there (``wsl.Distro.join``,
    magpie ``miniqIn``'s ``at.join``)."""
    if noted is not None and hasattr(noted, "join"):
        return noted.join(".local", "share", "miniq")
    return data_dir(home)


def agent_in(distro: str, home: Path, *, live: bool = True, noted: Any = None) -> Agent:
    """miniQ in the WSL distro ``distro``, whose home OpenProgram opens at
    ``home`` (``\\\\wsl.localhost\\<distro>\\home\\<user>``; magpie ``miniqIn``).
    ``live`` False for a stopped distro's row: shown as last seen, never
    written, and turned off without opening its files, which would start it.
    ``noted``, the distro as probed, is kept in the row's record so the row
    stays once the distro stops."""
    from .engine import AgentConfigError

    def notice() -> str:
        # said after every change, as magpie's WSL agents say theirs
        return tr(NOTICE_WSL, NOTICE_WSL_ZH).format(distro=distro)
    made = _agent_at(lambda: _wsl_data_dir(home, noted), WSL_PREFIX + distro, f"miniQ (WSL {distro})", notice, bin_name="")
    agent_id, wire, hooks = made.id, made.wire, made.live

    def wire_here(at: Wiring) -> list[Write]:
        if not live:
            raise AgentConfigError(f"WSL {distro} isn't running; start it to change its miniQ",
                                   zh=f"WSL {distro} 没有运行；请先启动它，再更改其中的 miniQ")
        if hasattr(noted, "require_reach"):
            noted.require_reach(".local", "share", "miniq")
        if noted is not None:
            from .wsl_rows import note
            note(at.record, noted)
        return wire(at)

    def disconnect(kept: dict[str, Any]) -> None:
        if live:
            hooks.disconnect(kept)

    def unwire(record: dict[str, Any]) -> None:
        # a stopped distro's files are left as they are, never opened
        if live:
            return
        from .. import stash
        for path in list((record.get("files") or {})):
            stash.forget_file(agent_id, path)

    made.wire, made.unwire = wire_here, unwire
    made.live = Live(connect=hooks.connect, disconnect=disconnect,
                     sync=hooks.sync if live else None, check=hooks.check if live else None)
    return made
