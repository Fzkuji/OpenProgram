"""QwenPaw (agentscope-ai/QwenPaw, formerly CoPaw), one row per agent of its own.

After yetone/magpie ``internal/agent/qwenpaw.go`` (MIT License, Copyright (c)
yetone). QwenPaw is a personal assistant app with agents of its own.
Everything is read from its working folder: ``$QWENPAW_WORKING_DIR``, else
``~/.copaw`` when a legacy one is there, else ``~/.qwenpaw`` (resolved, so a
link is followed). Its secret folder is ``$QWENPAW_SECRET_DIR``, which
``<working folder>/.env`` may set too, else ``<working folder>.secret``.

``<working folder>/config.json`` lists the agents (``agents.profiles`` in
``agents.agent_order``); ``default`` is always there, in
``workspaces/default``. Each agent's ``<workspace_dir>/agent.json`` names its
model, ``"active_model": {"provider_id", "model"}``, beside
``fallback_models`` and ``subagent_model``, which stay the user's. Only an
agent whose ``backend`` is ``qwenpaw`` (the default) runs that model. QwenPaw
reads ``agent.json`` again when it changes and asks for the model every
turn.

Providers are files under ``<secret folder>/providers/``. A custom one is the
Provider model as QwenPaw's console saves it: ``id``, ``name``,
``base_url``, ``api_key``, ``chat_model`` (``OpenAIChatModel`` is Chat
Completions), ``is_custom`` and the models in ``extra_models``. Connecting
writes ``custom/openprogram.json`` at the gateway with a key naming QwenPaw
and one model per enabled model, and sets the agent's ``active_model`` to
``{"provider_id": "openprogram", "model": "<provider>/<model>"}``. QwenPaw
encrypts a plain-text ``api_key`` at its next start (``ENC:…``), which is
then kept while the key OpenProgram last wrote there (kept in the stash) is
still the one it would write; another is written over it. What the user
changes in that provider in QwenPaw's console (a model's window, its
generation settings, headers) stays. The provider file is shared by every
agent's row and goes once no connected row's stash names it and no agent's
``agent.json`` names the provider. QwenPaw reads provider files once, at start: the first connect needs
QwenPaw restarted ("Provider 'openprogram' not found" until then).

The agent's ``active_model`` is OpenProgram's pick (``Pick``): disconnecting
puts back the whole object it had before while it still names OpenProgram's
provider, and leaves the user's own once they picked one in QwenPaw. The
model field also lists the models of the user's own providers in QwenPaw
(every custom provider's, a built-in one's with a key), as
``<provider_id>:<model>`` (``Field.with_catalog``); picking one sets the
agent on it and leaves OpenProgram's provider in QwenPaw's list until
disconnect. The effort field is the agent's ``thinking_level``, the user's
own setting (``Field.kept``): written on its own whether connected or not
(``inherit`` for none, a ``thinking_budget`` going with it), never put back.
A connected agent is checked for a backend switched away from QwenPaw's,
OpenProgram's provider gone or switched off, and a plain-text key or address
no longer OpenProgram's.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote, unquote
from openprogram.host._platform.language import tr
from openprogram.state.files.text_encoding import read_text

from .base import ROOT, Agent, Field, Pick, Wiring, Write
from openprogram.host._platform.filesystem import read_json_or_none

PROVIDER_ID = "openprogram"
DEFAULT = "default"
ENCRYPTED = "ENC:"
#: The stash record's field of the plain-text key OpenProgram last wrote.
KEY_WROTE = "key_wrote"
#: The thinking levels QwenPaw names (thinking.py ThinkingControl.efforts), weakest first.
LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
#: The keys of one model in extra_models that are OpenProgram's to say,
#: unless the user changed one in QwenPaw (its config_overrides names it).
MODEL_OWNED = ("id", "name", "source", "supports_image", "supports_multimodal", "supports_tool_calling",
               "max_input_length", "max_input_length_configured", "max_output_length",
               "thinking_param_style", "reasoning_effort_options")
#: The provider file's keys that say it is OpenProgram's at this gateway;
#: the rest QwenPaw or its console rewrite (``Write.loose``).
OWNED = ("id", "base_url", "chat_model", "is_custom")
_ID = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,62}[A-Za-z0-9])$")


def _tilde(value: str) -> Path:
    if value == "~":
        return Path.home()
    if value.startswith("~/") or value.startswith("~\\"):
        return Path.home() / value[2:]
    return Path(value)


def working() -> Path:
    value = os.environ.get("QWENPAW_WORKING_DIR", "").strip()
    if value:
        folder = _tilde(value)
    else:
        folder = Path.home() / ".qwenpaw"
        legacy = Path.home() / ".copaw"
        if legacy.exists():
            folder = legacy
    try:
        return folder.resolve() if folder.exists() else folder
    except OSError:
        return folder


def _dotenv_value(path: Path, name: str) -> str:
    """``name``'s value in a .env file as python-dotenv reads one; the last wins."""
    try:
        lines = read_text(path).splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    found = ""
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        if not sep or key.strip() != name:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] in "\"'":
            end = value.find(value[0], 1)
            if end > 0:
                value = value[1:end]
        elif " #" in value:
            value = value[:value.index(" #")].strip()
        found = value
    return found


