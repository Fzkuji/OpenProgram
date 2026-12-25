"""Bub (bubbuild/bub, the ``bub`` CLI; ``$BUB_HOME/config.yml``, default ``~/.bub``).

After yetone/magpie ``internal/agent/bub.go`` (MIT License, Copyright (c)
yetone). Bub keeps its settings in ``config.yml`` in ``$BUB_HOME`` (a ``~``
at its start is the home folder), else ``~/.bub``. Its model is the
top-level ``model``, ``<provider>:<model>`` split at the first colon, and a
provider of the user's naming is an entry of ``providers``: ``{type,
api_key, api_base, headers}``, where ``type`` is one of Republic's providers.
A named provider's ``api_key`` and ``api_base`` win over the top-level ones
and over ``BUB_<PROVIDER>_API_KEY``.

Republic, the model library Bub 0.6 runs on, has a provider type for a local
model gateway (``republic/providers/magpie.py``): Chat Completions at
``<base>/chat/completions``, with the session's id as ``x-session-id`` and
``prompt_cache_key``. So connecting adds ``providers.openprogram`` (that type,
``api_base`` the gateway's ``/v1``, ``api_key`` Bub's own key) and points
``model`` at ``openprogram:<provider>/<model>``. Bub lists that provider's
models itself from the gateway's ``/v1/models``, so no model list is
written. Bub 0.5 ran on any-llm, which has no such type: a ``bub`` found on
that version gets type ``openai``, the same gateway as Chat Completions
(:func:`provider_type`).

The entry is OpenProgram's whole: a key the user adds to it (``headers``)
stays while connected, and it goes on disconnect, an emptied ``providers``
with it; an entry the user had named ``openprogram`` comes back. ``model``
goes back to what the user had while it still names OpenProgram's provider;
one the user picked since stays. Every other key of the file, and its
comments, stay as written. Bub's requests say ``bub/<version>``, its id.

The model field offers Bub's own models beside OpenProgram's (magpie
``bubOwn``): the model Bub started on before OpenProgram, while connected,
and the one it starts on now when that isn't OpenProgram's. Bub's own
providers are its config's, whose models OpenProgram doesn't list. Picking
one takes OpenProgram out of Bub, as Disconnect does, and makes it Bub's
``model`` (``own_pick``).
"""
from __future__ import annotations

import glob
import os
from pathlib import Path

from openprogram.host._platform.language import chinese_of, tr

from .base import Agent, Field, Pick, Wiring, Write, agent_dir, find_tool, taken
from .model_rows import PROVIDER_ID

#: OpenProgram's provider in Bub's config.yml.
ENTRY = f"providers.{PROVIDER_ID}"
#: Republic's provider type for a local model gateway.
GATEWAY_TYPE = "magpie"
NOTICE = "Bub reads its settings at start-up — restart open bub sessions to use this."
NOTICE_ZH = "Bub 在启动时读取设置；请重启已打开的 bub 对话。"


def home() -> Path:
    """Bub's folder: ``$BUB_HOME`` (``~`` expanded), else ``~/.bub``."""
    value = (os.environ.get("BUB_HOME") or "").strip()
    if value:
        if value.startswith("~"):
            rest = value[1:]
            if rest == "" or rest[0] in "/\\":
                return Path.home() / rest.lstrip("/\\")
        return Path(value)
    return Path.home() / ".bub"


def config_path() -> Path:
    return home() / "config.yml"


def provider_type(binary: str) -> str:
    """The provider type OpenProgram's entry takes for the ``bub`` at
    ``binary``: Republic's gateway type, unless that bub runs on Bub 0.5's
    any-llm, which has none (an unknown type stops Bub at start). Where
    Bub's packages can't be read it is the gateway type, Bub 0.6's."""
    if not binary:
        return GATEWAY_TYPE
    venv = Path(os.path.realpath(binary)).parent.parent
    for site in ("lib/python*/site-packages", "Lib/site-packages"):
        for found in sorted(glob.glob(str(venv / site))):
            packages = Path(found)
            if (packages / "republic" / "providers" / "magpie.py").exists():
                return GATEWAY_TYPE
            if (packages / "any_llm").exists() and not (packages / "republic").exists():
                return "openai"
    return GATEWAY_TYPE


