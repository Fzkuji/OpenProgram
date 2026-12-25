"""The Codex desktop app (``$CODEX_HOME/config.toml``, default ``~/.codex``).

After yetone/magpie ``internal/agent/codex.go``, ``codex_profile.go``,
``codex_async.go``, ``codex_compact_held.go`` and ``gone.go`` (MIT License,
Copyright (c) yetone). Signed in to ChatGPT, Codex is put beside its sign-in
by default (below, magpie's Join); otherwise, or with the Sign-in field
(``login``, magpie's sign-in field) at OpenProgram API or OpenProgram
gateway, the gateway is a provider of its own. As a provider, connecting
writes ``model_provider = "openprogram"`` and ``model = "<provider>/<model>"``
at the top level and a ``[model_providers.openprogram]`` table with the
gateway's ``base_url``, ``wire_api = "responses"`` and the gateway key as
``experimental_bearer_token``, and ``requires_openai_auth = true`` there
while Codex is signed in to a ChatGPT account with room (:func:`openai_auth`)
and the sign-in isn't OpenProgram gateway: without it the Codex app takes
the provider as an identity of no account and drops its ChatGPT chats,
remote control and cloud tasks; with it Codex still sends the gateway's
key, never its sign-in. Disconnecting puts ``model_provider`` and ``model``
back; the table stays, because Codex cannot reopen a thread started on a
provider whose table is gone.

A ``model_reasoning_effort`` the model doesn't take becomes its nearest
level, and the Codex app's ``[desktop] enabled-reasoning-efforts`` gets the
efforts the gateway's models take that it leaves out (its picker offers
only those). Detection checks the desktop installation.

The model fields, after magpie's:

* ``subagent``: ``[agents] default_subagent_model``, the model a spawned
  subagent starts on when the lead names none (unset, the lead's own).
* ``memories``: ``[memories] extract_model`` and ``consolidation_model``,
  one pick for both, the model Codex writes its memories with (unset,
  Codex takes models of its own whatever its model).
The legacy profile-only record is still readable during migration. The
terminal has its own settings row and native config in :mod:`codex_cli`.

Background compaction (magpie ``codex_async.go``): Codex (0.163 on) starts a
compaction of its own while a turn runs only on a provider whose
``capabilities.remote_compaction`` is ``"v2"``, which it gives OpenAI's own
alone; the gateway answers it at ``/responses/compact``. So where the
feature is on in the config (the user's own ``[features] async_compaction``,
or OpenProgram's when its Background Compaction field is on) the provider table gets that
capability. The feature's table form is read only from
:data:`ASYNC_TABLE_FROM` on: an older Codex stops loading a config holding
it, so the table is written only when every Codex reading the config is
known to be new enough, the bare ``async_compaction = true`` otherwise. A
value the user set is theirs and is never written over.

The Codex app reads the same ``config.toml``: ``model_catalog_json`` names
the gateway's models for its picker (``openprogram-models.json``, rewritten
whenever the catalog changes), and the app's app-server is restarted and its
threads moved when the route changes (``codex_app.py``).

Beside ChatGPT (``login`` ``""`` or ``chatgpt``, magpie's ChatGPT and
Always ChatGPT, its ``Join``): while Codex is signed in to ChatGPT (in its
``auth.json``, ``codex_store.py``; one that keeps its sign-in in the keychain
or its encrypted auth storage, which are never read, stays beside it or is put there by ``chatgpt``) and on OpenAI's
built-in provider (none of the user's own), connecting writes ``openai_base_url`` at the gateway's Codex path under the
agent's path key (``codex_beside.join_url``) and the model, takes out a
``model_provider`` of OpenProgram's, and keeps the provider table for the
threads started on it. Codex keeps its sign-in, its ChatGPT models, chats
and threads; the gateway serves OpenProgram's models and passes ChatGPT's own
on to OpenAI on Codex's own sign-in (``codex_beside.py``). Where the Codex
app is installed its picker is given the backend's list with OpenProgram's
after it as ``openprogram-desktop-models.json`` (magpie's desk list); a
Codex not signed in to ChatGPT, or on a provider of the user's, is wired as
a provider. With ``""``, while the Codex app holds the account (out of its
allowance, no credits left: ``codex_accounts.held``) and no other account in
turn has room, OpenProgram becomes its provider with no ChatGPT account
(``out``, magpie's takeover ``codex.out``) so the app still sends, and it
goes back beside the sign-in once the account has room; ``chatgpt`` never
takes over. ``api`` (OpenProgram API) has OpenProgram as Codex's provider,
the app keeping its ChatGPT account while it has room; ``gateway``
(OpenProgram gateway) has it the provider with the app on no ChatGPT
account at all, OpenProgram's own providers (its ChatGPT sign-ins among
them) serving every model.

The ChatGPT Account field (``account``, a kept choice) lists the accounts
OpenProgram remembers for Codex (``codex_logins.py``) and signs Codex and
its app in to one, connected or not; Accounts in Turn (``turn``) puts some
of them in turn, in order, for Codex's turns on ChatGPT's own models when
the one it is on is spent and for its sign-in to move on to
(``codex_accounts.py``, magpie ``SwitchWhenSpent``). The accounts page's
policies are quiet kept fields beside them (``codex_policy.py``): Routing
(how the turns spread: Quota first by default, In order, Until used up,
Before expiry one by one, In turn, Least used first, Use before expiry, By
weight, Free first, Speed first), Keep Signed In (the account it is on, one
of its accounts, or only switching its sign-in), Usage Caps, Credits,
Weights and Access Token Only, per account.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.language import tr

from .base import Agent, App, Field, Wiring, Write, find_tool, tool_env, worded

PROVIDER_ID = "openprogram"
PROVIDER_TABLE = f"model_providers.{PROVIDER_ID}"
#: The file ``codex -p openprogram`` reads (magpie ``codexProfileFile``).
PROFILE_FILE = f"{PROVIDER_ID}.config.toml"
#: The ``async`` field's choices (magpie's Settings switch Background
#: compaction, ``codexAsyncCompact``, and its share of the model's window,
#: ``codexAsyncCompactPercent``): ``"on"`` at Codex's own share (65%), a
#: number at that share; ``""`` leaves it off.
ASYNC_CHOICES = [("on", "On, at Codex's own 65%"), ("50", "On, at 50%"), ("75", "On, at 75%"),
                 ("85", "On, at 85%")]
ASYNC_CHOICES_ZH = {"on": ("开启，使用 Codex 自己的 65%",), "50": ("开启，50%",), "75": ("开启，75%",), "85": ("开启，85%",)}

#: The ``login`` field's choices (magpie's sign-in field). ``""`` (magpie's
#: ChatGPT) has OpenProgram's models join Codex's own beside its ChatGPT
#: sign-in, OpenProgram its provider only while the Codex app holds the
#: account.
LOGIN_CHOICES = [
    ("chatgpt", "Always ChatGPT",
     "as the default, where OpenProgram's models join Codex's own beside its ChatGPT sign-in, and kept so "
     "while the Codex app holds its account: OpenProgram never becomes Codex's provider. The Codex app may "
     "then send nothing till the account has room; Codex CLI goes on through OpenProgram"),
    ("api", "OpenProgram API",
     "OpenProgram is Codex's provider, with OpenProgram's models only; the Codex app keeps its ChatGPT "
     "account (its chats, projects and Chrome control) while the account has room"),
    ("gateway", "OpenProgram gateway",
     "OpenProgram is Codex's provider, with OpenProgram's models only, and the Codex app signs in through "
     "OpenProgram's gateway too: ChatGPT accounts added in OpenProgram only serve OpenProgram's models. The "
     "app has none of its ChatGPT chats, projects or Chrome control"),
]
LOGIN_CHOICES_ZH = {
         "chatgpt": ("始终使用 ChatGPT",
                     "与默认方式相同，OpenProgram 的模型与 Codex 自带的模型一起列出，Codex 使用 ChatGPT 登录；在 Codex 应用的账号"
                     "暂停使用期间也保持如此：OpenProgram 从不成为 Codex 的服务商。这时 Codex 应用可能无法发送消息，"
                     "直到账号恢复额度；Codex CLI 继续通过 OpenProgram 使用"),
         "api": ("OpenProgram API",
                 "OpenProgram 是 Codex 的服务商，只使用 OpenProgram 的模型；Codex 应用在账号有额度时保留 ChatGPT 账号"
                 "（它的对话、项目和 Chrome 控制）"),
         "gateway": ("OpenProgram 网关",
                     "OpenProgram 是 Codex 的服务商，只使用 OpenProgram 的模型，Codex 应用也通过 OpenProgram 的网关登录："
                     "在 OpenProgram 中添加的 ChatGPT 账号只用于 OpenProgram 的模型。应用中没有 ChatGPT 的对话、项目和 Chrome 控制"),
     }
BESIDE_LOGINS = ("", "chatgpt")
#: The row's own choices of Codex's ChatGPT accounts, kept through a rewire.
KEPT_POLICIES = ("turn", "routing", "keep", "caps", "credits", "weights", "access_only")

SUBAGENT_KEY = "agents.default_subagent_model"
MEMORY_KEYS = ("memories.extract_model", "memories.consolidation_model")

ASYNC_TABLE = "features.async_compaction"
ASYNC_PERCENT = "model_async_compact_threshold_percent"
#: The first Codex whose ``[features]`` takes ``async_compaction`` as a table
#: (``FeatureToml<AsyncCompactionConfigToml>``, rust-v0.163.0-alpha.8).
ASYNC_TABLE_FROM = "0.163.0-alpha.8"
CAPABILITIES = {"remote_compaction": "v2"}

#: The config keys Codex reads before the catalog's window and threshold
#: (magpie ``codexCompactKeys``).
COMPACT_KEYS = ("model_context_window", "model_auto_compact_token_limit")

#: The Codex desktop app (magpie ``desktopApps["codex"]``).
CODEX_APP = App("com.openai.codex", ("ChatGPT.app", "Codex.app"), store="OpenAI.Codex", publisher="2p2nqsd0c76g0",
                linux="/usr/lib/chatgpt")


def home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")).expanduser()


def config_path() -> Path:
    return home() / "config.toml"


def profile_path() -> Path:
    return home() / PROFILE_FILE


def _doc(path: Path) -> dict[str, Any]:
    from ..edit import ConfigText, load
    text = ConfigText.read(path)
    return load("toml", text.text, str(path)) if text.exists else {}


def _table(base: str, key: str, doc: Optional[dict[str, Any]] = None,
           deletes: Optional[list[str]] = None, account: bool = True) -> dict[str, Any]:
    table: dict[str, Any] = {"name": "OpenProgram", "base_url": base, "wire_api": "responses",
                             "experimental_bearer_token": key}
    # taken over for an account the Codex app holds, the app is on no
    # ChatGPT account, so it sends (magpie codex.out)
    want, known = openai_auth(doc or {}) if account else (False, True)
    if want:
        table["requires_openai_auth"] = True
    elif known and deletes is not None and _auth_value(doc or {}) is True:
        deletes.append(f"{PROVIDER_TABLE}.requires_openai_auth")
    return {f"{PROVIDER_TABLE}.{k}": v for k, v in table.items()}


def _auth_value(doc: dict[str, Any]) -> Any:
    from ..edit import get_path
    return get_path(doc, f"{PROVIDER_TABLE}.requires_openai_auth")[1]


def openai_auth(doc: dict[str, Any]) -> tuple[bool, bool]:
    """Whether the gateway's provider table is to say ``requires_openai_auth``,
    and whether that is known (magpie ``openaiAuth``): yes while Codex is
    signed in to ChatGPT, so the Codex app keeps that account (its ChatGPT
    chats, remote control, cloud tasks) and still sends the gateway's key.
    A ``false`` the user wrote stays, as does a sign-in that can't be read
    (the keychain, Codex's encrypted storage); the sign-in is read here only, never sent."""
    from ..codex.app import chatgpt_signed_in
    if _auth_value(doc) is False:
        return False, False
    return chatgpt_signed_in(home())


def _wire(at: Wiring) -> list[Write]:
    scope = at.values.get("scope", "")
    was = at.previous.get("values") or {} if at.previous else None
    if was is not None and was.get("model") and was.get("scope", "") != scope:
        from .engine import AgentConfigError
        raise AgentConfigError("turn Codex off in OpenProgram first, then change what it applies to",
                               zh="请先在 OpenProgram 中停用 Codex，然后更改它的适用范围")
    if scope == "profile":
        return _wire_profile(at)
    from . import codex_cli
    if codex_cli.installed():
        codex_cli.prepare_split(at)
    at.record["codex_client"] = "app"
    from ..codex.app import catalog_path, catalog_text
    from ..codex.beside import is_join_url
    path = config_path()
    doc = _doc(path)
    beside = _beside_wanted(at, doc)
    login = at.values.get("login", "")
    out = login == "" and bool((at.previous or {}).get("out"))
    at.record.update(beside=beside, out=out and not beside,
                     flip=bool(at.previous) and bool(at.previous.get("beside")) != beside)
    if beside:
        return _wire_beside(at, path, doc)
    writes = []
    sets: dict[str, Any] = {"model_provider": PROVIDER_ID, "model": at.model}
    deletes: list[str] = []
    if is_join_url(doc.get("openai_base_url")):
        # beside the sign-in before: the provider is the gateway's now
        deletes.append("openai_base_url")
    catalog = catalog_text(at.model, list(at.options.get("codex_versions") or []), at.models)
    if catalog is not None:
        # the Codex app lists models from a catalog, not from config.toml
        sets["model_catalog_json"] = str(catalog_path(path.parent))
        writes.append(Write(catalog_path(path.parent), "file", content=catalog, listing=True))
    picks = {SUBAGENT_KEY: at.values.get("subagent", "")}
    picks.update({key: at.values.get("memories", "") for key in MEMORY_KEYS})
    for key, value in picks.items():
        if value:
            sets[key] = value
        else:
            _unpick(at, path, doc, key, sets, deletes)
    _async(at, path, doc, sets, deletes)
    _settle_effort(at, doc, sets)
    _enable_efforts(path, doc, at.models, sets)
    # the app on its ChatGPT account only with room, and never on OpenProgram
    # gateway (magpie openaiAuth, gatewayLogin)
    keep = _table(at.base("openai-responses"), at.key, doc, deletes,
                  account=login != "gateway" and not out and not _used_up())
    owns = _own_mcp(at, path, sets, deletes)
    writes.insert(0, Write(path, "toml", sets=sets, deletes=deletes, keep=keep, loose=LOOSE, owns=owns))
    return writes


def _own_mcp(at: Wiring, path: Path, sets: dict[str, Any], deletes: list[str]) -> tuple[str, ...]:
    """The gateway's own MCP servers picked for Codex as ``[mcp_servers.<name>]``
    tables in ``path``, each OpenProgram's whole (own_mcp_wiring.py): added to
    ``sets``, the ones no longer picked to ``deletes``; the owned keys."""
    from .own_mcp_wiring import given
    mcp, owns, stale = given(at, path, "toml")
    sets.update(mcp)
    deletes.extend(key for key in stale if key not in deletes)
    return owns


# Beside the ChatGPT sign-in (magpie Join, deskList)

def _app_here() -> bool:
    """The Codex app is installed here: its picker reads a list file."""
    try:
        return agent().has_app()
    except Exception:  # noqa: BLE001 - not known: no app
        return False


#: Whether the Codex app is here; a module value so tests can say.
app_here: Callable[[], bool] = _app_here


def _used_up() -> bool:
    """The account Codex is on is known to be held (magpie ``codexUsedUp``)."""
    from ..codex import accounts as codex_accounts
    try:
        return codex_accounts.used_up_known()
    except Exception:  # noqa: BLE001 - not known: not held
        return False


def _beside_wanted(at: Wiring, doc: dict[str, Any]) -> bool:
    """Wire Codex beside its ChatGPT sign-in: asked for, signed in to ChatGPT
    in its ``auth.json`` (an API key or no sign-in leaves it a provider), or,
    keeping its sign-in where it isn't read, beside it already
    or by Always ChatGPT, the user's own word that it is signed in, on OpenAI's built-in provider or OpenProgram's (a
    provider of the user's is not taken down, magpie #4347), and not taken
    over for an account the Codex app holds."""
    from ..codex.app import chatgpt_signed_in
    from ..codex.beside import signin
    from ..codex.store import kept_elsewhere
    login = at.values.get("login", "")
    if login not in BESIDE_LOGINS:
        return False
    if login == "" and (at.previous or {}).get("out"):
        return False
    if doc.get("model_provider") not in (None, "", "openai", PROVIDER_ID):
        return False
    if kept_elsewhere(home()) and str(doc.get("forced_login_method") or "").strip().lower() != "api":
        return login == "chatgpt" or bool((at.previous or {}).get("beside"))
    signed, known = chatgpt_signed_in(home())
    return signed and known and signin(home()) is not None


def _wire_beside(at: Wiring, path: Path, doc: dict[str, Any]) -> list[Write]:
    """Codex on its built-in provider and ChatGPT sign-in, OpenProgram's
    models beside its own: ``openai_base_url`` at the gateway's Codex path,
    the model picked, the Codex app's list where the app is here (magpie
    ``Join``, ``set`` beside the sign-in, ``deskList``)."""
    from ..codex.app import CATALOG_NAME, catalog_path
    from ..codex.beside import desk_path, desk_text, join_url
    folder = path.parent
    writes: list[Write] = []
    sets: dict[str, Any] = {"openai_base_url": join_url(at.worker, at.key), "model": at.model}
    deletes: list[str] = []
    if doc.get("model_provider") == PROVIDER_ID:
        deletes.append("model_provider")
    listed = None
    if app_here():
        listed = desk_text(at.model, list(at.options.get("codex_versions") or []), at.models, folder)
    if listed is not None:
        sets["model_catalog_json"] = str(desk_path(folder))
        writes.append(Write(desk_path(folder), "file", content=listed, listing=True))
    elif doc.get("model_catalog_json") in (str(catalog_path(folder)), CATALOG_NAME):
        # the gateway's list as a provider would stand in for the one it hands out
        deletes.append("model_catalog_json")
    picks = {SUBAGENT_KEY: at.values.get("subagent", "")}
    picks.update({key: at.values.get("memories", "") for key in MEMORY_KEYS})
    for key, value in picks.items():
        if value:
            sets[key] = value
        else:
            _unpick(at, path, doc, key, sets, deletes)
    _async(at, path, doc, sets, deletes, provider=False)
    _settle_effort(at, doc, sets)
    _enable_efforts(path, doc, at.models, sets)
    # the table stays for the threads started on OpenProgram as a provider
    keep = _table(at.base("openai-responses"), at.key, doc)
    owns = _own_mcp(at, path, sets, deletes)
    writes.insert(0, Write(path, "toml", sets=sets, deletes=deletes, keep=keep, loose=LOOSE, owns=owns))
    return writes


def _wire_profile(at: Wiring) -> list[Write]:
    """Codex wired by its profile alone (magpie ``codexProfileIn``)."""
    from ..codex.app import CATALOG_NAME, catalog_path, catalog_text
    folder = home()
    sets: dict[str, Any] = {"model_provider": PROVIDER_ID, "model": at.model,
                            **_table(at.base("openai-responses"), at.key, _doc(profile_path()))}
    writes = []
    catalog = catalog_text(at.model, list(at.options.get("codex_versions") or []), at.models)
    if catalog is not None:
        # the catalog as Codex reads it from this file: beside it, so by name
        sets["model_catalog_json"] = CATALOG_NAME
        writes.append(Write(catalog_path(folder), "file", content=catalog, listing=True))
    deletes: list[str] = []
    owns = _own_mcp(at, profile_path(), sets, deletes)
    writes.insert(0, Write(profile_path(), "toml", sets=sets, deletes=deletes, owns=owns))
    return writes


def _written(at: Wiring, path: Path, key: str) -> tuple[bool, Any, Optional[dict[str, Any]]]:
    """Whether OpenProgram wrote ``key`` of ``path`` last connect, what, and its original."""
    kept = ((at.previous.get("files") or {}).get(str(path)) or {}) if at.previous else {}
    wrote = (kept.get("wrote") or {}).get(key)
    if not wrote or "set" not in wrote:
        return False, None, None
    return True, wrote["set"], (kept.get("originals") or {}).get(key)


def _unpick(at: Wiring, path: Path, doc: dict[str, Any], key: str,
            sets: dict[str, Any], deletes: list[str]) -> None:
    """A field taken back to Default: a value OpenProgram wrote, still as
    written, goes back to what was there before (magpie's ``Set("")``)."""
    from ..edit import get_path
    ours, value, original = _written(at, path, key)
    if not ours or get_path(doc, key) != (True, value):
        return
    if original and original.get("had"):
        sets[key] = original.get("value")
    else:
        deletes.append(key)


def _drop_added(at: Wiring, path: Path, doc: dict[str, Any], tables: list[str], deletes: list[str]) -> None:
    """Take out ``tables`` OpenProgram added (in order, inner first) once
    nothing is left in them but what ``deletes`` takes out."""
    from ..edit import delete_path, get_path
    import copy
    kept = ((at.previous.get("files") or {}).get(str(path)) or {}) if at.previous else {}
    added = set(kept.get("parents") or [])
    after = copy.deepcopy(doc)
    for key in deletes:
        delete_path(after, key)
    for table in tables:
        present, value = get_path(after, table)
        if table in added and present and isinstance(value, dict) and not value:
            deletes.append(table)
            delete_path(after, table)


# The reasoning effort (magpie settle, codexEnableEfforts)

#: The keys the Codex app itself rewrites as the user picks in it.
LOOSE = ("model_reasoning_effort", "desktop.enabled-reasoning-efforts")
#: The efforts the Codex app knows, in its order, and those it offers while
#: ``[desktop] enabled-reasoning-efforts`` is unset (magpie ``codexAppEfforts``).
APP_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
APP_EFFORTS_ON = ("low", "medium", "high", "xhigh", "ultra", "persistent")
DESKTOP_EFFORTS = "desktop.enabled-reasoning-efforts"


def _levels(rows: list[dict[str, Any]], model: str) -> Optional[list[str]]:
    from ..codex.app import levels_of
    for row in rows:
        if row.get("id") == model:
            return levels_of(row)
    return None


def _settle_effort(at: Wiring, doc: dict[str, Any], sets: dict[str, Any]) -> None:
    """A ``model_reasoning_effort`` the model doesn't take becomes the model's
    nearest (xhigh on a model of high and max becomes max); one unset stays
    unset, for Codex to take the model's own default (magpie ``settle``)."""
    from ..codex.app import nearest_effort
    effort = doc.get("model_reasoning_effort")
    levels = _levels(at.models, at.model)
    if not isinstance(effort, str) or not effort or not levels or effort in levels:
        return
    near = nearest_effort(effort, levels)
    if near != effort and near in levels:
        sets["model_reasoning_effort"] = near


def _desktop_table(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return False
    return bool(re.search(r"(?m)^\s*\[\s*desktop\s*\]", text))


def _enable_efforts(path: Path, doc: dict[str, Any], rows: list[dict[str, Any]], sets: dict[str, Any]) -> None:
    """Add the efforts the gateway's models take to the Codex app's
    ``[desktop] enabled-reasoning-efforts``: its picker offers a model's
    efforts only when they are there. The user's stay, only what is missing
    is added, nothing written when nothing is; one the app doesn't know is
    left out, and a ``[desktop]`` spelled some other way (inline, dotted)
    is left alone (magpie ``codexEnableEfforts``)."""
    from ..codex.app import levels_of
    desktop = doc.get("desktop")
    on: list[str] = list(APP_EFFORTS_ON)
    if desktop is not None:
        if not isinstance(desktop, dict) or not _desktop_table(path):
            return
        if "enabled-reasoning-efforts" in desktop:
            have = desktop["enabled-reasoning-efforts"]
            if not isinstance(have, list) or not all(isinstance(x, str) for x in have):
                return
            on = list(have)
    taken = {level for row in rows for level in levels_of(row)}
    add = [effort for effort in APP_EFFORTS if effort not in on and effort in taken]
    if add:
        sets[DESKTOP_EFFORTS] = on + add


# Background compaction (magpie codex_async.go)

@dataclass(frozen=True)
class CodexReader:
    """A Codex that reads the config: ``cli``, ``app`` or ``ide``, and its
    version, ``""`` when that isn't known (magpie ``CodexReader``)."""

    kind: str
    version: str = ""


_VERSION = re.compile(r"(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)")
_PACKAGE_VERSION = re.compile(r'"version"\s*:\s*"([^"]+)"')


def _cli_version(binary: str) -> str:
    from openprogram.host._platform.process_ownership import run_with_deadline
    try:
        out = run_with_deadline([binary, "--version"], text=True, errors="replace", timeout=10,
                                env=tool_env()).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    match = _VERSION.search(out or "")
    return match.group(1) if match else ""


def _package_version(path: Path) -> Optional[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = _PACKAGE_VERSION.search(text)
    return match.group(1).strip() if match else ""


def _extension_readers(user_home: Path) -> list[CodexReader]:
    """The Codexes the editors' OpenAI extension (``openai.chatgpt``) carries,
    one per installed copy in ``~/.<editor>/extensions``; a copy marked
    obsolete is not run any more (magpie ``extensionCodexReaders``)."""
    found = []
    try:
        folders = [entry for entry in os.scandir(user_home) if entry.name.startswith(".")]
    except OSError:
        return []
    for folder in folders:
        root = Path(folder.path) / "extensions"
        try:
            copies = list(os.scandir(root))
        except OSError:
            continue
        try:
            obsolete = json.loads((root / ".obsolete").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            obsolete = {}
        for entry in copies:
            if not entry.is_dir() or not entry.name.lower().startswith("openai.chatgpt-") \
                    or (isinstance(obsolete, dict) and obsolete.get(entry.name)):
                continue
            version = ""
            for package in [*sorted(Path(entry.path).glob("bin/*/codex-package.json")),
                            Path(entry.path) / "bin" / "codex-package.json"]:
                read = _package_version(package)
                if read:
                    version = read
                    break
            found.append(CodexReader("ide", version))
    return found


def _readers() -> list[CodexReader]:
    """The Codexes that read the config: the CLI, the desktop app's bundled
    one (a Mac bundle's codex-cli, the Store app's, the Linux package's
    ``resources/codex``), and the editor extensions' (magpie ``codexReaders``).
    The Store app's own version isn't read: unknown, it keeps the table out."""
    from . import desktop_apps
    found = []
    binary = find_tool("codex")
    if binary:
        found.append(CodexReader("cli", _cli_version(os.path.realpath(binary))))
    if sys.platform == "darwin":
        for bundle in desktop_apps.mac_bundles(CODEX_APP):
            version = _package_version(bundle / "Contents" / "Resources" / "codex-cli" / "codex-package.json")
            found.append(CodexReader("app", version or ""))
    elif sys.platform == "win32":
        if desktop_apps.installed(CODEX_APP):
            found.append(CodexReader("app", ""))
    else:
        folder = desktop_apps.linux_dir(CODEX_APP)
        if folder is not None:
            found.append(CodexReader("app", _cli_version(str(folder / "resources" / "codex"))))
    return found + _extension_readers(Path.home())


#: The Codexes reading this machine's config; a module value so tests can name them.
codex_readers: Callable[[], list[CodexReader]] = _readers


def _version_key(version: str) -> tuple:
    core, _, pre = version.partition("-")
    numbers = tuple(int(part) if part.isdigit() else 0 for part in core.split("."))
    if not pre:
        return numbers, (1,)
    return numbers, (0, *[(0, int(part), "") if part.isdigit() else (1, 0, part) for part in pre.split(".")])


def older(version: str, than: str) -> bool:
    """``version`` comes before ``than`` (semver with pre-releases)."""
    return _version_key(version) < _version_key(than)


def async_blocked(readers: list[CodexReader]) -> list[CodexReader]:
    """The readers that keep the feature's table out: one older than
    :data:`ASYNC_TABLE_FROM`, or of no known version. None at all is unknown
    as well: a Codex OpenProgram can't see may read the config
    (magpie ``codexAsyncBlocked``)."""
    if not readers:
        return [CodexReader("cli")]
    return [r for r in readers if not r.version or older(r.version, ASYNC_TABLE_FROM)]


def _async(at: Wiring, path: Path, doc: dict[str, Any], sets: dict[str, Any], deletes: list[str],
           provider: bool = True) -> None:
    """The background compaction's writes (magpie ``codexAsyncSync``):
    the ``async`` field turns it on, ``"on"`` at Codex's own threshold (65%)
    or a number at that share of the window. Beside the sign-in
    (``provider`` False) Codex is on OpenAI's own provider, which has the
    capability already."""
    from ..edit import get_path
    picked = str(at.values.get("async") or "")
    want = bool(picked)
    table_ok = want and not async_blocked(codex_readers())
    percent = min(int(picked), 100) if table_ok and picked.isdigit() else 0
    present, feature = get_path(doc, ASYNC_TABLE)
    ours_bare = _written(at, path, ASYNC_TABLE)[0]
    ours_enabled = _written(at, path, f"{ASYNC_TABLE}.enabled")[0]
    ours_percent = _written(at, path, f"{ASYNC_TABLE}.{ASYNC_PERCENT}")[0]
    if not present:
        if table_ok:
            sets[f"{ASYNC_TABLE}.enabled"] = True
            if percent:
                sets[f"{ASYNC_TABLE}.{ASYNC_PERCENT}"] = percent
            feature = {"enabled": True}
        elif want:
            sets[ASYNC_TABLE] = True
            feature = True
    elif feature is True and ours_bare and (not want or table_ok):
        # the bare key OpenProgram wrote, where the table is to go instead or nothing is
        _unpick(at, path, doc, ASYNC_TABLE, sets, deletes)
        feature = None
        if table_ok:
            sets[f"{ASYNC_TABLE}.enabled"] = True
            if percent:
                sets[f"{ASYNC_TABLE}.{ASYNC_PERCENT}"] = percent
            feature = {"enabled": True}
    elif isinstance(feature, dict):
        if not table_ok and ours_enabled:
            # off, or a Codex here too old for the table: the table OpenProgram wrote goes
            _unpick(at, path, doc, f"{ASYNC_TABLE}.enabled", sets, deletes)
            if ours_percent:
                _unpick(at, path, doc, f"{ASYNC_TABLE}.{ASYNC_PERCENT}", sets, deletes)
            feature = {k: v for k, v in feature.items() if k not in ("enabled", ASYNC_PERCENT)} or None
            if feature is None:
                # a table left with nothing of the user's goes whole, so an old Codex loads its config again
                _drop_added(at, path, doc, [ASYNC_TABLE, "features"], deletes)
        elif table_ok:
            if "enabled" not in feature:
                sets[f"{ASYNC_TABLE}.enabled"] = True
            if percent and (ASYNC_PERCENT not in feature or ours_percent):
                sets[f"{ASYNC_TABLE}.{ASYNC_PERCENT}"] = percent
            elif not percent and ours_percent:
                _unpick(at, path, doc, f"{ASYNC_TABLE}.{ASYNC_PERCENT}", sets, deletes)
            feature = {**feature, "enabled": feature.get("enabled", True)}
    # the capability on OpenProgram's provider table, for a feature that is on
    # (the user's own too: on this provider it would never run without it);
    # one the user gave the table, whatever it says, stays as it is
    on = feature is True or (isinstance(feature, dict) and feature.get("enabled") is True)
    if not provider:
        return
    key = f"{PROVIDER_TABLE}.capabilities"
    has, caps = get_path(doc, key)
    if on and (not has or _written(at, path, key)[0]):
        sets[key] = dict(CAPABILITIES)
    elif not on:
        _unpick(at, path, doc, key, sets, deletes)


# Keys that come before the catalog's window (magpie codex_compact_held.go)

@dataclass(frozen=True)
class CompactHold:
    """One key Codex reads before the window the catalog gives each model:
    at the top level, or in the profile the config picks."""

    path: str
    key: str
    profile: str
    value: str


def _compact_value(value: Any) -> str:
    text = str(value).strip()
    digits = text.replace("_", "")
    return str(int(digits)) if digits.isdigit() else text


def compact_held(codex_home: Optional[Path] = None) -> list[CompactHold]:
    """The keys this Codex config has that come before the catalog's window:
    the first becomes every model's window (Codex compacts at 90% of it), the
    second is where it compacts (magpie ``CodexCompactHeld``). The values are
    the user's, never taken out unasked."""
    path = (codex_home or home()) / "config.toml"
    try:
        doc = _doc(path)
    except Exception:  # noqa: BLE001 - a config that does not parse holds nothing readable
        return []
    found = [CompactHold(str(path), key, "", _compact_value(doc[key])) for key in COMPACT_KEYS if key in doc]
    profile = doc.get("profile")
    if isinstance(profile, str) and profile:
        table = (doc.get("profiles") or {}).get(profile) or {}
        found += [CompactHold(str(path), key, profile, _compact_value(table[key])) for key in COMPACT_KEYS if key in table]
    return found


# The route and what to say

def original_provider(record: dict[str, Any]) -> str:
    """The provider Codex used before the gateway: config.toml's, else ``openai``."""
    for kept in (record.get("files") or {}).values():
        original = (kept.get("originals") or {}).get("model_provider") or {}
        value = original.get("value") if original.get("had") else None
        if isinstance(value, str) and value and value != PROVIDER_ID:
            return value
    return "openai"


def _profile_only(record: dict[str, Any]) -> bool:
    return (record.get("values") or {}).get("scope") == "profile"


def _on_route(codex_home: Path, connected: bool, record: dict[str, Any]) -> None:
    from ..codex.app import move_history, moved_from, restart_app
    if _profile_only(record):
        return  # legacy profile-only record
    if connected:
        from . import codex_cli
        if codex_cli.installed():
            codex_cli.ensure_split()
    original = original_provider(record)
    moved_from(original)
    if connected and not record.get("beside"):
        move_history(codex_home, PROVIDER_ID, original)
    else:
        # off the gateway, or beside the sign-in on OpenAI's own provider:
        # the threads started on the gateway's go where Codex lists them now
        # (magpie bringBack, bringBeside)
        move_history(codex_home, original, PROVIDER_ID)
    restart_app(codex_home)


def _record() -> dict[str, Any]:
    from .. import stash
    try:
        return stash.entry("codex") or {}
    except stash.StashUnreadable:
        return {}


def _keep() -> None:
    """While Codex is connected: the Codex app watched, the gateway's threads
    moved back once a hand edit of config.toml took Codex off it, and the
    account Codex is on looked at (:func:`_look`)."""
    from ..codex.app import ensure_watching, keep_up
    record = _record()
    if _profile_only(record):
        ensure_watching(home())
        return
    keep_up(home())
    try:
        _look(record)
    except Exception:  # noqa: BLE001 - looked at again at the next keep
        import logging
        logging.getLogger(__name__).info("the Codex account's allowance not acted on", exc_info=True)


# The account Codex is on, moved on and taken over (magpie
# KeepOnAnAccountWithRoom, SwitchWhenSpent, codex.out, takeOverOwn)

_next_look = 0.0
_idle_look = False
_idle_checked = 0.0
#: How often an idle Codex's sessions are looked at for a new one.
IDLE_CHECK_EVERY = 60.0


def _look(record: dict[str, Any], now: Optional[float] = None) -> None:
    """At each look (every ``codex_accounts.look_every``): the accounts Codex
    is signed in to remembered; Codex signed in to the next account in turn
    when the one it is on is spent, or back to the one it moved off
    (``codex_accounts.switch_when_spent``); and beside the sign-in by
    default, the account the Codex app holds with no other to move to taken
    over: OpenProgram becomes Codex's provider with no ChatGPT account so
    the app still sends, and with room again it goes back beside the sign-in."""
    global _next_look, _idle_look, _idle_checked
    import time
    from ..codex import accounts as codex_accounts, logins as codex_logins, policy as codex_policy
    values = dict(record.get("values") or {})
    if not values.get("model"):
        return
    now = time.monotonic() if now is None else now
    # due at its time, or at once when Codex was idle at the last look and
    # writes a session again (magpie codexDue), its sessions looked at once a minute
    if now < _next_look:
        if not _idle_look or now - _idle_checked < IDLE_CHECK_EVERY:
            return
        _idle_checked = now
        if codex_accounts.idle():
            return
    codex_logins.remember()
    moved = codex_accounts.switch_when_spent()
    every, _idle_look = codex_accounts.every_at(codex_accounts.look_every())
    _next_look = now + every
    if values.get("login", "") != "":
        return
    current = codex_logins.live()
    if current is None:
        return
    got = codex_accounts.reading(current.key)
    if got is None:
        return  # not known: Codex stays as it is
    out = bool(record.get("out"))
    # kept signed in to the account it is on, the Codex app shows it as the
    # user's own: not taken over while it is held (magpie CodexSignInKept)
    kept = codex_policy.keeps_login() and codex_policy.kept_as() in ("", current.key)
    if got.held and not out and moved is None and not kept:
        _rewire(values, out=True)
    elif out and (not got.held or kept):
        _rewire(values, out=False)


def _rewire(values: dict[str, str], *, out: bool) -> None:
    from .. import stash
    from .engine import AgentConfigError, connect
    from .lifecycle import options_for
    from ..kept_picks import kept
    stash.update("codex", out=out)
    # the row's own choices (the accounts in turn, the policies) kept through the connect
    values = {**values, **{k: v for k, v in kept("codex").items() if k in KEPT_POLICIES}}
    try:
        connect("codex", values, options=options_for("codex"))
    except AgentConfigError as exc:
        import logging
        logging.getLogger(__name__).info("Codex not rewired for its ChatGPT account: %s", exc)


def _after(written: bool, record: dict[str, Any]) -> None:
    """After a change: a ChatGPT account picked with a connect is never
    switched to later (the switch is :func:`_apply_kept`'s), and a move
    beside the sign-in or back while connected (a takeover, a Sign-in
    changed) takes the threads and the Codex app along."""
    from .codex_cli import release_if_unused
    if not written:
        release_if_unused()
    from ..kept_picks import keep, kept
    if kept("codex").get("account"):
        keep("codex", {"account": ""})
    if not record.get("flip"):
        return
    from .. import stash
    stash.update("codex", flip=False)
    if _profile_only(record):
        return
    from ..codex.app import move_history, moved_from, restart_app
    original = original_provider(record)
    moved_from(original)
    if record.get("beside"):
        move_history(home(), original, PROVIDER_ID)
    else:
        move_history(home(), PROVIDER_ID, original)
    restart_app(home())


# The ChatGPT accounts OpenProgram remembers for Codex (magpie SwitchLogin, On, Order)

def _logins() -> list[Any]:
    from ..codex import logins as codex_logins
    try:
        return codex_logins.logins()
    except Exception:  # noqa: BLE001 - none read: nothing to switch
        return []


def _account_options() -> list[tuple[str, ...]]:
    """The accounts to sign Codex in to, when there are two or more."""
    from ..codex import policy as codex_policy
    found = _logins()
    if len(found) < 2:
        return []
    out = []
    for login in found:
        if not login.active and codex_policy.access_only(login.key):
            continue  # Codex would renew it (magpie errCodexAccessOnlySwitch)
        if login.active:
            note = tr("Codex is signed in to it now", "Codex 现在登录的账号")
        elif login.home:
            note = tr(f"signed in to Codex in {login.home}: run Codex there to use it, or put it in turn",
                      f"已在 {login.home} 中登录 Codex：在那里运行 Codex 即可使用，或把它加入轮换")
        elif login.lapsed:
            note = login.lapsed
        else:
            note = tr("remembered by OpenProgram; picking it signs Codex and the Codex app in to it",
                      "由 OpenProgram 保存；选择它会让 Codex 和 Codex 应用登录这个账号")
        out.append((login.key, login.label, note))
    return out


def _turn_options() -> list[tuple[str, ...]]:
    """The accounts besides the one Codex is on that Codex's turns and sign-in may move on to."""
    found = _logins()
    if len(found) < 2:
        return []
    return [(login.key, login.label,
             tr(f"in another Codex folder ({login.home}): its turns only",
                f"在另一个 Codex 文件夹中（{login.home}）：只用于它的请求") if login.home else
             tr("its turns, and Codex signed in to it when the account it is on is spent", "用于它的请求；当前账号用尽时，Codex 也会登录这个账号"))
            for login in found if not login.active]


def _names() -> list[Any]:
    found = _logins()
    return found if len(found) >= 2 else []


def _routing_options() -> list[tuple[str, ...]]:
    """How Codex's turns spread over its accounts, when it has two or more
    (magpie's provider Routing); Default is Quota first."""
    from ..codex import policy as codex_policy
    return worded(codex_policy.ROUTINGS, codex_policy.ROUTINGS_ZH) if _names() else []


def _keep_options() -> list[tuple[str, ...]]:
    """Keep Signed In: the account Codex is on, one of its accounts, or only
    switching its sign-in (magpie KeepLogin, KeepLoginAs, SwitchOnly);
    Default moves it on to an account with room once the one it is on is spent."""
    from ..codex import policy as codex_policy
    found = _names()
    if not found:
        return []
    out = [("on", tr("The account it is on", "当前登录的账号"),
            tr("Codex stays signed in to the account it is on, whatever it has left, and back on it at once when "
               "OpenProgram moved it off; its turns still spread as Routing says",
               "无论剩余多少额度，Codex 都保持登录当前账号；OpenProgram 切换走之后会立即切换回来；请求仍按“Routing”的设置分配")),
           ("only", tr("Only switch Codex's sign-in", "只切换 Codex 的登录"),
            tr("OpenProgram only moves Codex's sign-in to the next account with room and back; Codex's turns go to "
               "OpenAI on the account it is on alone, never on to the others in turn",
               "OpenProgram 只把 Codex 的登录切换到下一个有额度的账号并切换回来；Codex 的请求只使用它登录的账号发往 OpenAI，不会转给其他轮换账号"))]
    for login in found:
        if not login.lapsed and login.switchable and not codex_policy.access_only(login.key):
            out.append((login.key, login.label,
                        tr("Codex stays signed in to this account wherever it stands in turn; its turns still spread "
                           "as Routing says",
                           "无论这个账号在轮换中的位置如何，Codex 都保持登录它；请求仍按“Routing”的设置分配")))
    return out


def _cap_options() -> list[tuple[str, ...]]:
    """A usage cap per account (magpie's Usage cap): one at its cap is spent
    for OpenProgram till the window renews."""
    from ..codex import policy as codex_policy
    out = []
    for login in _names():
        for n in codex_policy.CAP_SHARES:
            out.append((f"{login.key}={n}", f"{login.label}: {n}%",
                        tr(f"stops at {n}% of each usage window: from then on OpenProgram sends it nothing and signs "
                           f"Codex in to it no more until the window renews",
                           f"每个用量窗口用到 {n}% 时停止：此后 OpenProgram 不再向它发送请求，也不让 Codex 登录它，直到窗口重置") if n == codex_policy.CAP_SHARES[0] else ""))
    return out


def _credits_options() -> list[tuple[str, ...]]:
    """How an account spends its credits once a window is used up (magpie
    Use credits); Default is in its place."""
    from ..codex import policy as codex_policy
    out = []
    for login in _names():
        out += [(f"{login.key}={codex_policy.CREDITS_FIRST}", tr(f"{login.label}: before moving to another account",
                                                                 f"{login.label}：在切换到其他账号之前"),
                 tr("past its windows, it keeps its place and Codex's sign-in while it holds credits",
                    "用量窗口用完后，只要还有额度点数，它就保持自己的位置和 Codex 的登录")),
                (f"{login.key}={codex_policy.CREDITS_LAST}", tr(f"{login.label}: only after every other account",
                                                                f"{login.label}：在所有其他账号之后"),
                 tr("past its windows, it goes after every other account, so its credits are spent last",
                    "用量窗口用完后，它排在所有其他账号之后，因此最后使用它的额度点数")),
                (f"{login.key}={codex_policy.CREDITS_OFF}", tr(f"{login.label}: never", f"{login.label}：从不"),
                 tr("held when a window is used up, till it renews, rather than spending its credits",
                    "用量窗口用完后暂停使用，直到重置，不使用它的额度点数"))]
    return out


def _weight_options() -> list[tuple[str, ...]]:
    """An account's weight under By weight; Default is 1."""
    from ..codex import policy as codex_policy
    note = tr("takes that many turns for every one an account weighing 1 takes", "权重为 1 的账号每处理一次请求，它处理这么多次")
    return [(f"{login.key}={n}", f"{login.label}: {n}", note if n == codex_policy.WEIGHTS[0] else "")
            for login in _names() for n in codex_policy.WEIGHTS]


def _access_only_options() -> list[tuple[str, ...]]:
    """The saved accounts that can be kept access token only: not the one
    Codex is on, nor one in another Codex folder (magpie SetLoginAccessOnly)."""
    return [(login.key, login.label,
             tr("OpenProgram's turns use its access token as it was given and never renew it, so the sign-in it came "
                "from stays signed in; once the token runs out the account lapses till it is signed in to again. "
                "Codex itself is never signed in to it",
                "OpenProgram 的请求按原样使用它的访问令牌，从不续期，因此令牌来源处的登录保持有效；令牌过期后，这个账号失效，"
                "需要重新登录。Codex 本身从不登录这个账号"))
            for login in _names() if not login.active and login.switchable]


def _read_back() -> dict[str, str]:
    from ..codex import logins as codex_logins
    current = codex_logins.live()
    out = {"account": current.key} if current is not None else {}
    order = codex_logins.turn()
    if order:
        out["turn"] = "\n".join(order)
    return out


def _apply_kept(picks: dict[str, str]) -> None:
    """Carry out the row's own choices: Codex and its app signed in to the
    account picked (magpie ``SwitchLogin``), the pick not kept, as Codex's
    own sign-in says which it is on, and kept signed in to that one when it
    was kept on another; signed in to the account it is kept on (magpie
    ``SetKeepLoginAs``); and the accounts kept access token only, never the
    one Codex is on or keeps in another folder, which Codex renews itself
    (magpie ``SetLoginAccessOnly``), one let go of no longer lapsed for it."""
    from ..codex import accounts as codex_accounts, logins as codex_logins, policy as codex_policy
    from ..kept_picks import keep
    from .engine import AgentConfigError
    _apply_access_only()
    want = picks.get("account") or ""
    if want:
        keep("codex", {"account": ""})
        if codex_policy.kept_as() and codex_policy.kept_as() != want:
            codex_policy.set_keep(want)
    else:
        want = codex_policy.kept_as()
        current = codex_logins.live()
        if not want or (current is not None and current.key == want):
            return
    try:
        codex_accounts.switch(want)
    except codex_accounts.SwitchRefused as exc:
        raise AgentConfigError(str(exc)) from exc


def _apply_access_only() -> None:
    from ..codex import logins as codex_logins, policy as codex_policy
    from .engine import AgentConfigError
    asked = codex_policy.access_only_keys()
    found = {login.key: login for login in _logins()}
    refused = [key for key in asked if key in found and (found[key].active or not found[key].switchable)]
    if refused:
        codex_policy.set_access_only([key for key in asked if key not in refused])
    for key, login in found.items():
        if key not in asked and login.lapsed and login.lapsed == codex_policy.ACCESS_ONLY_LAPSE.format(
                who=login.email or key):
            codex_logins.mark_lapsed(key, "")
    if refused:
        who = found[refused[0]]
        raise AgentConfigError(
            f"Codex is signed in to {who.email or who.key}, and renews its sign-in itself as it runs: switch Codex "
            "to another account first" if who.active else
            f"{who.email or who.key} is signed in to Codex in {who.home}, which renews its sign-in itself as it runs",
            zh=f"Codex 登录的是 {who.email or who.key}，并在运行时自行续期：请先把 Codex 切换到其他账号" if who.active else
            f"{who.email or who.key} 在 {who.home} 中登录了 Codex，后者会在运行时自行续期")


def _check() -> str:
    """What keeps the Codex app from going on by itself (``codex_app.problem``)."""
    from ..codex.app import problem
    return problem()


def _notice_off() -> str:
    from ..codex.app import problem
    from .running import any_running
    said = problem()
    if said:
        return said
    if any_running(r"(^|/)codex( |$)"):
        return tr("Restart open codex sessions for them to go back to Codex's own provider.",
                  "请重启已打开的 codex 对话，让它们恢复使用 Codex 自己的服务商。")
    return ""


def _notice() -> str:
    from ..codex.app import problem
    from .running import any_running
    record = _record()
    if _profile_only(record):
        return tr(f"Start Codex with codex -p {PROVIDER_ID}; plain codex keeps its own provider.",
                  f"请用 codex -p {PROVIDER_ID} 启动 Codex；直接运行 codex 仍使用它自己的服务商。")
    from ..codex import accounts as codex_accounts, projects as codex_projects
    from ..codex.store import kept_elsewhere, setting
    notes = [problem()] if problem() else []
    login = (record.get("values") or {}).get("login", "")
    if record.get("beside"):
        notes.append(tr("OpenProgram's models are in Codex's list beside its ChatGPT models, which go to OpenAI "
                        "on Codex's ChatGPT accounts.",
                        "OpenProgram 的模型与 Codex 的 ChatGPT 模型一起列在 Codex 中；后者使用 Codex 的 ChatGPT 账号直接请求 OpenAI。"))
    elif record.get("out"):
        notes.append(tr("The Codex app's ChatGPT account is out of its allowance with no credits left: OpenProgram "
                        "is Codex's provider till the account has room again.",
                        "Codex 应用的 ChatGPT 账号额度已用尽，也没有剩余的额度点数：在账号恢复额度之前，OpenProgram 是 Codex 的服务商。"))
    elif login in BESIDE_LOGINS and kept_elsewhere(home()):
        notes.append(tr(f"Codex keeps its sign-in in {setting(home()).where()}, which OpenProgram doesn't read, so "
                        "OpenProgram is its provider. If Codex is signed in to ChatGPT, pick Always ChatGPT as its "
                        "Sign-in; to switch among its accounts too, set cli_auth_credentials_store = \"file\" in "
                        "its config.toml and run codex login.",
                        f"Codex 把登录信息保存在 {setting(home()).where()}，OpenProgram 不读取它，因此由 OpenProgram 作为 Codex 的服务商。"
                        "如果 Codex 已登录 ChatGPT，请把它的“Sign-in”设为“始终使用 ChatGPT”；如果还要在它的账号之间切换，请在它的 config.toml 中设置 "
                        "cli_auth_credentials_store = \"file\"，然后运行 codex login。"))
    elif login in BESIDE_LOGINS:
        notes.append(tr("Codex isn't signed in to ChatGPT where OpenProgram reads it, or is on a provider of its "
                        "own, so OpenProgram is its provider.",
                        "在 OpenProgram 读取的位置，Codex 没有登录 ChatGPT，或使用自己的服务商，因此由 OpenProgram 作为它的服务商。"))
    if codex_accounts.app_back(home()):
        notes.append(tr("The Codex app still shows the ChatGPT account it had before the switch; restart it from "
                        "this row.",
                        "Codex 应用仍显示切换之前的 ChatGPT 账号；请在这一行重启它。"))
    if codex_projects.short():
        notes.append(tr("The Codex app changed account and shows fewer projects than its accounts have; "
                        "quit it and open it again to see them all.",
                        "Codex 应用更换了账号，显示的项目少于这些账号拥有的项目；请退出后重新打开以查看全部项目。"))
    if any_running(r"(^|/)codex( |$)"):
        notes.append(tr("Codex builds its model list at start-up — restart open codex sessions to see this.",
                        "Codex 在启动时生成模型列表；请重启已打开的 codex 对话以查看更新。"))
    try:
        from ..address import openai_base_url
        from ..launch import proxy_for
        proxy, variable = proxy_for(openai_base_url())
    except Exception:  # noqa: BLE001 - no address: nothing to say
        proxy, variable = "", ""
    if proxy:
        # Codex would send its requests to the loopback gateway through it
        # (magpie codex_proxy.go); one OpenProgram starts goes direct (launch.py)
        notes.append(tr(f"{variable} is set, and Codex sends its requests to OpenProgram through that proxy; "
                        "add 127.0.0.1 to NO_PROXY where Codex runs so they reach it directly.",
                        f"已设置 {variable}，Codex 会通过该代理向 OpenProgram 发送请求；请在运行 Codex 的环境中把 127.0.0.1 加入 NO_PROXY，让请求直接到达。"))
    held = compact_held()
    if held:
        keys = ", ".join(dict.fromkeys(hold.key for hold in held))
        notes.append(tr(f"Codex's config.toml sets {keys}, which comes before each model's own window; "
                        "take it out for Codex to compact where the model's window says.",
                        f"Codex 的 config.toml 设置了 {keys}，它优先于每个模型自己的上下文窗口；删除后，Codex 才会按模型的窗口压缩上下文。"))
    return " ".join(notes)


def _start_notice() -> str:
    from . import codex_cli
    return codex_cli.start_notice(tr("the Codex app's settings too", "Codex 应用的设置"), tr("For the terminal's own settings", "要使用终端自己的设置")) \
        if codex_cli.installed() else ""


def _held() -> list[Path]:
    return [Path("/Applications/Codex.app"), Path("/Applications/ChatGPT.app")]


# The Codex app's row: its Restart ends the app-server alone (magpie RestartCodexApp)

def _changed_at() -> Optional[float]:
    at = _record().get("at")
    return float(at) if isinstance(at, (int, float)) else None


def _server_behind(_cmd: str) -> bool:
    from ..codex import accounts as codex_accounts
    from ..codex.app import server_behind
    # on the model list, or the ChatGPT account, it read before (magpie CodexAppBack)
    return server_behind(home(), _changed_at()) or codex_accounts.app_back(home())


def _restart_server(run: Any) -> Optional[str]:
    from ..codex.app import restart_server
    return restart_server(home(), getattr(run, "bundle", None))


#: The Codex app as the row restarts it: running on what it read before the
#: last change while an app-server of its own is that old, restarted by
#: ending that app-server, its window, threads and drafts kept.
ROW_APP = dataclasses.replace(CODEX_APP, instance=_server_behind, reopen=_restart_server)


def _relaunch_options() -> list[tuple[str, str]]:
    return [("on", tr("On: quit and reopen it when it shows its error page", "开启：它显示错误页面时，退出并重新打开它"))]


def agent() -> Agent:
    return Agent(
        id="codex", name="Codex App", icon="openai", kind="app",
        protocol="openai-responses", dir=home, path=config_path,
        fields=[Field("model", "Model"),
                # Codex lists only five models in its spawn_agent tool; this
                # is the model a spawn naming none starts on
                Field("subagent", "Subagents", quiet=True, follows="model"),
                Field("memories", "Memories", quiet=True),
                # magpie's sign-in field: beside ChatGPT by default, or OpenProgram the provider
                Field("login", "Sign-in", quiet=True, options=lambda: worded(LOGIN_CHOICES, LOGIN_CHOICES_ZH)),
                # the ChatGPT accounts remembered for Codex, signed in to connected or not
                Field("account", "ChatGPT Account", quiet=True, options=_account_options, kept=True),
                # those in turn, in order (magpie On, Order): the next a spent account moves on to
                Field("turn", "Accounts in Turn", quiet=True, options=_turn_options, kept=True, multi=True),
                # the accounts page's policies (codex_policy.py): how turns spread,
                # where the sign-in stays, caps, credits, weights, access token only
                Field("routing", "Routing", quiet=True, options=_routing_options, kept=True),
                Field("keep", "Keep Signed In", quiet=True, options=_keep_options, kept=True),
                Field("caps", "Usage Caps", quiet=True, options=_cap_options, kept=True, multi=True),
                Field("credits", "Credits", quiet=True, options=_credits_options, kept=True, multi=True),
                Field("weights", "Weights", quiet=True, options=_weight_options, kept=True, multi=True),
                Field("access_only", "Access Token Only", quiet=True, options=_access_only_options, kept=True,
                      multi=True),
                # magpie's Settings → Background compaction and its share
                Field("async", "Background Compaction", quiet=True, options=lambda: worded(ASYNC_CHOICES, ASYNC_CHOICES_ZH)),
                # magpie's Settings → Restart the Codex app (codexRestartsApp):
                # off, the row says to quit and reopen the app on its error page
                Field("relaunch", "Restart the Codex App", quiet=True, options=_relaunch_options, kept=True)],
        ua=("codex", "acp-extension-codex"),
        harness=False, wire=_wire, on_route=_on_route, notice=_notice, start_notice=_start_notice,
        notice_off=_notice_off,
        held_at=_held, app=ROW_APP, check=_check, keep=_keep, loose=LOOSE,
        after=_after, apply_kept=_apply_kept, read_back=_read_back,
        detect=_app_here, detect_only=True,
    )