def secret(work: Path) -> Path:
    value = os.environ.get("QWENPAW_SECRET_DIR", "").strip() or _dotenv_value(work / ".env", "QWENPAW_SECRET_DIR")
    if not value:
        return Path(str(work) + ".secret")
    return _tilde(value)


def provider_path(work: Optional[Path] = None) -> Path:
    return secret(work or working()) / "providers" / "custom" / f"{PROVIDER_ID}.json"


def profiles(work: Path) -> list[tuple[str, Path]]:
    """QwenPaw's agents, ``(id, workspace)``, in ``agent_order``, the default
    first; those switched off are left out (magpie ``qwenpawProfiles``)."""
    default = (DEFAULT, work / "workspaces" / DEFAULT)
    config = read_json_or_none(work / "config.json")
    if not isinstance(config, dict):
        return [default]
    agents = config.get("agents") if isinstance(config.get("agents"), dict) else {}
    found = agents.get("profiles") if isinstance(agents.get("profiles"), dict) else {}

    def folder(agent_id: str) -> Path:
        entry = found.get(agent_id) if isinstance(found.get(agent_id), dict) else {}
        value = str(entry.get("workspace_dir") or "").strip()
        return _tilde(value) if value else work / "workspaces" / agent_id
    order = [str(i) for i in agents.get("agent_order") or []]
    order += sorted(k for k in found if k not in order)
    out = [(DEFAULT, folder(DEFAULT))]
    for agent_id in order:
        if agent_id == DEFAULT or not _ID.match(agent_id) or any(agent_id == o for o, _ in out):
            continue
        entry = found.get(agent_id)
        if isinstance(entry, dict) and entry.get("enabled") is False:
            continue
        out.append((agent_id, folder(agent_id)))
    return out


def backend(path: Path) -> str:
    data = read_json_or_none(path)
    value = data.get("backend") if isinstance(data, dict) else None
    return (str(value).strip() if value else "") or "qwenpaw"


def efforts(levels: list[str]) -> list[str]:
    lowered = {str(level).lower() for level in levels}
    return [level for level in LEVELS if level in lowered]


def model_entry(model: dict[str, Any]) -> dict[str, Any]:
    """One model as QwenPaw's ModelInfo, added by the user. Every one takes
    tools; a window under QwenPaw's least (1000) or not known is left to its
    default. QwenPaw applies an agent's thinking level only to a model whose
    card says how it thinks: ``thinking_param_style`` ``effort`` sends it as
    ``reasoning_effort``, held to the model's levels (``None`` takes back
    what was said before)."""
    entry: dict[str, Any] = {"id": model["id"], "name": model.get("name") or model["id"], "source": "user",
                             "supports_image": bool(model.get("vision")),
                             "supports_multimodal": bool(model.get("vision")), "supports_tool_calling": True}
    window = int(model.get("context_window") or 0)
    if window >= 1000:
        entry["max_input_length"], entry["max_input_length_configured"] = window, True
    if model.get("max_tokens"):
        entry["max_output_length"] = int(model["max_tokens"])
    levels = efforts(model.get("thinking_levels") or [])
    entry["thinking_param_style"] = "effort" if levels else None
    entry["reasoning_effort_options"] = levels or None
    return entry


