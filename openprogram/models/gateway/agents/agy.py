"""Antigravity CLI, ``agy`` (``~/.gemini/antigravity-cli``).

After yetone/magpie ``internal/agent/agy.go`` and ``plugged_launch.go`` (MIT
License, Copyright (c) yetone). agy keeps its settings in
``settings.json``. With ``"modelProvider": "gemini"`` it asks a Gemini API
endpoint rather than Google's own backend, and lists the models of
``customModelsConfig.customModels``, each ``{apiProvider, modelName}``, the
one picked being ``model``. The gateway speaks the Gemini API, so connecting
adds one custom model per enabled OpenProgram model, keyed
``openprogram/<provider>/<model>``, and a model that takes two or more of
low, medium, high, xhigh and max once more per level (``…:<level>`` with that
``thinkingLevel``): agy turns its ``/effort`` away for every custom model,
and lists them by key in ``/model``, so each level is one of its own there.

None of that goes into ``settings.json``: with ``modelProvider`` gemini in it
every agy runs on an API key, with no Google account, and remote control,
which needs the sign-in, is gone. The provider, the model and the custom
models (the user's own too, since agy takes the key whole) are in a file of
OpenProgram's beside it, ``openprogram-settings.json``, written whole and
rewritten as the model list changes, which the launch command hands agy as
``--settings`` for that one session. ``settings.json`` stays the user's, and
a plain ``agy``, and ``agy remote-control``, run on their Google sign-in.

agy takes the endpoint and key only from its environment
(``GOOGLE_GEMINI_BASE_URL``, ``GEMINI_API_KEY``; no ``.env`` file), so the
agent's row gives the command that starts it with them (:attr:`Agent.launch`).
That names the model with ``--model`` too: agy asks for a custom model picked
in settings or its ``/model`` picker with no model name ("model is empty");
only one given on the command line resolves. Its requests go out as Google's
Gemini SDK's, with nothing of agy's own, so the gateway knows them by the
key alone: agy is given a key of its own.

So that typing ``agy`` just works, OpenProgram puts a function named
``agy`` in the profile of each shell the user has, between ``# >>>
openprogram agy >>>`` and ``# <<< openprogram agy <<<`` (``shellfn.py``),
while agy is on one of OpenProgram's models, and takes it out on
disconnect, after a ``/model`` pick agy wrote into ``settings.json``
is taken out of it (``unwire``). It runs ``openprogram agy run``, which starts the real agy with
the two variables, ``--settings`` and ``--model`` while OpenProgram's file
names one of its models, and as it is otherwise (and plain for
``remote-control``, which needs agy's Google sign-in); PowerShell's asks
``openprogram agy env`` for them, since the app it would run is a GUI
program PowerShell doesn't wait for. A terminal open before takes the
command from the row.

Its row's Subagents line picks the model agy's subagents and swarm workers
run on: they name only agy's own Gemini models, which the gateway moves to it
on each request (``gateway/agy_subagent.py``); left unset they go as asked.

Two choices sit beside the model in its row: the effort the gateway asks
agy's requests for (``agent_effort.py``: agy's ``/effort`` is turned away
for custom models and its settings have no key for it), and "fast tools",
OpenProgram's plugin for Antigravity (``fasttools/``), written by the
``after`` hook while it is picked and kept starting this OpenProgram by
``keep``. Both are the user's own settings, not wiring (``kept`` fields,
``kept_picks.py``): they outlive disconnecting and come back with the next
connect, and fast tools is set on the row while disconnected too.

"Only switch agy's sign-in" (``switch_only``, magpie's ``SwitchOnly`` on
agy-cli) and the Google Account field below it (``account``) switch agy's own
Google sign-in, in the keyring entry agy and the Antigravity app read, among
the accounts OpenProgram keeps for it (``agy_accounts.py``), connected or
not; "Add another Google account" signs one in with Google under
Antigravity's own client (``agy_signin.py``). A pick that something running
holds back is made around the idle Antigravity app or once it has finished
(``agy_pick.py``). The gateway serves no request on these accounts.

:attr:`Agent.check` says when OpenProgram's file, which goes whole on
disconnect, lost the custom model agy starts on, or names a provider other
than gemini. agy also reads the Antigravity app's gateway in
``~/.gemini/config/config.json`` and has no setting of its own to stay off
it, so with the app on OpenProgram an agy not connected on its own row is on
it too (:func:`through_app`).

In a WSL distro, where no OpenProgram runs to start agy, the function reads
the model from OpenProgram's file itself with ``sed`` and starts agy with
the gateway's address as the distro reaches it (:func:`distro_function`), in
the profiles of the distro's shells (:func:`distro_profiles`); a
:class:`Place` says where the distro's home is. Each running distro
with agy has a row of its own, ``agy@wsl:<distro>`` (:func:`agent_in`).
"""
from __future__ import annotations

import json
import os
import posixpath
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.language import said, tr

from .base import ROOT, Agent, Field, Wiring, Write
from .shellfn import posix_quote, ps_quote

PREFIX = "openprogram/"
MODELS_KEY = "customModelsConfig.customModels"
OVERRIDE = "openprogram-settings.json"
API_PROVIDER = "API_PROVIDER_GOOGLE_GEMINI"
#: The levels a custom model of agy's takes as its ``thinkingLevel``, weakest
#: first (magpie ``agyLevelNames``): agy 1.5.20 takes low, medium, high, xhigh
#: and max and asks the model at it; with the first three alone a model of high
#: and max had no level to pick in agy's ``/model``. An older agy ignores a level
#: it doesn't take and asks the model's own.
LEVEL_NAMES = ("low", "medium", "high", "xhigh", "max")
#: What asks agy for its remote control, which only a Google sign-in has.
PLAIN = ("remote-control", "--remote-control", "-remote-control")


