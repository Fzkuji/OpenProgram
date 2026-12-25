"""ZCode (``~/.zcode/v2/config.json`` and ``provider_config.json``).

After yetone/magpie ``internal/agent/zcode.go`` and ``internal/appdir/
zcode.go`` (MIT License, Copyright (c) yetone). ZCode (Zhipu's desktop app)
keeps its model providers in ``~/.zcode/v2/config.json`` (under the folder the
user moved its data to, when they did: ``dataBaseDir`` in the home folder's
``.zcode/v2/setting.json``), OpenCode's provider shape with a kind of its own::

    {"provider":{"openprogram":{"name":"OpenProgram","kind":"anthropic",
      "options":{"apiKey":"…","baseURL":"http://127.0.0.1:18100/gateway/anthropic"},
      "enabled":true,"source":"custom",
      "models":{"<id>":{"name":…,"limit":{"context":…,"output":…},"modalities":{…},
        "reasoning":{"enabled":true,"levels":[…],"defaultLevel":…,
          "providerOptionsByLevel":{"<level>":{"thinking":{…}}}}}}}}}

An anthropic provider is asked at baseURL + ``/v1/messages``. The model is
picked per task in ZCode's own picker and kept in its window, not in a file,
so what connecting sets is whether OpenProgram's models are in that picker.

ZCode 3.14 moved its providers to ``provider_config.json`` and reads
config.json's only once, to import them. There a provider is a rule, and a
model's context window and inputs are rules of their own; both files are
written, so an older ZCode sees the models too. A model the user set by hand
in ZCode (a manual rule) keeps what they set. A running ZCode reads
provider_config.json again every second, so it needs no restart.

The gateway answers ZCode's three API formats at their addresses (Messages,
Chat Completions, Responses), so the format the user picked in ZCode's
provider settings is theirs: a sync keeps it in both files, and only a
provider OpenProgram adds new starts on Anthropic Messages.

ZCode's picker lists the models picked for it in the Models field, in both
files; connecting is picking OpenProgram as its provider. A reply limit typed
into one of OpenProgram's models in ZCode (``limit.output`` in config.json,
``maxOutputTokens`` in a model's rule) stays (magpie ``outputsKept``). A
provider the user pointed at an OpenProgram on another machine (a NAS's) keeps
that address and key through a sync, carried from whichever file ZCode
changed to the other; connecting points it here again. A model whose catalog
entry takes video is told so (``modalities.input`` and
``inputFormat.supportsVideo``) while the format is Messages or Chat
Completions, which the gateway carries a video on. On Windows ZCode reads
``%HOME%`` before the profile folder, so its data is under ``HOME`` when that
is set (magpie ``appdir.ZCodeHomeOn``).

Every window ZCode is told, in both files, is held to the longest context
the user set for every model (``harnesses.context_cap``, ``context_cap.py``),
the 200000 given a model whose window the catalog doesn't know included
(magpie ``unknownWindow``), and a reply limit stays within it.
"""
from __future__ import annotations

import json
import ntpath
import os
import sys
from pathlib import Path
from typing import Any, Optional

from openprogram.state.files.text_encoding import read_text

from .. import edit
from ..edit import ConfigText, ConfigUnreadable
from . import context_cap, model_rows
from .base import Agent, Field, Wiring, Write
from .kun import on_another_machine, same_gateway

PROVIDER_ID = "openprogram"
ENTRY = f"provider.{PROVIDER_ID}"
PROVIDER_RULES = "config.providerConfigRules.providerRules"
MODEL_RULES = "config.modelConfigRules.providerModelRules"
MANUAL_RULES = "config.modelConfigRules.manualProviderModelRules"
#: ZCode's API formats in provider_config.json (``api.type``) and the kind
#: each is in config.json, as ZCode maps one to the other.
KINDS = {"anthropic-messages": "anthropic", "openai-chat-completions": "openai-compatible",
         "openai-responses": "openai"}