def extra_models(models: list[dict[str, Any]], had: Any) -> list[dict[str, Any]]:
    """The models, what QwenPaw or the user changed in them kept (magpie ``qwenpawProviderJSON``)."""
    was = {item.get("id"): item for item in (had if isinstance(had, list) else []) if isinstance(item, dict)}
    out = []
    for model in models:
        entry = model_entry(model)
        have = was.get(model["id"])
        if have is not None:
            overrides = have.get("config_overrides") if isinstance(have.get("config_overrides"), list) else []
            for key, value in have.items():
                # what QwenPaw filled in where OpenProgram says nothing stays too
                if key not in MODEL_OWNED or key in overrides or key not in entry:
                    entry[key] = value
        for key in [k for k, v in entry.items() if v is None and k not in (have or {})]:
            del entry[key]
        out.append(entry)
    return out


def _wire_for(workspace: Path):
    def wire(at: Wiring) -> list[Write]:
        from .. import edit
        from ..keys import token_for
        from .engine import AgentConfigError
        path = workspace / "agent.json"
        text = edit.ConfigText.read(path)
        if not text.exists:
            raise AgentConfigError(f"QwenPaw has no {path} yet: start QwenPaw once (qwenpaw app) so it writes "
                                   "its agents' settings, then connect it",
                                   zh=f"QwenPaw 还没有 {path}：请先启动一次 QwenPaw（qwenpaw app），让它写入 Agent 的设置，然后连接")
        doc = edit.load("json", text.text, str(path))
        kind = str(doc.get("backend") or "").strip() or "qwenpaw"
        if kind != "qwenpaw":
            raise AgentConfigError(f"this QwenPaw agent runs on the {kind} backend, which doesn't use QwenPaw's "
                                   "models; switch it to QwenPaw's own backend first",
                                   zh=f"这个 QwenPaw Agent 使用 {kind} 后端，不使用 QwenPaw 的模型；请先切换到 QwenPaw 自己的后端")
        prov = provider_path()
        ptext = edit.ConfigText.read(prov)
        have = edit.load("json", ptext.text, str(prov)) if ptext.exists else {}
        keep: dict[str, Any] = {"id": PROVIDER_ID, "name": "OpenProgram", "base_url": at.base("openai-chat"),
                                "chat_model": "OpenAIChatModel", "is_custom": True}
        # one key for every agent's row: they share the one provider file.
        # An encrypted key can't be read back: it is kept while it is the one
        # OpenProgram last wrote in plain text (magpie unstashPeek(keyWrote)),
        # else it is another instance's or an old one and is written anew
        key = token_for("qwenpaw")
        if not (str(have.get("api_key") or "").startswith(ENCRYPTED) and key in _keys_wrote()):
            keep["api_key"] = key
        at.record[KEY_WROTE] = key
        for key, value in {"enabled": True, "support_model_discovery": False, "support_connection_check": False,
                           "models": [], "generate_kwargs": {}, "custom_headers": {},
                           "snapshot_schema_version": 2}.items():
            if key not in have:
                keep[key] = value
        keep["extra_models"] = extra_models(at.models, have.get("extra_models"))
        current = doc.get("active_model")
        if own_pick(at.model):
            # one of the user's own providers' models: OpenProgram's provider
            # stays in QwenPaw's list until disconnect (magpie's model Set)
            pid, model = own_ref(at.model)
            slot = {"provider_id": pid, "model": model}
        else:
            slot = {"provider_id": PROVIDER_ID, "model": at.model}
        if isinstance(current, dict):
            if (at.syncing or at.same_pick) and current.get("provider_id") and current.get("model"):
                # a model picked in QwenPaw since stays through a rewrite of
                # the address or key
                slot = dict(current)
            else:
                slot = {**current, **slot}
        return [
            # the provider file is OpenProgram's whole and every agent's (Write.shared): it goes
            # when the last agent whose stash names it disconnects. QwenPaw encrypts the key and
            # its console changes the rest; only where it points (id, base_url, chat_model,
            # is_custom) says the file is still this gateway's.
            Write(prov, "json", sets=keep, listing=True, owns=(ROOT,), shared=True,
                  loose=tuple(k for k in keep if k not in OWNED)),
            # the whole active_model goes back while it still names
            # OpenProgram's provider (magpie unstash(keyWas)); the user's own
            # pick stays
            Write(path, "json", sets={"active_model": slot},
                  picks=(Pick(("active_model",), on="active_model.provider_id", want=PROVIDER_ID),)),
        ]
    return wire