def home() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli"


def config_path() -> Path:
    return home() / "settings.json"


def override_path() -> Path:
    return home() / OVERRIDE


def model_key(model: str) -> str:
    """The custom model's key for an OpenProgram model ``provider/model``."""
    return PREFIX + model


def levels(efforts: list[str]) -> list[str]:
    """The levels of ``efforts`` agy's custom models can ask, weakest first:
    none unless two or more, as one is no choice (magpie ``agyLevels``)."""
    lowered = {str(e).lower() for e in efforts or []}
    found = [level for level in LEVEL_NAMES if level in lowered]
    return found if len(found) >= 2 else []


def level_key(key: str, level: str) -> str:
    return f"{key}:{level}"


def own_models(path: Path | None = None) -> dict[str, Any]:
    """The user's own custom models, as ``settings.json`` (``path``, this
    machine's by default) has them."""
    from ..edit import ConfigText, ConfigUnreadable, get_path, load
    path = path if path is not None else config_path()
    try:
        text = ConfigText.read(path)
        if not text.exists:
            return {}
        present, models = get_path(load("jsonc", text.text, str(path)), MODELS_KEY)
    except (ConfigUnreadable, OSError):
        return {}
    if not present or not isinstance(models, dict):
        return {}
    return {key: value for key, value in models.items() if not str(key).startswith(PREFIX)}


def override_text(model: str, served: list[dict[str, Any]], settings: Path | None = None) -> str:
    """OpenProgram's settings file: the provider, the model and every custom
    model, the user's own too (those of ``settings``, this machine's
    settings.json by default), as agy takes the key whole."""
    models: dict[str, Any] = dict(own_models(settings))
    for row in served:
        key = model_key(row["id"])
        models[key] = {"apiProvider": API_PROVIDER, "modelName": row["id"]}
        for level in levels(row.get("thinking_levels") or []):
            models[level_key(key, level)] = {"apiProvider": API_PROVIDER, "modelName": row["id"], "thinkingLevel": level}
    body = {"modelProvider": "gemini", "model": model_key(model), "customModelsConfig": {"customModels": models}}
    return json.dumps(body, indent=2, ensure_ascii=False) + "\n"


def _json_get(path: Path, key: str) -> str:
    from ..edit import ConfigText, ConfigUnreadable, get_path, load
    try:
        text = ConfigText.read(path)
        if not text.exists:
            return ""
        present, value = get_path(load("jsonc", text.text, str(path)), key)
    except (ConfigUnreadable, OSError):
        return ""
    return value if present and isinstance(value, str) else ""


def _was() -> str:
    """The model agy was on when OpenProgram was switched on for it, when it was the user's own."""
    from .. import stash
    try:
        was = str((stash.entry("agy") or {}).get("was") or "")
    except stash.StashUnreadable:
        return ""
    return "" if was.startswith(PREFIX) else was


def migrate() -> str:
    """While OpenProgram's file is on one of its models, a model of
    OpenProgram's in ``settings.json`` is agy's ``/model``, which writes the
    pick into ``settings.json``, ``--settings`` or not (magpie ``migrate``).
    That pick is kept in OpenProgram's file (it is what agy starts on next)
    and ``settings.json``'s model goes back to what it was when OpenProgram
    was switched on, or out of it. The pick, "" for none."""
    from ..edit import ConfigText, ConfigUnreadable, edit
    picked = _json_get(config_path(), "model")
    if not picked.startswith(PREFIX) or not _json_get(override_path(), "model").startswith(PREFIX):
        return ""
    try:
        text = ConfigText.read(config_path())
        was = _was()
        new = edit("jsonc", text.text, sets={"model": was} if was else None,
                   deletes=None if was else ["model"], where=str(config_path()))
        if new != text.text:
            text.write(new)
    except (ConfigUnreadable, OSError):
        pass
    return picked


def _wire(at: Wiring) -> list[Write]:
    # the model agy runs on is its pick once made (its /model, moved here by
    # migrate): a sync, or a connect that keeps the row's model, leaves it; a
    # model picked on the row wins over it (magpie's Set drops migrate's pick)
    picked = migrate()
    if (at.previous.get("values") or {}).get("model") != at.model:
        picked = ""
    elif not picked:
        picked = override_model()
    text = override_text(at.model, at.models)
    if picked and picked != model_key(at.model):
        body = json.loads(text)
        if picked in body["customModelsConfig"]["customModels"]:
            body["model"] = picked
            text = json.dumps(body, indent=2, ensure_ascii=False) + "\n"
    # OpenProgram's file whole: it goes on disconnect, edited since or not (magpie dropOver)
    return [Write(override_path(), "file", content=text, listing=True, owns=(ROOT,))]


def _unwire(record: dict[str, Any]) -> None:
    # a /model pick agy wrote into settings.json goes out of it before the
    # stashed values go back (magpie Disconnect runs migrate first)
    migrate()


def override_model() -> str:
    """The model OpenProgram's file names while it is one of OpenProgram's, else ""."""
    model = _json_get(override_path(), "model")
    return model if model.startswith(PREFIX) else ""


def _on_route(_: Path, connected: bool, record: dict[str, Any]) -> None:
    from .. import stash
    if connected:
        own = _json_get(config_path(), "model")
        try:
            stash.update("agy", was=own if not own.startswith(PREFIX) else "")
        except (OSError, stash.StashUnreadable):
            pass
    shell(connected)