PROTOCOLS = {"anthropic-messages": "anthropic", "openai-chat-completions": "openai-chat",
             "openai-responses": "openai-responses"}
#: Caps a model's output limit: some vendors report their context window there.
MAX_OUTPUT = 128000
#: The window ZCode is told of a model whose own the catalog doesn't know,
#: held to the longest context set for every model (``context_cap``).
UNKNOWN_WINDOW = 200000
#: How many reply limits a model's record of those OpenProgram wanted keeps
#: (magpie ``outputsRemembered``).
OUTPUTS_REMEMBERED = 8
#: The thinking budget ZCode sends for each level, which the gateway reads
#: back as that level (``conversion.budget_level``).
BUDGETS = {"minimal": 1024, "low": 2048, "medium": 8192, "high": 24000, "xhigh": 32768, "max": 64000}


def _windows(platform: str) -> bool:
    return platform.startswith("win")


def _rooted(path: str, platform: str) -> bool:
    """An absolute path; on Windows one starting with a slash too (magpie ``appdir.rooted``)."""
    if _windows(platform):
        return ntpath.isabs(path) or path.startswith(("\\", "/"))
    return os.path.isabs(path)


def _user_home(platform: str) -> Path:
    """The user's home as the OS gives it: the profile folder on Windows."""
    if _windows(platform):
        profile = (os.environ.get("USERPROFILE") or "").strip()
        if profile:
            return Path(profile)
    return Path.home()


def home_on(platform: str, user: Path) -> Path:
    """The home ZCode reads on ``platform``, ``user`` being the user's own
    (magpie ``appdir.ZCodeHomeOn``). ZCode reads ``$HOME`` before the OS's
    home on every OS, so on a Windows where the user set HOME (for Git Bash,
    MSYS2, Emacs) its data is under it, not the profile folder. A HOME that
    isn't rooted is left out, and only the user's own home is moved: a folder
    that isn't USERPROFILE (a WSL distro's) is ZCode's as given."""
    if not _windows(platform):
        return user
    home_var = (os.environ.get("HOME") or "").strip()
    profile = os.environ.get("USERPROFILE") or ""
    same = ntpath.normpath(str(user)).lower() == ntpath.normpath(profile).lower() if profile else False
    if not home_var or not _rooted(home_var, platform) or not same:
        return user
    return Path(home_var)


def _platform() -> str:
    """The OS ZCode's home is found for, so a test can ask for Windows' (magpie ``zcodeOS``)."""
    return sys.platform


def data_home() -> Path:
    """Where ZCode keeps its ``.zcode`` data: the home ZCode reads, unless
    moved in its settings (magpie ``appdir.ZCodeDataIn``)."""
    platform = _platform()
    user = home_on(platform, _user_home(platform))
    try:
        setting = json.loads(read_text(user / ".zcode" / "v2" / "setting.json"))
    except (OSError, ValueError):
        return user
    moved = setting.get("dataBaseDir") if isinstance(setting, dict) else None
    if isinstance(moved, str) and moved.strip() and _rooted(moved.strip(), platform):
        return Path(moved.strip())
    return user


def home() -> Path:
    return data_home() / ".zcode"


def config_path() -> Path:
    return home() / "v2" / "config.json"


def rules_path() -> Path:
    return home() / "v2" / "provider_config.json"


def _doc(path: Path) -> tuple[ConfigText, dict[str, Any]]:
    text = ConfigText.read(path)
    return text, (edit.load("json", text.text, str(path)) if text.text.strip() else {})


def _list(doc: dict[str, Any], key: str) -> list[Any]:
    value = edit.get_path(doc, key)[1]
    return list(value) if isinstance(value, list) else []


def _mine(rule: Any) -> bool:
    return isinstance(rule, dict) and rule.get("providerId") == PROVIDER_ID