def _keys_wrote() -> set[str]:
    """The plain-text keys OpenProgram last wrote in the provider file, as any
    QwenPaw row's stash record keeps it."""
    from .. import stash
    return {str(record.get(KEY_WROTE)) for agent_id, record in stash.load().items()
            if (agent_id == "qwenpaw" or agent_id.startswith("qwenpaw#")) and isinstance(record, dict)
            and record.get(KEY_WROTE)}


def names_provider(prov: Path) -> bool:
    """An agent of QwenPaw's still names OpenProgram's provider: its active
    model, its subagent model or a fallback (magpie ``qwenpawNamesMagpie``)."""
    work = working()
    if prov != provider_path(work):
        return False
    for _agent_id, workspace in profiles(work):
        data = read_json_or_none(workspace / "agent.json")
        if not isinstance(data, dict):
            continue
        named = [data.get("active_model"), data.get("subagent_model"),
                 *(data.get("fallback_models") if isinstance(data.get("fallback_models"), list) else [])]
        if any(isinstance(model, dict) and model.get("provider_id") == PROVIDER_ID for model in named):
            return True
    return False


def own_pick(ref: str) -> bool:
    """A pick of one of the user's own providers' models, ``<provider_id>:<model>``
    (the model quoted), not one of OpenProgram's ``<provider>/<model>``."""
    return ":" in ref and "/" not in ref


def own_value(provider_id: str, model: str) -> str:
    return f"{provider_id}:{quote(model, safe='')}"


def own_ref(value: str) -> tuple[str, str]:
    provider_id, _, model = value.partition(":")
    return provider_id, unquote(model)


def _active(workspace: Path) -> dict[str, Any]:
    data = read_json_or_none(workspace / "agent.json")
    active = data.get("active_model") if isinstance(data, dict) else None
    return active if isinstance(active, dict) else {}


def own_models(work: Optional[Path] = None, current: Optional[dict[str, Any]] = None) -> list[tuple[str, str]]:
    """The models of the user's own providers in QwenPaw, for the picker
    beside OpenProgram's: every custom provider's, and a built-in one's when
    it has a key; one switched off or a model removed from it is left out.
    The one the agent is on is listed whatever it is (magpie ``qwenpawOwn``)."""
    providers = secret(work or working()) / "providers"
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for kind in ("custom", "builtin"):
        try:
            files = sorted((providers / kind).glob("*.json"))
        except OSError:
            files = []
        for file in files:
            data = read_json_or_none(file)
            if not isinstance(data, dict):
                continue
            pid = str(data.get("id") or "")
            if not pid or pid == PROVIDER_ID or data.get("enabled") is False:
                continue
            if kind == "builtin" and not data.get("api_key"):
                continue
            removed = {str(r) for r in data.get("removed_model_ids") or [] if r}
            name = str(data.get("name") or pid)
            for listed in ("models", "extra_models"):
                for model in data.get(listed) or []:
                    if not isinstance(model, dict):
                        continue
                    mid = str(model.get("id") or "")
                    value = own_value(pid, mid)
                    if not mid or mid in removed or value in seen:
                        continue
                    seen.add(value)
                    out.append((value, f"{name} / {model.get('name') or mid}"))
    pid, model = str((current or {}).get("provider_id") or ""), str((current or {}).get("model") or "")
    if pid and model and pid != PROVIDER_ID and own_value(pid, model) not in seen:
        out.append((own_value(pid, model), f"{pid} / {model}"))
    return out