def launch_command(gateway: str, key: str, settings: str, model: str, powershell: bool) -> str:
    """The command that starts agy on the gateway at ``gateway`` with ``key``
    and OpenProgram's settings file, in PowerShell or a POSIX shell (magpie ``agyLaunchAt``)."""
    if powershell:
        return (f'$env:GEMINI_API_KEY="{key}"; $env:GOOGLE_GEMINI_BASE_URL="{gateway}"; '
                f"agy --settings {ps_quote(settings)} --model {ps_quote(model)}")
    return (f"GEMINI_API_KEY={key} GOOGLE_GEMINI_BASE_URL={gateway} "
            f"agy --settings {posix_quote(settings)} --model {posix_quote(model)}")


def _launch(at: Wiring) -> str:
    return launch_command(at.base("gemini"), at.key, str(override_path()), model_key(at.model),
                          sys.platform == "win32")


def _values() -> dict[str, str]:
    from .. import stash
    try:
        return dict((stash.entry("agy") or {}).get("values") or {})
    except stash.StashUnreadable:
        return {}


def _wiring() -> Wiring | None:
    from . import find
    from .engine import wiring
    values = _values()
    return wiring(find("agy"), values) if values.get("model") else None


# Starting it (magpie Agent.Start, plugged_launch.go Starting, cli/start_cli.go)

def starting() -> dict[str, Any]:
    """What starts agy: the command, the variables, the flags put before the
    user's arguments, and the model after ``--model``; ``model`` "" while it
    isn't on OpenProgram's, and it starts as it is."""
    out: dict[str, Any] = {"bin": "agy", "flag": "--model", "plain": list(PLAIN), "env": {}, "args": [], "model": ""}
    model = override_model()
    at = _wiring()
    if model and at is not None:
        out.update(env={"GEMINI_API_KEY": at.key, "GOOGLE_GEMINI_BASE_URL": at.base("gemini")},
                   args=["--settings", str(override_path())], model=model)
    return out


def run(args: list[str]) -> int:
    """``openprogram agy run [args…]``: the agy on PATH, given OpenProgram's
    variables and model while it is on one of OpenProgram's models, and as
    it is otherwise (and with ``remote-control``, which needs agy's Google
    sign-in). Every argument is agy's, ``--help`` too."""
    from .shellfn import run_launch
    return run_launch(starting(), args)


def env_lines(escaped: bool = False) -> list[str]:
    """``openprogram agy env [--escaped]``: the variables, each flag's value
    (``settings=<file>``) and the model, a ``NAME=value`` a line; nothing
    while agy isn't on OpenProgram's models. For PowerShell's function."""
    from .shellfn import launch_env_lines
    return launch_env_lines(starting(), escaped)


START_USAGE = """openprogram agy run [args…]   start agy, on OpenProgram while its model is one of OpenProgram's

The agy on your PATH starts with GEMINI_API_KEY, GOOGLE_GEMINI_BASE_URL,
--settings <OpenProgram's settings file> and --model <its model> (not when
you give --model yourself); every argument is agy's. Off OpenProgram's
models, or with remote-control, it starts as it is. The function agy
OpenProgram puts in your shell's profile runs this.

openprogram agy env           the variables and model it starts agy with, a
                              NAME=value a line; nothing while it isn't on OpenProgram.
                              With --escaped, % and what isn't ASCII are written %XX
"""


# The function agy in the user's shells (magpie agyFunction, agyShell)

def function(kind: str, prog: list[str]) -> str:
    """The function agy in a shell of ``kind``, which runs ``prog`` (this
    OpenProgram) to start it; the agy on PATH when ``prog`` is gone."""
    from .shellfn import launch_function
    return launch_function(kind, prog, "agy", {
        "bin": "agy", "flag": "--model", "plain": list(PLAIN), "args": ["--settings", ""],
        "env": dict.fromkeys(("GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL"), "")})


def shell(on: bool) -> list[str]:
    """Give the user's shells the function agy, or take it out of them; the
    profiles that have it. What fails leaves the setting as it is: the
    row's command still starts it."""
    from . import shellfn
    if not on:
        shellfn.drop_shell_function("agy")
        return []
    return shellfn.shell_function("agy", function)


def started_by() -> list[str]:
    """What a command line given to the user runs in place of ``agy`` on
    Windows while agy is connected: the function ``agy`` is PowerShell's
    alone, and only where a profile runs. Empty elsewhere."""
    from . import shellfn
    if sys.platform != "win32" or not _values().get("model"):
        return []
    return [shellfn.console_python(), *shellfn.cli_program()[1:], "agy", "run"]


def move_function() -> None:
    """Put a connected agy's function in the profile PowerShell reads when it
    is only in one it doesn't read (``shellfn.shell_function_unread``)."""
    from . import shellfn
    from .engine import owned
    if shellfn.shell_function_unread("agy") and owned("agy"):
        shell(True)


