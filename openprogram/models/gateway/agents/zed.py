"""Zed (``settings.json`` in ~/.config/zed, %APPDATA%\\Zed or $XDG_CONFIG_HOME/zed).

After yetone/magpie ``internal/agent/zed.go`` and ``zed_credential_*.go``
(MIT License, Copyright (c) yetone). Connecting writes an OpenAI-compatible
provider, ``language_models.openai_compatible.openprogram``, at the
gateway's ``/openai/v1`` with the enabled models (their windows, tools,
images and reasoning effort), and ``agent.default_model`` naming it. Zed
reads a provider's API key not from its settings but from the system
credential store, keyed by the API URL, so the gateway key Zed sends is saved
there first (``keychain.py``); a credential that can't be saved leaves the
settings alone. Disconnecting puts back the provider and model Zed had.

On macOS that store is the person's keychain, so the key is saved only with
Save Key in Keychain on (:data:`KEYCHAIN`, the person's permission) and as
they connect Zed themselves. What was saved is noted (``saved`` among the
row's kept choices): a re-apply in the background with the same address and
key leaves the keychain alone, one with another says to pick the model again.
Turning the permission off, or disconnecting Zed, takes the key out again. On
Linux and Windows the saved credential stays (Zed finds nothing at that URL
once the provider is gone).

The provider may reach the gateway through a proxy in front of it (magpie
``zedReach``; ``reach.py``): a company's reverse proxy, or
billion-context's ``/bili/`` prefix. Its ``api_url`` is kept while the gateway
answers through it and a bili prefix stays when the gateway's port moves.
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import tr

from ..edit import ConfigText, ConfigUnreadable
from . import context_cap, keychain, reach
from .base import Agent, Field, Live, Pick, Wiring, Write, find_tool

_log = logging.getLogger(__name__)

PROVIDER = "language_models.openai_compatible.openprogram"
MODEL = "agent.default_model"
NAME = "openprogram"
#: The reasoning_effort values written for Zed, weakest first: those every
#: Zed that reads the field takes (a value a Zed doesn't know is reported as
#: a settings error; max and none came after).
LEVELS = ("minimal", "low", "medium", "high")
#: The kept choice that lets OpenProgram save Zed's key in macOS' keychain.
KEYCHAIN = "keychain"
#: What is kept of the key saved there: its address and a mark of the key.
SAVED = "saved"
KEYCHAIN_NOTE = ("Zed reads a provider's API key from macOS' keychain only. OpenProgram saves its own gateway key there "
                 "as you connect Zed, for Zed to read; it reads nothing there, and macOS may ask you to allow it. "
                 "Turning this off or disconnecting Zed takes the key out")
KEYCHAIN_NOTE_ZH = ("Zed 只从 macOS 钥匙串读取服务商的 API 密钥。连接 Zed 时，OpenProgram 会在那里保存自己的网关密钥，供 Zed 读取；它不读取其中的内容，"
                    "macOS 可能会请你允许。关闭此项或断开 Zed 时会删除该密钥")
PROCESSES = r"(^|/)(zed|zeditor|zed-editor)( |$)"


def home() -> Path:
    if sys.platform == "darwin":
        return Path.home() / ".config" / "zed"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "Zed"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".config") / "zed"


def config_path() -> Path:
    return home() / "settings.json"


def effort(row: dict[str, Any]) -> str:
    """The reasoning_effort a model is written with, ``""`` for one that doesn't
    think. Zed offers its thinking switch, and its levels, only for a model
    whose reasoning_effort is set, and starts on that level: high, or the
    strongest of the model's own when they all fall short of it."""
    levels = [str(level) for level in row.get("thinking_levels") or [] if level and level != "off"]
    if not row.get("reasoning") and not levels:
        return ""
    best = -1
    for level in levels:
        index = LEVELS.index(level) if level in LEVELS else (
            len(LEVELS) - 1 if level in ("xhigh", "max", "ultra", "persistent") else -1
        )
        best = max(best, index)
    return "high" if best < 0 else LEVELS[best]


def _kept_efforts(path: Path) -> dict[str, Any]:
    """A reasoning_effort already on a model in Zed's settings is kept: the
    user may have picked another level, or "none" to keep it from thinking."""
    from .. import edit
    try:
        doc = edit.load("jsonc", ConfigText.read(path).text, str(path))
    except ConfigUnreadable:
        return {}
    present, listed = edit.get_path(doc, PROVIDER + ".available_models")
    kept = {}
    for entry in listed if present and isinstance(listed, list) else []:
        if isinstance(entry, dict) and entry.get("reasoning_effort") is not None:
            kept[entry.get("name")] = entry["reasoning_effort"]
    return kept