def _efforts_at(workspace: Path) -> list[tuple[str, str]]:
    """The thinking levels QwenPaw names; none is off, as OpenProgram's models
    declare none, and a level set in QwenPaw (off, budget) is listed as it is."""
    options = [(level, level) for level in LEVELS]
    data = read_json_or_none(workspace / "agent.json")
    level = str(data.get("thinking_level") or "") if isinstance(data, dict) else ""
    if level in ("off", "budget"):
        options.append((level, level))
    return options


def set_effort(workspace: Path, value: str) -> None:
    """The agent's ``thinking_level``: ``value``, ``inherit`` (the model's own)
    for none; a ``thinking_budget`` goes, as QwenPaw takes one with the budget
    level alone (magpie's effort field ``Set``)."""
    from .. import edit
    from .engine import AgentConfigError
    path = workspace / "agent.json"
    text = edit.ConfigText.read(path)
    if not text.exists:
        raise AgentConfigError(f"QwenPaw has no {path} yet: start QwenPaw once (qwenpaw app) so it writes "
                               "its agents' settings",
                               zh=f"QwenPaw 还没有 {path}：请先启动一次 QwenPaw（qwenpaw app），让它写入 Agent 的设置")
    doc = edit.load("json", text.text, str(path))
    level = str(doc.get("thinking_level") or "")
    if value == level and value in ("budget", "off"):
        return
    if value and value not in LEVELS:
        raise AgentConfigError(f"QwenPaw has no thinking level {value!r}", zh=f"QwenPaw 没有思考强度 {value}")
    want = value or "inherit"
    if level == want and "thinking_budget" not in doc:
        return
    new = edit.edit("json", text.text, sets={"thinking_level": want},
                    deletes=["thinking_budget"] if "thinking_budget" in doc else [], where=str(path))
    if new != text.text:
        text.write(new)


def _effort_hooks(agent_id: str, workspace: Callable[[], Path]):
    def apply_kept(picks: dict[str, str]) -> None:
        set_effort(workspace(), picks.get("effort", ""))

    def after(written: bool, _record: dict[str, Any]) -> None:
        # an effort picked with a connect; none leaves QwenPaw's own level
        from ..kept_picks import kept
        if written:
            effort = kept(agent_id).get("effort", "")
            if effort:
                set_effort(workspace(), effort)
    return apply_kept, after