def _notice() -> str:
    from . import agy_pick, shellfn
    at = _wiring()
    if at is None:
        return ""
    command = _launch(at)
    pick = agy_pick.waiting()
    # a switch of agy's account held for later says so (magpie AgyWait on agy's row)
    after = f" {pick.said()}" if pick is not None else ""
    held = shellfn.shell_function_in("agy")
    if held:
        profiles = ", ".join(shellfn.tilde_home(p) for p in held)
        return tr(f"Type agy in a new terminal: OpenProgram added it to {profiles}, to start agy on "
                  f"OpenProgram's gateway and model (in a terminal open now: {command}).{after}",
                  f"在新终端中输入 agy 即可：OpenProgram 已把它加到 {profiles}，让 agy 使用 OpenProgram 的网关和模型启动"
                  f"（在已打开的终端中请运行：{command}）。{after}")
    return tr(f"agy takes OpenProgram's gateway and model only from how it is started — start it with {command}{after}",
              f"agy 只在启动时接受 OpenProgram 的网关和模型，请用这条命令启动：{command}{after}")


def _check() -> str:
    """What keeps a connected agy off the gateway, as it reads OpenProgram's
    file (magpie agy ``Check``): the custom model it starts on is gone from
    the file, or its provider isn't gemini (agy then asks Google directly)."""
    model = override_model()
    if not model:
        return ""
    from ..edit import ConfigText, ConfigUnreadable, get_path, load
    try:
        text = ConfigText.read(override_path())
        doc = load("jsonc", text.text, str(override_path())) if text.exists else {}
    except (ConfigUnreadable, OSError):
        return ""
    present, models = get_path(doc, MODELS_KEY)
    if not present or not isinstance(models, dict) or model not in models:
        return tr(f"Antigravity CLI's custom model {model} ({OVERRIDE}) is gone, so it no longer reaches OpenProgram",
                  f"Antigravity CLI 的自定义模型 {model}（{OVERRIDE}）已不存在，因此它不再连接到 OpenProgram")
    provider = doc.get("modelProvider")
    if provider != "gemini":
        said = provider if isinstance(provider, str) and provider else "(default)"
        return tr(f"Antigravity CLI's modelProvider ({OVERRIDE}) is {said}, not gemini, so it asks Google directly",
                  f"Antigravity CLI 的 modelProvider（{OVERRIDE}）是 {said}，不是 gemini，因此它直接请求 Google")
    return ""


# Through the Antigravity app (magpie agyThroughApp, Agent.ThroughSaid)

def through_app() -> str:
    """The app agy is on OpenProgram through, "" for none: agy takes its
    gateway from the Antigravity app's ``~/.gemini/config/config.json`` and
    has no setting of its own to stay off it (agy 1.5.20: a gateway turned
    off or emptied in its settings.json is ignored, ``--settings`` refuses
    the key, an empty ``AGY_LLM_GATEWAY_URL`` reads as unset). So with the
    app on OpenProgram agy is too, connected on its own row or not. An
    organisation's gateway or ``AGY_LLM_GATEWAY_URL`` naming another one wins
    over the file, and then neither is on OpenProgram; the legacy
    ``~/.antigravity/settings.json`` goes unread by agy."""
    from . import antigravity
    from ..edit import get_path
    doc = antigravity._load(antigravity.files()[0])
    if not antigravity.wired(doc):
        return ""
    ours = str(get_path(doc, "gateway.url")[1] or "")
    admin = str(get_path(antigravity._load(antigravity.admin_path()), "gateway.url")[1] or "")
    if admin and admin != ours:
        return ""
    env = os.environ.get("AGY_LLM_GATEWAY_URL") or ""
    if env and env != ours:
        return ""
    return "Antigravity"


def follow_model(*, release_followed_gateway: bool = False) -> str:
    """The CLI default the desktop app can use, or "" for Google's default."""
    from .. import stash
    from ..edit import ConfigText, ConfigUnreadable, get_path, load
    from . import antigravity, find

    from .cli_follow import NotFollowed

    def read(path: Path) -> dict:
        try:
            source = ConfigText.read(path)
            return load("jsonc", source.text, str(path)) if source.exists else {}
        except ConfigUnreadable as exc:
            raise NotFollowed(f"Cannot read Antigravity configuration at {path}.", zh=f"无法读取 {path} 中的 Antigravity 配置。") from exc

    if not find("agy").bin_path():
        raise NotFollowed("Install Antigravity CLI (agy) to follow its model.", zh="请安装 Antigravity CLI（agy），以跟随它的模型。")
    try:
        record = stash.entry("agy") or {}
    except stash.StashUnreadable as exc:
        raise NotFollowed("Cannot read Antigravity CLI's gateway settings.", zh="无法读取 Antigravity CLI 的网关设置。") from exc
    if (record.get("values") or {}).get("model"):
        override = read(override_path())
        model = override.get("model")
        models = get_path(override, MODELS_KEY)[1]
        entry = models.get(model) if isinstance(models, dict) and isinstance(model, str) else None
        # An effort suffix in agy's key belongs to the CLI. The catalog entry
        # carries the provider/model; the desktop keeps its own effort.
        ref = entry.get("modelName") if isinstance(entry, dict) else None
        if (override.get("modelProvider") != "gemini" or not isinstance(model, str) or not model.startswith(PREFIX)
                or not isinstance(ref, str) or "/" not in ref):
            raise NotFollowed("Select a working OpenProgram model in Antigravity CLI first.",
                             zh="请先在 Antigravity CLI 中选择一个可用的 OpenProgram 模型。")
        return ref
    # agy cannot override the enterprise gateway set by the desktop app.
    shared = read(antigravity.files()[0])
    if antigravity.wired(shared) and not release_followed_gateway:
        raise NotFollowed("Antigravity CLI currently uses the desktop gateway. Select a CLI model first.",
                         zh="Antigravity CLI 目前使用桌面应用的网关。请先选择一个 CLI 模型。")
    settings = read(config_path())
    if (settings.get("modelProvider") or settings.get("model")
            or get_path(read(antigravity.admin_path()), "gateway.url")[1]
            or os.environ.get("AGY_LLM_GATEWAY_URL")
            or get_path(shared, "gateway.enabled")[1] and not antigravity.wired(shared)):
        raise NotFollowed("Select an OpenProgram model in Antigravity CLI to follow this custom configuration.",
                         zh="请在 Antigravity CLI 中选择一个 OpenProgram 模型，以跟随这项自定义配置。")
    return ""