def provider_json(at: Wiring, path: Path) -> dict[str, Any]:
    kept = _kept_efforts(path)
    listed = []
    for row in at.models:
        window = int(row.get("context_window") or 0)
        context = window or context_cap.unknown_window(128000)  # Zed requires a context window for every custom model
        # Zed's max_tokens is the window a prompt and its reply share: it keeps
        # max_output_tokens of it for the reply and lets the prompt fill the rest
        entry: dict[str, Any] = {
            "name": row["id"], "display_name": row.get("name") or row["id"], "max_tokens": context,
            "capabilities": {"tools": True, "images": bool(row.get("vision")), "parallel_tool_calls": False,
                             "prompt_cache_key": False, "chat_completions": True},
        }
        output = int(row.get("max_tokens") or 0)
        if output > 0:
            if not window:
                output = min(output, context)  # the fallback reply cap while the prompt limit is unknown
            entry["max_output_tokens"] = output
            entry["max_tokens"] = context + output
        if row["id"] in kept:
            entry["reasoning_effort"] = kept[row["id"]]
        elif effort(row):
            entry["reasoning_effort"] = effort(row)
        listed.append(entry)
    return {"api_url": zed_reach(at, path), "available_models": listed}


def zed_url(path: Path) -> str:
    """The api_url of Zed's OpenProgram provider, ``""`` without one (magpie ``ZedURL``)."""
    from .. import edit
    try:
        doc = edit.load("jsonc", ConfigText.read(path).text, str(path))
    except ConfigUnreadable:
        return ""
    value = edit.get_path(doc, PROVIDER + ".api_url")[1]
    return value if isinstance(value, str) else ""


def zed_reach(at: Wiring, path: Path) -> str:
    """The address the provider reaches the gateway at (magpie ``zedReach``):
    its api_url where that is the gateway's or a proxy the gateway answers
    through, else the gateway's own (through a bili prefix that was in front
    of it before its port moved)."""
    return reach.reach(zed_url(path), at.base("openai-chat"), at.key)


def _model_now(path: Path) -> Any:
    """``agent.default_model`` as Zed has it now, ``None`` for none."""
    from .. import edit
    try:
        present, value = edit.get_path(edit.load("jsonc", ConfigText.read(path).text, str(path)), MODEL)
    except ConfigUnreadable:
        return None
    return value if present and isinstance(value, dict) else None


def _wire(at: Wiring) -> list[Write]:
    """OpenProgram's provider, its whole (``owns``), the model list a sync
    rewrites; and the model a new thread starts on, which Zed's own picker
    rewrites (a ``Pick``): a reconnect on the same pick (a new port) leaves
    one picked in Zed, and disconnecting puts the user's back only while it
    still names OpenProgram's provider."""
    path = config_path()
    model: Any = {"provider": NAME, "model": at.model}
    if (at.previous.get("values") or {}).get("model") == at.model:
        model = _model_now(path) or model
    return [Write(path, "jsonc", sets={PROVIDER: provider_json(at, path)}, owns=(PROVIDER,), listing=True),
            Write(path, "jsonc", sets={MODEL: model}, picks=(Pick((MODEL,), f"{MODEL}.provider", NAME),))]


def app_path() -> str:
    """The installed Zed bundle, trusted with its credential (a CLI symlink's bundle first)."""
    candidates = [Path.home() / "Applications" / "Zed.app", Path.home() / "Applications" / "Zed Preview.app",
                  Path("/Applications/Zed.app"), Path("/Applications/Zed Preview.app")]
    found = find_tool("zed")
    if found:
        current = Path(os.path.realpath(found))
        for parent in current.parents:
            if parent.name.endswith(".app"):
                candidates.insert(0, parent)
                break
    for candidate in candidates:
        if candidate.is_dir():
            return str(candidate)
    return ""


def permitted() -> bool:
    from ..kept_picks import kept
    return kept("zed").get(KEYCHAIN) == "on"


def _saved() -> tuple[str, str]:
    """The address and the key's mark of the key in macOS' keychain, ``""`` for none."""
    from ..kept_picks import kept
    url, _, mark = kept("zed").get(SAVED, "").rpartition(" ")
    return url, mark


def _note_saved(url: str, mark: str) -> None:
    from ..kept_picks import keep
    keep("zed", {SAVED: f"{url} {mark}" if url else ""})


