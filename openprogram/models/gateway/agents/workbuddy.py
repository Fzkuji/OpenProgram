"""WorkBuddy and WorkBuddy AI (Tencent's CodeBuddy desktop app; ``~/.workbuddy/models.json``).

After yetone/magpie ``internal/agent/workbuddy.go`` (MIT License, Copyright
(c) yetone). WorkBuddy takes models of one's own from
``~/.workbuddy/models.json`` (``$WORKBUDDY_CONFIG_DIR`` if set): a list of
OpenAI chat-completions models, or ``{"models": […], "availableModels": […]}``
as CodeBuddy Code's CLI writes it. Its own "local models" are entries of the
same list (``local: true``)::

    [{"id": "deepseek/deepseek-chat", "name": …, "vendor": "openprogram",
      "apiKey": "<key naming WorkBuddy>", "url": "http://127.0.0.1:<port>/…/v1/chat/completions",
      "maxInputTokens": …, "maxOutputTokens": …,
      "contextWindow": {"supportedLengths": [200000, …], "defaultLength": …},
      "supportsToolCall": true, "supportsImages": …, "supportsReasoning": true,
      "reasoning": {"supportedEfforts": […], "canDisableThinking": …, "defaultEffort": …}}]

WorkBuddy shows them in its picker as ``custom-local:<id>`` and asks ``url``
for model ``<id>``, with ``reasoning_effort``, under ``Bearer apiKey``. 5.6's
app.asar watches the file only when it was there at start, and the watch is
on the file itself, so a rewrite can go unseen until a restart; the row
offers one (``App``). The model is picked per task in WorkBuddy's window, not
in a file, so what connecting sets is whether OpenProgram's models are in
that picker. Its requests say ``CLI/<ver> WorkBuddy/<ver>``, so they are
told apart by their key.

OpenProgram's entries are those of vendor ``openprogram``, and those under
its key too: WorkBuddy's model settings save an edited entry under the
vendor of the provider it matches ("Custom"), and may encrypt its
``apiKey``, neither of which makes it the user's or drift. The user's own
stay as WorkBuddy wrote them; one whose id is a model of OpenProgram's
keeps that id, and that model is left out. A model turned off in WorkBuddy
stays off, the default effort set on one in WorkBuddy's model settings stays
while the model still offers it, and a ``maxOutputTokens`` typed into one
stays (magpie ``outputsKept``: a value OpenProgram never wanted there for
that model is the user's). Models the user pointed at an OpenProgram on
another machine (a NAS's) stay there with its key: a sync brings the models
up to date, not the address. WorkBuddy's picker lists the models picked for
it (the Models field, magpie ``ListsModels``), connecting being the switch. A new file is a bare list for WorkBuddy, as it writes
one, and ``{"models": […]}`` for CodeBuddy Code (``codebuddy.py``), as its
docs give it; a list of the models to show (``availableModels``) keeps
showing OpenProgram's.

WorkBuddy AI, the international build (bundle ``com.workbuddy.workbuddy-ai``),
is the same app with its data in ``~/.workbuddy-ai`` (its
``cli/product.json`` ``dataFolderName``); it is an agent of its own, its
models under its own key, so each build's picker is written in its own folder.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from . import context_cap
from .base import ROOT, Agent, App, Members, Wiring, Write, agent_dir, taken
from .model_rows import listed, listed_field

VENDOR = "openprogram"
#: The smaller context WorkBuddy offers beside a model's whole window, the
#: size its own models offer.
SMALL_WINDOW = 200000
#: A model whose window isn't known is given this one.
DEFAULT_WINDOW = 200000
#: Some vendors report their window as the output limit (grok's 500000);
#: WorkBuddy would offer that much (magpie ``zcodeMaxOutput``).
MAX_OUTPUT = 128000
#: The stash record of the reply limits OpenProgram wanted in each
#: models.json (magpie ``outputsWantedKey``), by file and model.
OUTPUTS_RECORD = "workbuddy#outputs"
#: How many values a model's record keeps (magpie ``outputsRemembered``).
OUTPUTS_REMEMBERED = 8

APP = App("com.tencent.workbuddy.mac", ("WorkBuddy.app",))
AI_APP = App("com.workbuddy.workbuddy-ai", ("WorkBuddy AI.app",))


def default_level(levels: list[str]) -> str:
    """medium where a model takes it, else the middle of its levels (magpie ``zcodeDefaultLevel``)."""
    if "medium" in levels:
        return "medium"
    on = [level for level in levels if level != "disabled"]
    return on[len(on) // 2] if on else levels[0]


def buddy_model(model: dict[str, Any], key: str, v1: str) -> dict[str, Any]:
    """One model as a models.json entry (magpie ``buddyModel``), keys sorted as Go writes them."""
    context = int(model.get("context_window") or 0) or context_cap.unknown_window(DEFAULT_WINDOW)
    entry: dict[str, Any] = {
        "id": model["id"], "name": model.get("name") or model["id"], "vendor": VENDOR,
        "apiKey": key, "url": v1 + "/chat/completions", "maxInputTokens": context,
        "supportsToolCall": True, "supportsImages": bool(model.get("vision")), "supportsReasoning": False,
    }
    # WorkBuddy offers a choice of context only for a model whose
    # contextWindow lists two sizes or more (its own Opus has 200K and 1M);
    # the session's budget is defaultLength, so it is the whole window
    if context > SMALL_WINDOW:
        entry["contextWindow"] = {"supportedLengths": [SMALL_WINDOW, context], "defaultLength": context}
    # without it WorkBuddy caps every reply at its own default
    output = int(model.get("max_tokens") or 0)
    if output > 0:
        entry["maxOutputTokens"] = min(output, context, MAX_OUTPUT)
    efforts = list(model.get("thinking_levels") or [])
    levels: list[str] = []
    for level in efforts:
        if level != "none" and level not in levels:
            levels.append(level)
    if levels:
        entry["supportsReasoning"] = True
        entry["reasoning"] = {"supportedEfforts": levels, "canDisableThinking": "none" in efforts,
                              "defaultEffort": default_level(levels)}
    return dict(sorted(entry.items()))


def read_doc(path: Path) -> Any:
    """models.json as read: a list, an object, or None when empty or absent."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None  # the engine refuses the file with its reason