def through_said() -> str:
    """agy's row while it isn't connected on it but is on OpenProgram through
    the app: lit as connected, and going off only with the app; "" otherwise."""
    if _values().get("model"):
        return ""
    app = through_app()
    return tr(f"On OpenProgram through the {app} app · goes off only with {app}",
              f"通过 {app} 应用使用 OpenProgram · 只会随 {app} 一起停用") if app else ""


# agy in a WSL distro (magpie agyIn with a distro's place, agyDistroFunction)

@dataclass(frozen=True)
class Place:
    """A WSL distro's home as OpenProgram opens it (``home``, e.g.
    ``\\\\wsl.localhost\\Ubuntu\\home\\me``), the same folder as the distro
    names it (``native_home``, ``/home/me``) and the distro's ``/etc/passwd``
    as OpenProgram opens it (``passwd``, ``None`` when it can't). ``opens``
    is a path under the home where OpenProgram can open it, ``spells`` one so
    opened as the distro names it: through \\\\wsl.localhost Windows can't
    follow a link the distro has, so a folder that is one (``~/.gemini`` to
    ``/mnt/c/Users/me/.gemini``) is opened where it leads (``wsl.Distro.open``,
    magpie ``place.open``); ``None`` for paths opened as they are."""

    home: Path
    native_home: str
    passwd: Path | None = None
    opens: Optional[Callable[[Path], Path]] = None
    spells: Optional[Callable[[Path], str]] = None

    def join(self, *parts: str) -> Path:
        """``home/<parts>`` where OpenProgram can open it (magpie ``place.join``)."""
        path = self.home.joinpath(*parts)
        return self.opens(path) if self.opens is not None else path

    def native(self, path: Path | str) -> str:
        """``path``, under :attr:`home`, as the distro names it."""
        if self.spells is not None:
            return self.spells(Path(path))
        rel = os.path.relpath(str(path), str(self.home)).replace("\\", "/")
        return self.native_home.rstrip("/") + ("" if rel == "." else "/" + rel)


def distro_login_shell(at: Place) -> str:
    """The name of the login shell the distro's ``/etc/passwd`` gives the
    user whose home is ``at``'s; "bash" when it can't say (magpie ``distroLoginShell``)."""
    if at.passwd is None:
        return "bash"
    try:
        text = at.passwd.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "bash"
    for line in text.split("\n"):
        fields = line.rstrip("\r").split(":")
        if len(fields) >= 7 and fields[5] == at.native_home and fields[6]:
            return posixpath.basename(fields[6])
    return "bash"


def distro_profiles(at: Place) -> list[Any]:
    """The profiles of a WSL distro's shells the function goes in (magpie
    ``agyDistroProfiles``): bash's ``~/.bashrc`` (which a login bash's
    ``~/.profile`` reads on Debian and Ubuntu), zsh's ``~/.zshrc`` and fish's
    ``config.fish``, each where it is already, and the one of the login
    shell in the distro's ``/etc/passwd`` (bash when it says nothing) made
    where it isn't, as fish's is where ``~/.config/fish`` is. The distro's
    ``ZDOTDIR`` and ``XDG_CONFIG_HOME`` aren't read."""
    from .shellfn import Profile
    login = distro_login_shell(at)
    fish = at.join(".config", "fish", "config.fish")
    return [Profile("posix", at.join(".bashrc"), login == "bash"),
            Profile("posix", at.join(".zshrc"), login == "zsh"),
            Profile("fish", fish, login == "fish" or fish.parent.is_dir())]


#: The sed script that prints OpenProgram's settings file's model, for the
#: function in a distro, where no OpenProgram runs to read it: the model is a
#: line of its own as OpenProgram writes the file; one written on a single
#: line is found too, so long as nothing after it is named "model".
DISTRO_MODEL = r's|^.*"model"[[:space:]]*:[[:space:]]*"\(' + PREFIX.rstrip("/") + r'/[^"]*\)".*$|\1|p'