def _take_out() -> None:
    """The key OpenProgram saved goes out of macOS' keychain again."""
    from .engine import AgentConfigError
    url, _ = _saved()
    if not url:
        return
    try:
        keychain.remove_url_password(url, "Bearer")
    except keychain.CredentialError as exc:
        raise AgentConfigError(f"take Zed's gateway credential out: {exc}", zh=f"移除 Zed 的网关凭据：{exc}") from exc
    _note_saved("", "")


def _apply_kept(picks: dict[str, str]) -> None:
    if picks.get(KEYCHAIN) != "on":
        _take_out()


def save_credential(url: str, key: str) -> None:
    """Zed's key for ``url`` in the system credential store, where GPUI looks it up."""
    from .engine import AgentConfigError
    trusted: list[str] = []
    if sys.platform == "darwin":
        if not permitted():
            raise AgentConfigError("Zed reads its API key from macOS' keychain only: turn on Save Key in Keychain in "
                                   "Zed's advanced settings first, then pick its model",
                                   zh="Zed 只从 macOS 钥匙串读取 API 密钥：请先在 Zed 的高级设置中开启“Save Key in Keychain”，然后选择模型")
        app = app_path()
        if not app:
            raise AgentConfigError("configure Zed gateway credential: cannot find Zed.app to authorize access",
                                   zh="配置 Zed 的网关凭据：找不到 Zed.app，无法授权访问")
        trusted = [app]
    try:
        keychain.save_url_password(url, "Bearer", key, label="zed-github-account", trusted=trusted,
                                   windows_target=f"zed:url={url}", permitted=permitted())
    except keychain.CredentialError as exc:
        raise AgentConfigError(f"configure Zed gateway credential: {exc}", zh=f"配置 Zed 的网关凭据：{exc}") from exc


def _connect(at: Wiring, kept: dict[str, Any]) -> dict[str, Any]:
    from .engine import key_mark
    url = zed_reach(at, config_path())
    if sys.platform != "darwin":
        save_credential(url, at.key)
        return {"credential": url}
    was, mark = _saved()
    if not permitted() and (was or kept.get("credential") == ""):
        _take_out()  # the permission is withdrawn: Zed stays connected, with no key
        return {"credential": ""}
    if (was, mark) == (url, key_mark(at.key)) or not permitted() and kept.get("credential") == url:
        return {"credential": url}  # there already: a re-apply leaves the keychain alone
    save_credential(url, at.key)
    if permitted():
        _note_saved(url, key_mark(at.key))
        if was and was != url:
            try:
                keychain.remove_url_password(was, "Bearer")
            except keychain.CredentialError as exc:
                _log.info("the key saved for Zed at its former address stays: %s", exc)
    return {"credential": url}


def _disconnect(kept: dict[str, Any]) -> None:
    """By the person's act the key goes too; a quit that puts Zed back leaves
    it for the next start, which connects Zed again."""
    from openprogram.host._platform.keychain import in_act
    if in_act():
        _take_out()


def _notice() -> str:
    from .. import stash
    from ..address import worker_base_url
    from .running import any_running
    record = stash.entry("zed") or {}
    if sys.platform == "darwin" and record.get("address") not in (None, worker_base_url(stable=True)):
        return tr("OpenProgram's address changed, and Zed's key for it is saved in macOS' keychain only as you ask: "
                  "pick Zed's model again.",
                  "OpenProgram 的地址已变化，而 Zed 使用的密钥只在你操作时保存到 macOS 钥匙串：请重新选择 Zed 的模型。")
    if (record.get("live") or {}).get("credential") == "":
        return tr("Zed has no key for OpenProgram, as Save Key in Keychain is off: turn it on, or disconnect Zed.",
                  "“Save Key in Keychain”已关闭，因此 Zed 没有 OpenProgram 的密钥：请开启它，或断开 Zed。")
    if any_running(PROCESSES):
        return tr("Restart Zed if it still asks for an API key: OpenProgram has saved its gateway credential "
                  "in the system credential store.",
                  "如果 Zed 仍要求 API 密钥，请重启它：OpenProgram 已把网关凭据保存到系统的凭据存储中。")
    return ""


def agent() -> Agent:
    permission = [Field(KEYCHAIN, "Save Key in Keychain", quiet=True, kept=True, keychain=True,
                        options=lambda: [("on", tr("On", "开启"), tr(KEYCHAIN_NOTE, KEYCHAIN_NOTE_ZH))])] if sys.platform == "darwin" else []
    return Agent(
        id="zed", name="Zed", icon="zed", kind="ide", protocol="openai-chat", bin="zed", dir=home,
        path=config_path, fields=[Field("model", "Model"), *permission], ua=("zed",), wire=_wire,
        notice=_notice, live=Live(connect=_connect, disconnect=_disconnect), apply_kept=_apply_kept,
    )
