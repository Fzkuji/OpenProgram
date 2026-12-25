"""oi (egoist/oi, oi.egoist.dev; ``$XDG_CONFIG_HOME/oi/config.json``, default ``~/.config/oi``).

After yetone/magpie ``internal/agent/oi.go`` (MIT License, Copyright (c)
yetone). oi keeps its settings in ``config.json`` in ``$XDG_CONFIG_HOME/oi``,
else ``~/.config/oi``, on every system (on Windows the home is
``USERPROFILE``); a project's ``.oi/config.json`` goes over it key by key.
Its model is the top-level ``model``, ``<provider>/<model>`` split at the
first ``/``, and a provider of the user's own is an entry of ``providers``:
``{api, base_url, api_key, headers, models: {<id>: {name, context,
max_output, reasoning, images}}}``. ``api_key`` may only name an environment
variable or a keychain item, never hold a key; a provider with none on a
loopback ``base_url`` is sent ``Bearer local``. So the gateway's key is a
segment of the entry's ``base_url`` (``Agent.path_keyed``), and the bearer
oi sends is neither checked nor passed on.

Connecting writes ``providers.openprogram``, Chat Completions at the
gateway's ``/v1`` with the models picked for oi (its Models field, every
enabled model unless some are picked), and points ``model`` at
``openprogram/<provider>/<model>``. oi reads a config model's window and
reply limit from this file alone (128000 and 16384 without them), so both
are written; a model that thinks or takes images says so. The entry is
OpenProgram's whole: a key the user adds to it (``headers``) stays while
connected, and it goes on disconnect, an emptied ``providers`` with it,
an entry of the user's own named ``openprogram`` coming back. ``model``
goes back to what the user had while it still names OpenProgram's
provider; a file OpenProgram made goes again once nothing else is in it.
oi's requests say ``oi/<version>``, its id.

The model field offers the model oi starts on now beside OpenProgram's, when
that isn't OpenProgram's (magpie oi's model ``Options``). Picking it takes
OpenProgram out of oi, as Disconnect does, and makes it oi's ``model``
(``own_pick``).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from openprogram.host._platform.language import chinese_of, tr

from .base import Agent, Field, Pick, Wiring, Write
from .model_rows import PROVIDER_ID, PROVIDER_NAME, config_home, efforts, images, listed, listed_field, max_tokens, name, window

ENTRY = f"providers.{PROVIDER_ID}"
NOTICE = "oi reads its config at start-up — restart open oi sessions to use this."
NOTICE_ZH = "oi 在启动时读取配置；请重启已打开的 oi 对话。"


def home() -> Path:
    return Path(config_home()) / "oi"


def config_path() -> Path:
    return home() / "config.json"


def provider_entry(models: list[dict[str, Any]], v1: str) -> dict[str, Any]:
    """OpenProgram's entry in oi's ``providers`` (magpie ``oiProviderJSON``).
    It has no ``api_key``: oi refuses one written out."""
    listed_models: dict[str, Any] = {}
    for model in models:
        entry: dict[str, Any] = {"name": name(model)}
        # oi sends reasoning_effort only for a model marked reasoning, and
        # takes every level for one with none listed; the gateway fits them
        if model.get("reasoning") or efforts(model):
            entry["reasoning"] = True
        if images(model):
            entry["images"] = True
        if window(model):
            entry["context"] = window(model)
        if max_tokens(model):
            entry["max_output"] = max_tokens(model)
        listed_models[model["id"]] = entry
    return {"name": PROVIDER_NAME, "api": "openai-completions", "base_url": v1, "models": listed_models}


def _wire(at: Wiring) -> list[Write]:
    path = config_path()
    writes = [Write(path, "json", sets={ENTRY: provider_entry(listed(at.values, at.models), at.base("openai-chat"))},
                    owns=(ENTRY,), listing=True)]
    if not at.syncing:
        writes.append(Write(path, "json", sets={"model": f"{PROVIDER_ID}/{at.model}"},
                            picks=(Pick(("model",), "model", {"prefix": f"{PROVIDER_ID}/"}),)))
    return writes


def _notice() -> str:
    from .running import any_running
    return tr(NOTICE, NOTICE_ZH) if any_running(r"(^|/)oi( |$)") else ""


def own_options() -> list[tuple[str, str]]:
    """oi's own model for the picker: the one it starts on now, unless it is
    OpenProgram's (magpie oi's ``Options``)."""
    from .model_rows import read_doc
    doc = read_doc("json", config_path())
    now = doc.get("model") if isinstance(doc, dict) else None
    if not isinstance(now, str) or not now or now.startswith(f"{PROVIDER_ID}/"):
        return []
    return [(now, now)]


def set_own(value: str) -> None:
    """Make ``value``, oi's own model, the one it starts on (magpie's model
    ``Set`` of a value not magpie's)."""
    from .. import edit
    from .engine import AgentConfigError
    path = config_path()
    try:
        text = edit.ConfigText.read(path)
        new = edit.edit("json", text.text, sets={"model": value}, where=str(path))
        if new != text.text:
            path.parent.mkdir(parents=True, exist_ok=True)
            text.write(new)
    except (OSError, edit.ConfigUnreadable) as exc:
        raise AgentConfigError(f"{exc}; it was left unchanged", zh=f"{chinese_of(exc) or exc}；保持原样") from exc


def agent() -> Agent:
    from .own_pick import attach
    return attach(Agent(
        id="oi", name="oi", icon="oi", kind="cli", protocol="openai-chat", bin="oi", dir=home, path=config_path,
        fields=[Field("model", "Model", options=own_options, with_catalog=True), listed_field()], path_keyed=True,
        wire=_wire, notice=_notice,
    ), set_own)