def distro_function(kind: str, key: str, gw: str) -> str:
    """The function agy in a distro's shell of ``kind`` (magpie
    ``agyDistroFunction``): while OpenProgram's file names one of its models,
    the agy on PATH started with the gateway at ``gw``, ``key``,
    ``--settings`` and ``--model`` (none when one is given), as ``openprogram
    agy run`` does here; plain with remote-control, and as it is otherwise."""
    from .shellfn import fish_quote, posix_quote
    settings = f'"$HOME/.gemini/antigravity-cli/{OVERRIDE}"'
    if kind == "fish":
        return ("function agy\n"
                f"    set -l m (sed -n {fish_quote(DISTRO_MODEL)} {settings} 2>/dev/null | head -n 1)\n"
                "    if test -z \"$m\"\n        command agy $argv\n        return\n    end\n"
                "    for a in $argv\n        switch $a\n            case 'remote-control' '--remote-control' "
                "'-remote-control' '--remote-control=*'\n                command agy $argv\n                return\n"
                "        end\n    end\n"
                "    for a in $argv\n        switch $a\n            case '--model' '--model=*' '-model' '-model=*'\n"
                "                set m ''\n        end\n    end\n"
                "    if test -n \"$m\"\n        set argv --model $m $argv\n    end\n"
                f"    set argv --settings {settings} $argv\n"
                f"    env GEMINI_API_KEY={fish_quote(key)} GOOGLE_GEMINI_BASE_URL={fish_quote(gw)} agy $argv\nend")
    return ("unalias agy 2>/dev/null || true\nagy() {\n"
            "  local m a\n"
            f"  m=$(sed -n {posix_quote(DISTRO_MODEL)} {settings} 2>/dev/null | head -n 1)\n"
            '  if [ -z "$m" ]; then command agy "$@"; return; fi\n'
            '  for a in "$@"; do case "$a" in remote-control|--remote-control|--remote-control=*|-remote-control) '
            'command agy "$@"; return;; esac; done\n'
            '  for a in "$@"; do case "$a" in --model|--model=*|-model|-model=*) m=;; esac; done\n'
            '  if [ -n "$m" ]; then set -- --model "$m" "$@"; fi\n'
            f'  set -- --settings {settings} "$@"\n'
            f'  GEMINI_API_KEY={posix_quote(key)} GOOGLE_GEMINI_BASE_URL={posix_quote(gw)} command agy "$@"\n}}')


def distro_shell(at: Place, on: bool, key: str, gw: str) -> list[str]:
    """Give the distro's shells the function agy, or take it out of them; the
    profiles that have it (as OpenProgram opens them)."""
    from . import shellfn
    if not on:
        shellfn.drop_shell_function_at(distro_profiles(at), "agy")
        return []
    return shellfn.shell_function_at(distro_profiles(at), "agy", lambda kind: distro_function(kind, key, gw))


def distro_launch(at: Place, key: str, gw: str, model: str) -> str:
    """The command that starts agy in the distro on the gateway at ``gw``, as
    a terminal open before the function was added takes it."""
    settings = at.native_home.rstrip("/") + "/.gemini/antigravity-cli/" + OVERRIDE
    return launch_command(gw, key, settings, model, False)


def distro_notice(at: Place, key: str, gw: str, model: str) -> str:
    """agy's notice in a distro: the profiles the function is in, as the distro names them."""
    from . import shellfn
    command = distro_launch(at, key, gw, model)
    held = shellfn.shell_function_in_at(distro_profiles(at), "agy")
    if held:
        profiles = ", ".join(at.native(p) for p in held)
        return tr(f"Type agy in a new terminal: OpenProgram added it to {profiles}, to start agy on "
                  f"OpenProgram's gateway and model (in a terminal open now: {command}).",
                  f"在新终端中输入 agy 即可：OpenProgram 已把它加到 {profiles}，让 agy 使用 OpenProgram 的网关和模型启动"
                  f"（在已打开的终端中请运行：{command}）。")
    return tr(f"agy takes OpenProgram's gateway and model only from how it is started — start it with {command}",
              f"agy 只在启动时接受 OpenProgram 的网关和模型，请用这条命令启动：{command}")


WSL_PREFIX = "agy@wsl:"


def agent_in(distro: Any, live: bool = True) -> Agent:
    """agy in a WSL distro (magpie ``agyIn`` at a distro's place): OpenProgram's
    settings file in the distro's ``~/.gemini/antigravity-cli``, and the
    function agy in the distro's shells, which starts it on the gateway as
    the distro reaches it (``wsl.Distro.base``). ``live`` False for a stopped
    distro's row, shown and never written, as opening its files would start
    it."""
    from .engine import AgentConfigError
    agent_id = WSL_PREFIX + distro.name
    place = Place(home=distro.local(distro.home), native_home=distro.home, passwd=distro.local("/etc/passwd"),
                  opens=lambda path: _opened(distro, path), spells=distro.native)
    # where ~/.gemini leads when it is a link there (magpie agyIn's at.open)
    folder = place.join(".gemini", "antigravity-cli")
    settings, over = folder / "settings.json", folder / OVERRIDE

    def gateway(at: Wiring) -> str:
        return distro.base(at.base("gemini"))

    def wiring_now() -> Wiring | None:
        from .. import stash
        from .engine import wiring
        try:
            values = dict((stash.entry(agent_id) or {}).get("values") or {})
        except stash.StashUnreadable:
            return None
        return wiring(made, values) if values.get("model") else None

    def wire(at: Wiring) -> list[Write]:
        if not live:
            raise AgentConfigError(f"WSL {distro.name} isn't running; start it to change its Antigravity CLI",
                                   zh=f"WSL {distro.name} 没有运行；请先启动它，再更改其中的 Antigravity CLI")
        distro.require_reach(".gemini", "antigravity-cli")
        from .wsl_rows import note
        note(at.record, distro)
        text = override_text(at.model, at.models, settings)
        return [Write(over, "file", content=text, listing=True, owns=(ROOT,))]

    def after(connected: bool, record: dict[str, Any]) -> None:
        if not live:
            return
        at = wiring_now() if connected else None
        if at is None:
            distro_shell(place, False, "", "")
            return
        distro_shell(place, True, at.key, gateway(at))
        distro.chmod(over)

    def notice() -> str:
        at = wiring_now()
        if at is None or not live:
            return ""
        return distro_notice(place, at.key, gateway(at), model_key(at.model))

    def check() -> str:
        at = wiring_now()
        return distro_check(place, gateway(at)) if at is not None and live else ""

    made = Agent(
        id=agent_id, name=f"Antigravity CLI · WSL {distro.name}", icon="antigravity", kind="cli",
        protocol="gemini", dir=lambda: folder, path=lambda: settings, key_of="agy",
        fields=[Field("model", "Model")], wire=wire, after=after, notice=notice, check=check,
        launch=lambda at: distro_launch(place, at.key, gateway(at), model_key(at.model)),
        detect=lambda: True, detect_only=True,
    )
    return made