def outputs_kept(path: Path, want: dict[str, int], have: dict[str, int]) -> dict[str, int]:
    """``want``, the reply limit OpenProgram hands each model of the file at
    ``path``, with ``have``'s, the file's own now, kept where it is the
    user's: a value OpenProgram never wanted for that model. A model new to
    the record is OpenProgram's. Every value wanted is recorded (magpie
    ``outputsKept``)."""
    from .. import stash
    try:
        whole = dict((stash.entry(OUTPUTS_RECORD) or {}).get("wanted") or {})
    except stash.StashUnreadable:
        return dict(want)
    record = dict(whole.get(str(path)) or {})
    out: dict[str, int] = {}
    after: dict[str, list[int]] = {}
    for ref, wanted in want.items():
        out[ref] = wanted
        was = [int(v) for v in record.get(ref) or [] if isinstance(v, int)]
        found = have.get(ref) or 0
        if ref in record and found > 0 and found != wanted and found not in was:
            out[ref] = found
        if wanted <= 0 or wanted in was:
            if was:
                after[ref] = was
            continue
        after[ref] = (was + [wanted])[-OUTPUTS_REMEMBERED:]
    if after != record:
        if after:
            whole[str(path)] = after
        else:
            whole.pop(str(path), None)
        try:
            stash.put(OUTPUTS_RECORD, {"wanted": whole} if whole else None)
        except stash.StashUnreadable:
            pass
    return out