def _wire(at: Wiring) -> list[Write]:
    entry = {"type": provider_type(find_tool("bub")), "api_base": at.base("openai-chat"), "api_key": at.key}
    sets = {ENTRY: entry}
    picks: tuple[Pick, ...] = ()
    if not at.syncing:
        # Bub's model is the user's to change in config.yml: it goes back on
        # disconnect only while it still names OpenProgram's provider
        sets["model"] = f"{PROVIDER_ID}:{at.model}"
        picks = (Pick(("model",), "model", {"prefix": f"{PROVIDER_ID}:"}),)
    return [Write(config_path(), "yaml", sets=sets, owns=(ENTRY,), picks=picks)]


def _detect() -> bool:
    """Its config, its folder, or its command. A folder holding only the MCP
    servers OpenProgram's library gives the bub-mcp plugin (``mcp.json``) is
    no sign of Bub."""
    folder = home()
    if taken(folder):
        return False
    if config_path().is_file():
        return True
    if folder.is_dir() and agent_dir(folder, "mcp.json"):
        return True
    return bool(find_tool("bub"))


def _notice() -> str:
    from .running import any_running
    return tr(NOTICE, NOTICE_ZH) if any_running(r"(^|/)bub( |$)") else ""


def _before() -> str:
    """The model Bub started on before OpenProgram, while connected; ``""``
    for none (magpie's stashed pick)."""
    from .. import stash
    try:
        record = stash.entry("bub") or {}
    except stash.StashUnreadable:
        return ""
    files = record.get("files") or {}
    kept = (files.get(os.path.realpath(config_path())) or files.get(str(config_path())) or {}).get("originals") or {}
    original = kept.get("model") or {}
    value = original.get("value") if original.get("had") else None
    return value if isinstance(value, str) else ""


def own_options() -> list[tuple[str, str]]:
    """Bub's own models for the picker (magpie ``bubOwn``): the one it started
    on before OpenProgram and the one it starts on now, none of them
    OpenProgram's."""
    from .model_rows import read_doc
    doc = read_doc("yaml", config_path())
    now = doc.get("model") if isinstance(doc, dict) else None
    out: list[tuple[str, str]] = []
    for value in (_before(), now if isinstance(now, str) else ""):
        if not value or value.startswith((f"{PROVIDER_ID}:", f"{PROVIDER_ID}/")) \
                or any(value == seen for seen, _label in out):
            continue
        out.append((value, tr(f"{value} · Bub's own", f"{value} · Bub 自带")))
    return out


def set_own(value: str) -> None:
    """Make ``value``, one of Bub's own models, the one it starts on (magpie's
    model ``Set`` of a value not magpie's)."""
    from .. import edit
    from .engine import AgentConfigError
    path = config_path()
    try:
        text = edit.ConfigText.read(path)
        new = edit.edit("yaml", text.text, sets={"model": value}, where=str(path))
        if new != text.text:
            path.parent.mkdir(parents=True, exist_ok=True)
            text.write(new)
    except (OSError, edit.ConfigUnreadable) as exc:
        raise AgentConfigError(f"{exc}; it was left unchanged", zh=f"{chinese_of(exc) or exc}；保持原样") from exc


def agent() -> Agent:
    from .own_pick import attach
    return attach(Agent(
        id="bub", name="Bub", icon="bub", kind="cli", protocol="openai-chat", bin="bub", dir=home,
        path=config_path, fields=[Field("model", "Model", options=own_options, with_catalog=True)], wire=_wire,
        detect=_detect, detect_only=True, notice=_notice,
    ), set_own)