def _format(config: dict[str, Any], rules: dict[str, Any]) -> str:
    """The API format of OpenProgram's provider: the one the user picked in
    ZCode's settings, else Anthropic Messages (magpie ``zcodeFormat``). Both
    files are written together, so where they differ the user changed one of
    them in ZCode; the one written last has their choice."""
    ruled = next((r.get("config", {}).get("api", {}).get("type") for r in _list(rules, PROVIDER_RULES)
                  if _mine(r) and isinstance(r.get("config"), dict) and isinstance(r["config"].get("api"), dict)), "")
    ruled = ruled if ruled in KINDS else ""
    kind = str((edit.get_path(config, ENTRY)[1] or {}).get("kind") or "") if isinstance(
        edit.get_path(config, ENTRY)[1], dict) else ""
    kinded = next((f for f, k in KINDS.items() if k == kind), "")
    if not kinded and not ruled:
        return "anthropic-messages"
    if not kinded or not ruled or kinded == ruled:
        return kinded or ruled
    try:
        return kinded if config_path().stat().st_mtime > rules_path().stat().st_mtime else ruled
    except OSError:
        return ruled


def levels_of(row: dict[str, Any]) -> list[str]:
    """A model's reasoning levels as ZCode names them: ``disabled`` turns thinking off."""
    out: list[str] = []
    for level in row.get("thinking_levels") or []:
        level = "disabled" if level in ("none", "off") else level
        if level not in out:
            out.append(level)
    return out