def _opened(distro: Any, path: Path) -> Path:
    """``path`` in ``distro`` where it can be opened; as it is below a link
    the distro couldn't resolve (magpie ``place.open``)."""
    try:
        return distro.open(path)
    except ValueError:
        return path


def extra_agents() -> list[Agent]:
    """agy in each running WSL distro that has it (Windows only, magpie
    ``wslKinds``' agy)."""
    from .wsl_rows import rows
    return rows(WSL_PREFIX, ".gemini/antigravity-cli", "agy", agent_in)


def distro_check(at: Place, gw: str) -> str:
    """A distro's function names the gateway's address, which WSL may change
    on a restart (NAT): one that no longer names ``gw``, "" for none."""
    from . import shellfn
    for path in shellfn.shell_function_in_at(distro_profiles(at), "agy"):
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if f"GOOGLE_GEMINI_BASE_URL='{gw}'" not in text:
            return tr(f"Antigravity CLI's function agy in {at.native(path)} names OpenProgram at an address "
                      "it no longer has",
                      f"{at.native(path)} 中 Antigravity CLI 的 agy 函数使用的 OpenProgram 地址已失效")
    return ""


# The choices beside the model: the effort, fast tools (magpie agyEffortField, agyFastTools)

FAST_TOOLS = "fasttools"


def _effort_options() -> list[tuple[str, str]]:
    # offered only while agy is on OpenProgram's models
    if not _values().get("model"):
        return []
    from ..agent_effort import picked_efforts
    from ..conversion import enabled_model_refs
    return picked_efforts(enabled_model_refs())


def _fast_tools(on: bool) -> None:
    from .fasttools import NotOursError, is_on, remove, write
    from .shellfn import cli_program
    try:
        if on:
            write(Path.home(), cli_program())
        elif is_on(Path.home()):
            remove(Path.home())
    except (NotOursError, OSError, ValueError):
        pass  # a plugin of that name of someone else's stays theirs


def _fast_tools_on() -> bool:
    from ..kept_picks import kept
    return kept("agy").get(FAST_TOOLS) == "on"


def _apply_kept(picks: dict[str, str]) -> None:
    # fast tools set on the row, connected or not (magpie agyFastTools Set)
    _fast_tools(picks.get(FAST_TOOLS) == "on")
    _apply_accounts(picks)


def _apply_accounts(picks: dict[str, str]) -> None:
    """Only switch agy's sign-in and the account picked, as they are now."""
    from . import agy_accounts, agy_pick
    if picks.get(SWITCH_ONLY) == "on":
        agy_accounts.look()
    else:
        agy_pick.pick_done()  # a pick held for later can't be made any more
        agy_accounts.withdraw()
    _pick_account(picks.get(ACCOUNT) or "")


def _after(written: bool, record: dict[str, Any]) -> None:
    # the user's own setting: picked with a connect, left by a disconnect
    if written:
        _fast_tools(_fast_tools_on())
        from ..kept_picks import kept
        _apply_accounts(kept("agy"))


# agy's own Google sign-in, switched among its accounts (magpie SwitchOnly on
# agy-cli: agy_accounts.py, agy_pick.py, agy_signin.py)

SWITCH_ONLY = "switch_only"
ACCOUNT = "account"
#: The Account field's choice that adds an account with Google's sign-in.
ADD = "+add"
SWITCH_NOTE = ("Picking one of the Google accounts below signs agy, and the Antigravity app, which reads the same "
               "keyring entry, in to it. OpenProgram's gateway serves no request on these accounts: agy's requests "
               "on them go straight to Google.")
SWITCH_NOTE_ZH = ("选择下面的一个 Google 账号，会让 agy 和读取同一密钥环条目的 Antigravity 应用登录该账号。"
                  "OpenProgram 的网关不使用这些账号处理请求：agy 用它们发出的请求直接发往 Google。")

KEYCHAIN_NOTE = (" agy keeps its sign-in in macOS' keychain only, so OpenProgram reads it there as you turn this on "
                 "and as you pick an account, writes the account picked, and keeps the one it replaces; macOS may "
                 "ask you to allow it. Off, OpenProgram doesn't use the keychain.")
KEYCHAIN_NOTE_ZH = ("agy 的登录信息只保存在 macOS 钥匙串中，因此 OpenProgram 会在你开启此项和选择账号时读取它，写入所选账号，"
                    "并保留被替换的账号；macOS 可能会请你允许。关闭时，OpenProgram 不使用钥匙串。")