def _check_for(workspace: Callable[[], Path]) -> Callable[[], str]:
    def check() -> str:
        """What keeps a connected agent off the gateway (magpie qwenpaw ``Check``)."""
        path = workspace() / "agent.json"
        if _active(workspace()).get("provider_id") != PROVIDER_ID:
            return ""
        kind = backend(path)
        if kind != "qwenpaw":
            return tr(f"this QwenPaw agent's backend (agent.json) is {kind}, which doesn't use its model, "
                      "so it no longer asks OpenProgram",
                      f"这个 QwenPaw Agent 的后端（agent.json）是 {kind}，不使用它的模型，因此不再请求 OpenProgram")
        prov = provider_path()
        if not prov.exists():
            return tr(f"OpenProgram's provider is gone from QwenPaw's {prov} — connect it again",
                      f"QwenPaw 的 {prov} 中已没有 OpenProgram 服务商，请重新连接")
        data = read_json_or_none(prov)
        if not isinstance(data, dict):
            return ""
        if data.get("enabled") is False:
            return tr(f"OpenProgram's provider is switched off in QwenPaw ({prov.name}), so it no longer asks OpenProgram",
                      f"OpenProgram 服务商在 QwenPaw 中已停用（{prov.name}），因此不再请求 OpenProgram")
        from ..address import PROTOCOL_PATHS, worker_base_url
        from ..keys import token_for
        base = worker_base_url() + "/gateway" + PROTOCOL_PATHS["openai-chat"]
        url = str(data.get("base_url") or "")
        if not url:
            return tr(f"QwenPaw's base_url ({prov.name}) is gone, so it no longer reaches OpenProgram",
                      f"QwenPaw 的 base_url（{prov.name}）已不存在，因此不再连接到 OpenProgram")
        if url.rstrip("/").replace("://localhost:", "://127.0.0.1:", 1) != base:
            return tr(f"QwenPaw's base_url ({prov.name}) is {url}, not OpenProgram's gateway at {base}",
                      f"QwenPaw 的 base_url（{prov.name}）是 {url}，不是 OpenProgram 的网关 {base}")
        # an encrypted key can't be read back: only a plain one is checked
        key = str(data.get("api_key") or "")
        if not key:
            return tr(f"QwenPaw's api_key ({prov.name}) is gone, so it no longer reaches OpenProgram",
                      f"QwenPaw 的 api_key（{prov.name}）已不存在，因此不再连接到 OpenProgram")
        if not key.startswith(ENCRYPTED) and key != token_for("qwenpaw"):
            return tr(f"QwenPaw's api_key ({prov.name}) was changed, so OpenProgram's gateway won't take its requests",
                      f"QwenPaw 的 api_key（{prov.name}）已被更改，因此 OpenProgram 的网关不会接受它的请求")
        return ""
    return check


def _notice() -> str:
    return tr("QwenPaw reads its providers at start-up — restart QwenPaw once after connecting it, and after "
              "OpenProgram's models change; a model picked for an agent after that is used from its next message.",
              "QwenPaw 在启动时读取服务商；连接后以及 OpenProgram 的模型变化后，请重启一次 QwenPaw；此后为 Agent 选择的模型从它的下一条消息起使用。")


def _fields(workspace: Callable[[], Path]) -> list[Field]:
    return [Field("model", "Model", options=lambda: own_models(current=_active(workspace())), with_catalog=True),
            Field("effort", "Effort", quiet=True, options=lambda: _efforts_at(workspace()), kept=True)]


def _default() -> Path:
    return profiles(working())[0][1]


def agent() -> Agent:
    apply_kept, after = _effort_hooks("qwenpaw", _default)
    return Agent(
        id="qwenpaw", name="QwenPaw", icon="qwenpaw", kind="app", protocol="openai-chat", bin="qwenpaw",
        dir=working, path=lambda: _default() / "agent.json", fields=_fields(_default),
        wire=lambda at: _wire_for(_default())(at), notice=_notice, shared_used=names_provider,
        check=_check_for(_default), apply_kept=apply_kept, after=after,
    )


def extra_agents() -> list[Agent]:
    """QwenPaw's other agents on the gateway, a row each."""
    work = working()
    rows: list[Agent] = []
    if not work.is_dir():
        return rows
    for agent_id, workspace in profiles(work)[1:]:
        path = workspace / "agent.json"
        if not path.is_file() or backend(path) != "qwenpaw":
            continue
        data = read_json_or_none(path)
        name = str(data.get("name") or "").strip() if isinstance(data, dict) else ""
        row_id = f"qwenpaw#{agent_id}"
        where = (lambda w=workspace: w)
        apply_kept, after = _effort_hooks(row_id, where)
        rows.append(Agent(
            id=row_id, name=f"QwenPaw · {name or agent_id}", icon="qwenpaw", kind="app",
            protocol="openai-chat", path=lambda p=path: p, wire=_wire_for(workspace), fields=_fields(where),
            notice=_notice, shared_used=names_provider, check=_check_for(where),
            apply_kept=apply_kept, after=after,
        ))
    return rows