def default_level(levels: list[str]) -> str:
    """medium where the model has it, else its middle level that thinks."""
    if "medium" in levels:
        return "medium"
    on = [level for level in levels if level != "disabled"]
    return on[len(on) // 2] if on else levels[0]


def options_by_level(levels: list[str], own: dict[str, Any]) -> dict[str, Any]:
    """The provider options ZCode sends for each level: thinking off for
    ``disabled``, on with the level's budget for every other (with none for a
    level ZCode asks without thinking, and an always-thinking model refuses).
    A level's options already there are the user's and stay."""
    out: dict[str, Any] = {}
    for level in levels:
        if level in own:
            out[level] = own[level]
            continue
        thinking: dict[str, Any] = {"type": "disabled"}
        if level != "disabled":
            thinking = {"type": "enabled", "budget_tokens": BUDGETS.get(level, BUDGETS["medium"])}
        out[level] = {"thinking": thinking}
    return out


def window_of(row: dict[str, Any]) -> int:
    """The model's window ZCode is told, held to the longest context the user
    set for every model (``context_cap``); 0 when the catalog doesn't know it."""
    return context_cap.capped(model_rows.window(row))


def _output(row: dict[str, Any]) -> int:
    """The reply limit ZCode is told: the catalog's, kept within the window and capped."""
    out = min(model_rows.max_tokens(row), MAX_OUTPUT)
    window = window_of(row)
    return min(out, window) if window else out


def inputs_of(row: dict[str, Any], fmt: str) -> list[str]:
    """The kinds ZCode is told the model takes on ``fmt`` (magpie
    ``zcodeInputs``): text, an image when it takes one, and a video when its
    catalog entry lists one and the format is Messages or Chat Completions.
    ZCode attaches a video only to a model whose rule says ``supportsVideo``,
    and sends it as a Messages video block or a Chat ``video_url``, both of
    which the gateway carries on; on Responses ZCode refuses a video before
    asking. A PDF is not offered: a translated request loses one."""
    out = ["text"]
    if row.get("vision"):
        out.append("image")
    if fmt in ("anthropic-messages", "openai-chat-completions") and "video" in (row.get("input") or []):
        out.append("video")
    return out


def _number(value: Any) -> int:
    """A JSON number as an int, 0 for anything else (magpie ``numberOf``)."""
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def outputs_kept(want: dict[str, int], have: dict[str, int],
                 wanted: dict[str, list[int]]) -> tuple[dict[str, int], dict[str, list[int]]]:
    """``want``, the reply limit OpenProgram hands each model in one of
    ZCode's files, with ``have``'s, the file's own now, kept where it is the
    user's; and the record of every value OpenProgram has wanted there
    (magpie ``outputsKept``). A value in the file that is none OpenProgram
    ever wanted for that model was typed in ZCode and stays; one with no
    record yet (a model new to the file) is OpenProgram's."""
    out: dict[str, int] = {}
    following: dict[str, list[int]] = {}
    for model, value in want.items():
        out[model] = value
        was = [n for n in wanted.get(model) or [] if isinstance(n, int)]
        found = have.get(model) or 0
        if model in wanted and found > 0 and found != value and found not in was:
            out[model] = found
        if value > 0 and value not in was:
            was = [*was, value][-OUTPUTS_REMEMBERED:]
        if was:
            following[model] = was
    return out, following


def _outputs_record(at: Wiring, file: str) -> dict[str, list[int]]:
    record = (at.previous.get("outputs") or {}).get(file)
    return dict(record) if isinstance(record, dict) else {}


def _keep_outputs_record(at: Wiring, file: str, following: dict[str, list[int]]) -> None:
    outputs = dict(at.record.get("outputs") or at.previous.get("outputs") or {})
    outputs[file] = following
    at.record["outputs"] = outputs


def _kept_address(config: dict[str, Any], rules: dict[str, Any], base: str, key: str) -> tuple[str, str]:
    """The address and key a sync gives OpenProgram's provider in both files
    (magpie ``zcodeKept``, ``zcodeAddress``): one on another machine (an
    OpenProgram on a NAS) found in either file, the rules first, with its
    key, so an edit ZCode's settings made to one file is carried to the
    other; else the gateway's. An address on this machine's loopback is
    OpenProgram's own and follows the gateway."""
    def address(was: Any, was_key: Any) -> tuple[str, str]:
        was = was if isinstance(was, str) else ""
        if not on_another_machine(was) or same_gateway(was, base):
            return base, key
        return was, (was_key if isinstance(was_key, str) and was_key else key)

    for rule in _list(rules, PROVIDER_RULES):
        if not _mine(rule):
            continue
        cfg = rule.get("config") if isinstance(rule.get("config"), dict) else {}
        api = cfg.get("api") if isinstance(cfg.get("api"), dict) else {}
        access = cfg.get("access") if isinstance(cfg.get("access"), dict) else {}
        if on_another_machine(str(api.get("baseUrl") or "")):
            return address(api.get("baseUrl"), access.get("apiKey"))
    entry = edit.get_path(config, ENTRY)[1]
    options = entry.get("options") if isinstance(entry, dict) and isinstance(entry.get("options"), dict) else {}
    return address(options.get("baseURL"), options.get("apiKey"))


def provider_entry(at: Wiring, current: Any, fmt: str, base: str, rows: Optional[list[dict[str, Any]]] = None,
                   key: Optional[str] = None) -> dict[str, Any]:
    """OpenProgram's provider in config.json for ``rows`` (the models picked
    for ZCode); one turned off in ZCode stays off, and a ``limit.output``
    typed into one of its models stays (magpie ``zcodeOutputsKept``)."""
    rows = at.models if rows is None else rows
    current = current if isinstance(current, dict) else {}
    old_models = current.get("models") if isinstance(current.get("models"), dict) else {}
    models: dict[str, Any] = {}
    for row in rows:
        limit: dict[str, Any] = {"context": window_of(row) or context_cap.unknown_window(UNKNOWN_WINDOW)}
        if _output(row):
            # without it ZCode caps every reply at 32000 tokens
            limit["output"] = _output(row)
        model: dict[str, Any] = {"name": row.get("name") or row["id"], "limit": limit,
                                 "modalities": {"input": inputs_of(row, fmt), "output": ["text"]}}
        levels = levels_of(row)
        if levels:
            old = (old_models.get(row["id"]) or {}).get("reasoning") if isinstance(old_models.get(row["id"]), dict) else None
            old = old if isinstance(old, dict) else {}
            # a default an older writer kept as defaultVariant is carried over
            was = old.get("defaultLevel") or old.get("defaultVariant")
            own = old.get("providerOptionsByLevel") if isinstance(old.get("providerOptionsByLevel"), dict) else {}
            model["reasoning"] = {"enabled": True, "levels": levels,
                                  "defaultLevel": was if was in levels else default_level(levels),
                                  "providerOptionsByLevel": options_by_level(levels, own)}
        models[row["id"]] = model
    want = {model: entry["limit"]["output"] for model, entry in models.items() if entry["limit"].get("output")}
    if want:
        have = {model: _number(((entry or {}).get("limit") or {}).get("output"))
                for model, entry in old_models.items() if isinstance(entry, dict) and isinstance(entry.get("limit"), dict)}
        kept, following = outputs_kept(want, have, _outputs_record(at, "config"))
        _keep_outputs_record(at, "config", following)
        for model, value in kept.items():
            if value > 0:
                models[model]["limit"]["output"] = value
    return {"name": "OpenProgram", "kind": KINDS[fmt], "enabled": current.get("enabled") is not False,
            "source": "custom", "options": {"apiKey": at.key if key is None else key, "baseURL": base},
            "models": models}


def _merge_kept(old: dict[str, Any], new: dict[str, Any], replace: tuple[str, ...] = ()) -> dict[str, Any]:
    """``new`` with every key ``old`` had that ``new`` doesn't set, except ``replace`` (magpie ``mergeKept``)."""
    out = dict(new)
    for key, value in old.items():
        if key not in out and key not in replace:
            out[key] = value
    return out


# Native web search (magpie zcodeWebSearch)
#
# ZCode offers a model its WebSearch tool only where the model's rule says it
# has native web search (``properties.supportsNativeWebSearch``, 原生联网搜索
# in a model's settings), off by default. Its tool then asks the model again
# with Anthropic's web_search tool, which only an Anthropic Messages provider
# is sent: on another API format ZCode fails the search. The gateway has the
# provider search for such a request where the provider can
# (``conversion.searches``), so native web search is turned on for each such
# model OpenProgram lists while the format is Anthropic Messages.
#
# ZCode writes a change to a model with its recommended config into the
# model's rule and leaves a value equal to its default out of it: unticking
# native web search takes the key out. So the models OpenProgram turned it on
# for are kept (:func:`searched_path`), and one of them whose rule has no key
# now was unticked in ZCode and stays off. A value in the rule is kept.

SEARCH_KEY = "supportsNativeWebSearch"


def searched_path() -> Path:
    """The models OpenProgram turned ZCode's native web search on for (magpie
    keeps them in its stash, ``zcode.web_search``)."""
    from ..keys import gateway_dir
    return gateway_dir() / "zcode-web-search.json"


def read_searched() -> tuple[set[str], bool]:
    """The models in :func:`searched_path`, and whether it could be read: one
    there that can't be is unknown, and nothing is turned on."""
    try:
        data = json.loads(searched_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set(), True
    except (OSError, ValueError):
        return set(), False
    if not isinstance(data, list):
        return set(), False
    return {str(model) for model in data}, True


def put_searched(searched: set[str], ids: list[str]) -> None:
    """Keep ``searched``, only for models still listed (``ids``), written only when it changes."""
    keep = [model for model in ids if model in searched]
    if read_searched() == (set(keep), True) and (keep or not searched_path().exists()):
        return
    edit.write_atomic(searched_path(), json.dumps(keep) + "\n", keep_mode=False)


def searches(model: str) -> bool:
    from ..conversion import ref_searches
    return ref_searches(model)


def web_search(old: Optional[dict[str, Any]], model: str, can: bool, searched: set[str]) -> tuple[bool, bool]:
    """What OpenProgram's rule for ``model``, which says ``old`` now, says of
    native web search: ``(value, set)``. ``can`` is whether ZCode's search
    reaches a provider that searches (Anthropic Messages, the provider
    searches, and the record could be read). ``searched`` is updated."""
    config = (old or {}).get("config") if isinstance((old or {}).get("config"), dict) else {}
    props = config.get("properties") if isinstance(config.get("properties"), dict) else {}
    was = props.get(SEARCH_KEY)
    had = isinstance(was, bool)
    if not can:
        # OpenProgram's on can't be used there; the user's own value stays
        if had and was and model in searched:
            searched.discard(model)
            return False, False
        return bool(was), had
    if had:
        if was:
            searched.add(model)
        return bool(was), True
    if model in searched:
        return False, False  # unticked in ZCode
    searched.add(model)
    return True, True


def rules_sets(at: Wiring, rules: dict[str, Any], fmt: str, base: str, rows: Optional[list[dict[str, Any]]] = None,
               key: Optional[str] = None) -> dict[str, Any]:
    """OpenProgram's provider rule and its models' rules (for ``rows``, the
    models picked for ZCode) in provider_config.json, every other rule as
    ZCode wrote it (magpie ``zcodeRules``)."""
    rows = at.models if rows is None else rows
    key = at.key if key is None else key
    old: Optional[dict[str, Any]] = None
    providers: list[Any] = []
    at_index = -1
    for rule in _list(rules, PROVIDER_RULES):
        if _mine(rule):
            old, at_index = rule, len(providers)
            continue
        providers.append(rule)
    manual = _list(rules, MANUAL_RULES)
    by_hand = {rule.get("modelId") for rule in manual if _mine(rule)}
    models = [rule for rule in _list(rules, MODEL_RULES) if not _mine(rule)]
    ours = {rule.get("modelId"): rule for rule in _list(rules, MODEL_RULES) if _mine(rule)}
    searched, known = read_searched()
    # a maxOutputTokens typed into a model's rule in ZCode's settings stays;
    # OpenProgram's is put where the user set none (magpie outputsKept)
    want = {row["id"]: _output(row) for row in rows if _output(row) and row["id"] not in by_hand}
    have = {}
    for model, rule in ours.items():
        config = rule.get("config") if isinstance(rule.get("config"), dict) else {}
        specs = config.get("optionSpecs") if isinstance(config.get("optionSpecs"), dict) else {}
        spec = specs.get("maxOutputTokens") if isinstance(specs.get("maxOutputTokens"), dict) else {}
        have[model] = _number(spec.get("max"))
    kept_out, following = outputs_kept(want, have, _outputs_record(at, "rules"))
    _keep_outputs_record(at, "rules", following)
    ids = []
    for row in rows:
        ids.append(row["id"])
        if row["id"] in by_hand:
            searched.discard(row["id"])
            continue  # set by hand in ZCode: its own settings
        input_format: dict[str, Any] = {"supportsImage": bool(row.get("vision"))}
        if "video" in inputs_of(row, fmt):
            input_format["supportsVideo"] = True
        props: dict[str, Any] = {"inputFormat": input_format}
        if window_of(row):
            props["contextWindow"] = window_of(row)
        can = fmt == "anthropic-messages" and known and searches(row["id"])
        value, has = web_search(ours.get(row["id"]), row["id"], can, searched)
        if has:
            props[SEARCH_KEY] = value
        config: dict[str, Any] = {"properties": props}
        # ZCode's own rules give a model it doesn't know 32000 tokens out and
        # thinking only on or off
        specs: dict[str, Any] = {}
        if kept_out.get(row["id"], 0) > 0:
            specs["maxOutputTokens"] = {"max": kept_out[row["id"]]}
        if levels_of(row):
            specs["reasoningLevel"] = {"values": levels_of(row)}
        if specs:
            config["optionSpecs"] = specs
        models.append({"providerId": PROVIDER_ID, "modelId": row["id"], "config": config})
    rule: dict[str, Any] = {
        "providerId": PROVIDER_ID, "providerName": "OpenProgram", "enabled": True,
        "config": {"group": "standard-personal", "access": {"type": "api-key", "apiKey": key},
                   "api": {"type": fmt, "baseUrl": base}, "personalModelIds": ids, "modelOrder": ids},
    }
    if old is not None:
        # turned off in ZCode, it stays off; what the user set on it in ZCode
        # (its name, logo, a header) stays; the address, key, format and model
        # lists are OpenProgram's
        if isinstance(old.get("enabled"), bool):
            rule["enabled"] = old["enabled"]
        if isinstance(old.get("providerName"), str) and old["providerName"].strip():
            rule["providerName"] = old["providerName"]
        if isinstance(old.get("config"), dict):
            rule["config"] = _merge_kept(old["config"], rule["config"], ("group", "personalModelIds", "modelOrder"))
        rule = _merge_kept(old, rule)
    if at_index >= 0:
        providers.insert(at_index, rule)
    else:
        providers.append(rule)
    if known:
        put_searched(searched, ids)
    sets: dict[str, Any] = {PROVIDER_RULES: providers, MODEL_RULES: models, MANUAL_RULES: manual}
    if rules.get("schemaVersion") is None:
        sets["schemaVersion"] = 1
    return sets


def _wire(at: Wiring) -> list[Write]:
    config_file, rules_file = config_path(), rules_path()
    _, config = _doc(config_file)
    rules_text, rules = _doc(rules_file)
    fmt = _format(config, rules)
    base, key = at.base(PROTOCOLS[fmt]), at.key
    if at.syncing:
        # a sync leaves an address on another machine as it found it;
        # connecting points the provider here
        base, key = _kept_address(config, rules, base, key)
    rows = model_rows.listed(at.values, at.models)
    writes = [Write(config_file, "json", listing=True,
                    sets={ENTRY: provider_entry(at, edit.get_path(config, ENTRY)[1], fmt, base, rows, key)})]
    # a ZCode that keeps its providers as rules, with OpenProgram's taken out
    # there, had it removed in ZCode: a sync doesn't put it back
    removed = at.syncing and rules_text.exists and not any(_mine(r) for r in _list(rules, PROVIDER_RULES))
    if not removed:
        writes.append(Write(rules_file, "json", listing=True, sets=rules_sets(at, rules, fmt, base, rows, key)))
    return writes


def _unwire(record: dict[str, Any]) -> None:
    """OpenProgram's provider out of both files, however ZCode changed them since."""
    searched_path().unlink(missing_ok=True)
    for path in (config_path(), rules_path()):
        text, doc = _doc(path)
        if not text.exists:
            continue
        sets: dict[str, Any] = {}
        deletes: list[str] = []
        if edit.get_path(doc, ENTRY)[0]:
            deletes.append(ENTRY)
        for key in (PROVIDER_RULES, MODEL_RULES, MANUAL_RULES):
            listed = _list(doc, key)
            if any(_mine(rule) for rule in listed):
                sets[key] = [rule for rule in listed if not _mine(rule)]
        if sets or deletes:
            try:
                text.write(edit.edit("json", text.text, sets=sets or None, deletes=deletes or None, where=str(path)))
            except OSError as exc:
                raise ConfigUnreadable(f"{path} cannot be written: {exc}", zh=f"无法写入 {path}：{exc}") from exc


def agent() -> Agent:
    return Agent(
        id="zcode", name="ZCode", icon="zcode", aliases=("z-code",), kind="app", protocol="anthropic",
        dir=home, path=config_path, ua=("zcode",),
        # connecting is picking OpenProgram as ZCode's provider; its picker
        # lists the models picked for it, in both files (magpie ListsModels)
        fields=[Field("provider", "Provider", options=lambda: [(PROVIDER_ID, "OpenProgram")]),
                model_rows.listed_field()],
        wire=_wire, unwire=_unwire, loose=(ENTRY, PROVIDER_RULES, MODEL_RULES, MANUAL_RULES),
        # its config is a file others may read: a key that names it
        named_key=True,
    )