def buddy_write(path: Path, at: Wiring, *, bare_new: bool) -> Write:
    """OpenProgram's models in a models.json, the user's entries left as they
    are (magpie ``buddyWriteAt``); ``bare_new``: a new file is a bare list."""
    from .kun import on_another_machine
    doc = read_doc(path)
    found = doc if isinstance(doc, list) else (doc.get("models") if isinstance(doc, dict) else None)
    entries = [e for e in (found or []) if isinstance(e, dict)]
    # the keys OpenProgram's models are asked with: this gateway's, or that
    # of an OpenProgram on another machine the user pointed them at
    keys = {at.key} | {str(e["apiKey"]) for e in entries if e.get("vendor") == VENDOR and e.get("apiKey")}
    mine, theirs = [], []
    for e in entries:
        # WorkBuddy's model settings save an edited entry under the vendor of
        # the provider it matches, "Custom" for OpenProgram's: still ours by
        # its key, which a sync must not add a second time
        if e.get("vendor") == VENDOR or (e.get("id") and e.get("apiKey") in keys):
            mine.append(e)
        else:
            theirs.append(e)
    remote = next((e for e in mine if on_another_machine(str(e.get("url") or ""))), None)
    off = {e.get("id") for e in mine if e.get("disabled") is True}
    efforts = {e.get("id"): (e.get("reasoning") or {}).get("defaultEffort") or (e.get("reasoning") or {}).get("effort") or ""
               for e in mine if isinstance(e.get("reasoning"), dict)}
    have_out = {e.get("id"): e["maxOutputTokens"] for e in mine if isinstance(e.get("maxOutputTokens"), int)}
    v1 = at.base("openai-chat")
    # an id of the user's own entry is theirs: the model of OpenProgram's
    # under it can't be told apart from it, and is left out
    their_ids = {e.get("id") for e in theirs}
    entries_out = [buddy_model(model, at.key, v1) for model in listed(at.values, at.models)]
    entries_out = [e for e in entries_out if e["id"] not in their_ids]
    # a reply limit typed into the file stays; OpenProgram's goes where the
    # user set none (magpie outputsKept)
    kept_out = outputs_kept(path, {e["id"]: e["maxOutputTokens"] for e in entries_out if e.get("maxOutputTokens")},
                            have_out)
    items = []
    for entry in entries_out:
        if kept_out.get(entry["id"], 0) > 0:
            entry["maxOutputTokens"] = kept_out[entry["id"]]
        if entry["id"] in off:
            entry["disabled"] = True
        reasoning = entry.get("reasoning")
        # the default effort set in WorkBuddy's model settings (or by hand)
        # stays while the model still has it, Auto ("") included
        if reasoning and entry["id"] in efforts:
            was = efforts[entry["id"]]
            if not was:
                reasoning.pop("defaultEffort", None)
            elif was in reasoning["supportedEfforts"]:
                reasoning["defaultEffort"] = was
        if remote is not None:
            # models pointed at an OpenProgram on another machine stay there
            entry["url"] = remote.get("url")
            if remote.get("apiKey"):
                entry["apiKey"] = remote["apiKey"]
        items.append(dict(sorted(entry.items())))
    ids = list(dict.fromkeys([*(e.get("id") for e in mine if e.get("id") not in their_ids),
                              *(e["id"] for e in items)]))
    # where OpenProgram's entries were, which they keep, else at the end (magpie
    # buddyWriteAt). An effort, an on/off, a reply limit, the vendor and key
    # WorkBuddy saves, or an address set in WorkBuddy's model settings is no drift
    members = Members({"id": {"in": ids}}, items, keep_place=True,
                      loose=("reasoning", "disabled", "maxOutputTokens", "vendor", "apiKey", "url"))
    if isinstance(doc, list) or (doc is None and bare_new):
        return Write(path, "json", listing=True, members={ROOT: members})
    sets: dict[str, Any] = {}
    available = doc.get("availableModels") if isinstance(doc, dict) else None
    if isinstance(available, list) and available:
        # a list of the models to show keeps showing OpenProgram's
        ours = {e.get("id") for e in mine}
        sets["availableModels"] = [m for m in available if m not in ours] + [e["id"] for e in items]
    return Write(path, "json", listing=True, sets=sets, members={"models": members})


def _detect(home, app: App):
    def detect() -> bool:
        """On a Mac its app bundle: dragging WorkBuddy.app to the Trash leaves
        its folder behind. Elsewhere, its models.json or its folder."""
        folder = home()
        if taken(folder):
            return False
        if sys.platform == "darwin":
            from .desktop_apps import installed
            return installed(app)
        return (folder / "models.json").is_file() or agent_dir(folder)
    return detect


def _build(id: str, name: str, home, aliases: tuple[str, ...], app: App) -> Agent:
    def path() -> Path:
        return home() / "models.json"
    return Agent(
        id=id, name=name, icon="workbuddy-color", aliases=aliases, kind="app", protocol="openai-chat",
        dir=home, path=path, ua=(id,), named_key=True, app=app, detect=_detect(home, app), detect_only=True,
        # its picker lists the models picked for it (magpie ListsModels, #1508)
        fields=[listed_field()], wire=lambda at: [buddy_write(path(), at, bare_new=True)],
    )


def workbuddy_home() -> Path:
    return Path(os.environ.get("WORKBUDDY_CONFIG_DIR") or str(Path.home() / ".workbuddy")).expanduser()


def workbuddy_ai_home() -> Path:
    # WORKBUDDY_CONFIG_DIR is WorkBuddy's: both builds would read a folder
    # it names, which that agent writes already
    return Path.home() / ".workbuddy-ai"


def agent() -> Agent:
    return _build("workbuddy", "WorkBuddy", workbuddy_home, ("work-buddy",), APP)


def extra_agents() -> list[Agent]:
    """WorkBuddy AI, its international build, a row of its own."""
    return [_build("workbuddy-ai", "WorkBuddy AI", workbuddy_ai_home, ("workbuddy-intl", "workbuddyai"), AI_APP)]