def _account_options() -> list[tuple[str, ...]]:
    """Antigravity CLI's Google accounts, with Only switch agy's sign-in on:
    the one agy's keyring holds, the ones OpenProgram keeps, and adding one
    (magpie ``MarkAgyOn``, the agy-cli rows and "Add another Google account")."""
    from . import agy_accounts, agy_pick, agy_signin
    if not agy_accounts.switch_only():
        return []
    unread = ""
    try:
        on, _ = agy_accounts.agy_on_held()
    except agy_accounts.KeyringError as exc:
        on, unread = "", said(exc)
    held = agy_pick.waiting()
    by_act = agy_accounts.by_act()
    out: list[tuple[str, ...]] = []
    listed = agy_accounts.accounts()
    for account in listed:
        if held is not None and held.to.lower() == account.email.lower():
            note = held.said()
        elif on and account.email.lower() == on.lower():
            note = (tr("agy and the Antigravity app were signed in to it when OpenProgram last used macOS' keychain; "
                       "turn Only Switch agy's Sign-in off and on to look again",
                       "OpenProgram 上次使用 macOS 钥匙串时，agy 和 Antigravity 应用登录的是这个账号；关闭再开启“只切换 agy 的登录”可重新查看") if by_act else
                    tr("agy and the Antigravity app are signed in to it", "agy 和 Antigravity 应用已登录这个账号"))
        elif unread:
            note = tr(f"agy's sign-in couldn't be read ({unread}), so who it is on is unknown",
                      f"无法读取 agy 的登录信息（{unread}），因此不知道它使用哪个账号")
        elif not account.home:
            note = tr("agy's own sign-in from before, which agy no longer holds: picking it needs it signed in "
                      "again",
                      "agy 之前自己的登录，agy 已不再保存：要选择它，需要重新登录")
        else:
            note = (tr("kept by OpenProgram: picking it signs agy in to it, and keeps the account agy is on now; "
                       "agy and the Antigravity app read it at start",
                       "由 OpenProgram 保存：选择它会让 agy 登录这个账号，并保留 agy 现在的账号；agy 和 Antigravity 应用在启动时读取")
                    + (tr("; agy's sign-in in macOS' keychain is read and written for it",
                          "；会在 macOS 钥匙串中读取和写入 agy 的登录信息") if by_act else ""))
        out.append((account.email, account.email, note))
    if on and not any(account.email.lower() == on.lower() for account in listed):
        out.insert(0, (on, on, tr("agy is signed in to it outside OpenProgram, which keeps no copy of it",
                                  "agy 在 OpenProgram 之外登录了这个账号，OpenProgram 没有保存它的副本")))
    out.append((ADD, tr("Add another Google account", "添加其他 Google 账号"),
                tr(f"Opens Google's sign-in in your browser, under Antigravity's own client. {agy_signin.RISK}",
                   f"以 Antigravity 自己的客户端身份，在浏览器中打开 Google 登录。{agy_signin.RISK_ZH}")))
    return out


def _switch_only_options() -> list[tuple[str, ...]]:
    note = tr(SWITCH_NOTE, SWITCH_NOTE_ZH)
    return [("on", tr("On", "开启"), note + (tr(KEYCHAIN_NOTE, KEYCHAIN_NOTE_ZH) if sys.platform == "darwin" else ""))]


def _read_back() -> dict[str, str]:
    """The account agy's keyring holds, as the Account field shows it (magpie ``AgyOn``)."""
    from . import agy_accounts
    try:
        on, _ = agy_accounts.agy_on_held()
    except agy_accounts.KeyringError:
        return {}
    return {ACCOUNT: on} if on else {}


def _pick_account(want: str) -> None:
    """Carry out the Account field's pick (magpie ``SwitchLoginHow``): add an
    account, or switch agy to the one picked, which something running may
    hold for later. The pick itself is not kept: agy's keyring says which
    account it is on."""
    if not want:
        return
    from . import agy_accounts, agy_pick, agy_signin
    from ..kept_picks import keep
    keep("agy", {ACCOUNT: ""})
    if want == ADD:
        agy_signin.start(open_browser=True)
        return
    if not agy_accounts.switch_only():
        return
    try:
        on, _ = agy_accounts.agy_on_held()
    except agy_accounts.KeyringError:
        on = ""
    if on and on.lower() == want.lower() and agy_pick.waiting() is None:
        return  # agy is on it: nothing to switch
    try:
        agy_pick.switch_how(want)
    except agy_accounts.SwitchRefused as exc:
        from .engine import AgentConfigError
        raise AgentConfigError(str(exc)) from exc


def _keep() -> None:
    # the plugin starts this OpenProgram, which may have moved (magpie fasttools.Keep)
    if _fast_tools_on():
        from .fasttools import keep
        from .shellfn import cli_program
        try:
            keep(Path.home(), cli_program())
        except (OSError, ValueError):
            pass


def agent() -> Agent:
    return Agent(
        id="agy", name="Antigravity CLI", icon="antigravity", aliases=("antigravity-cli",), kind="cli",
        protocol="gemini", bin="agy", dir=home, path=config_path,
        fields=[Field("model", "Model"),
                # the model agy's subagents and swarm workers, which name only agy's own
                # Gemini models, go to (gateway/agy_subagent.py)
                Field("subagent", "Subagents", quiet=True),
                Field("effort", "Effort", quiet=True, options=_effort_options, kept=True),
                Field(FAST_TOOLS, "Fast Tools", quiet=True, options=lambda: [("on", "On")], kept=True),
                # magpie's "Only switch agy's sign-in" and agy-cli's accounts:
                # agy's own Google sign-in, switched in its keyring
                Field(SWITCH_ONLY, "Only Switch agy's Sign-in", quiet=True, options=_switch_only_options, kept=True,
                      keychain=True),
                Field(ACCOUNT, "Google Account", quiet=True, options=_account_options, kept=True)],
        named_key=True, wire=_wire, unwire=_unwire, launch=_launch, notice=_notice, on_route=_on_route,
        after=_after, keep=_keep, apply_kept=_apply_kept, check=_check, read_back=_read_back,
        # the row's "on OpenProgram through the Antigravity app", once the
        # Agent says it (magpie Agent.ThroughApp)
        through_app=through_said,
    )
