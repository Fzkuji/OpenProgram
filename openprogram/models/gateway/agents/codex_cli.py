"""Independent terminal model configuration on the original native Codex login and history."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

from openprogram.host._platform.language import tr
from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE, make_staging_directory, remove_tree
from . import codex, shellfn
from .base import Agent, Field, Wiring, Write, find_tool

_lock = threading.RLock()


def installed() -> bool:
    return bool(find_tool("codex") or (codex.home() / "packages" / "standalone").is_dir())


def home() -> Path:
    return codex.home() / "openprogram-cli"


def config_path() -> Path:
    return home() / "config.toml"


def _seed() -> None:
    """Capture model settings before desktop wiring; credentials and history stay native."""
    from .. import edit, stash
    from .engine import AgentConfigError, _ours
    folder = home()
    if folder.is_symlink() or (folder.exists() and not (folder / ".openprogram-cli").is_file()):
        raise AgentConfigError(f"Codex CLI could not use {folder}: the path is already in use",
                               zh=f"Codex CLI 无法使用 {folder}：该路径已被占用")
    source = codex.config_path()
    record = stash.entry("codex") or {}
    if folder.exists() and (record or stash.entry("codex_cli")):
        return
    native = codex._doc(source)
    kept = (record.get("files") or {}).get(str(source)) or {}
    settings = {}
    for key in ("model", "model_provider", "model_catalog_json", "openai_base_url", "chatgpt_base_url"):
        value = native.get(key)
        written = (kept.get("wrote") or {}).get(key)
        if written and _ours(written, key in native, value):
            value = ((kept.get("originals") or {}).get(key) or {}).get("value")
        if isinstance(value, str):
            settings[key] = value
    content = edit.edit("toml", "", sets=settings, where=str(source)).encode()
    if folder.exists():
        edit.write_bytes_atomic(config_path(), content, keep_mode=False)
        return
    folder.parent.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    stage = make_staging_directory(folder.parent, ".openprogram-cli-")
    try:
        edit.write_bytes_atomic(stage / "config.toml", content)
        (stage / ".openprogram-cli").touch(mode=0o600)
        try:
            stage.rename(folder)
        except OSError:
            if not (folder / ".openprogram-cli").is_file():
                raise
    finally:
        remove_tree(stage, ignore_errors=True)


def _program() -> list[str]:
    """What starts Codex on the terminal's own settings, before the user's arguments."""
    return [shellfn.console_python(), "-I", str(Path(__file__).with_name("codex_cli_launch.py")), str(codex.home())]


def started_by() -> list[str]:
    """What a command line given to the user runs in place of ``codex`` on
    Windows while OpenProgram's settings are active: the function ``codex`` is
    PowerShell's alone, and only where a profile runs. Empty elsewhere."""
    if sys.platform != "win32" or not (home() / ".active").is_file():
        return []
    return _program()


def _missing_from() -> list[str]:
    """The shells in which typing ``codex`` doesn't run the function."""
    if sys.platform == "win32":
        return shellfn.powershells_without("codex")
    return [] if shellfn.shell_function_in("codex") else ["a terminal"]


def without_function() -> str:
    """How to start Codex on the terminal's own settings where the profile of
    a shell lacks the function ``codex`` (:func:`_missing_from`); "" where none does.

    Windows PowerShell runs no profile under its default execution policy
    (Restricted), so there is none to put the function in, while PowerShell 7
    beside it, RemoteSigned by default, may have it.
    """
    if not _missing_from():
        return ""
    if sys.platform == "win32":
        return "& " + " ".join(map(shellfn.ps_quote, _program()))
    return " ".join(map(shellfn.posix_quote, _program()))


def start_notice(settings: str, aim: str) -> str:
    """What to know while typing ``codex`` doesn't start it on the terminal's
    settings: ``settings`` is what it uses instead, ``aim`` what the command
    is for."""
    command = without_function()
    if not command:
        return ""
    windows = sys.platform == "win32"
    if windows and shellfn.shell_function_in("codex"):
        there = tr(" and ", " 和 ").join(_missing_from())
        return tr(f"OpenProgram's codex function is not in the profile of {there} (the execution policy may forbid "
                  f"running one), so typing codex there uses {settings}. {aim}, in {there} run {command}",
                  f"{there} 的配置文件中没有 OpenProgram 的 codex 函数（执行策略可能禁止运行配置文件），因此在那里输入 codex 会使用{settings}。"
                  f"{aim}，请在 {there} 中运行 {command}")
    why = tr(" (PowerShell's execution policy may forbid running one)", "（PowerShell 的执行策略可能禁止运行配置文件）") if windows else ""
    return tr(f"OpenProgram's codex function is in no shell profile{why}, so typing codex uses {settings}. "
              f"{aim}, in {'PowerShell' if windows else 'a terminal'} run {command}",
              f"没有一个 Shell 配置文件包含 OpenProgram 的 codex 函数{why}，因此输入 codex 会使用{settings}。"
              f"{aim}，请在{' PowerShell ' if windows else '终端'}中运行 {command}")


def _start_notice() -> str:
    from .. import stash
    plain = tr("the Codex app's settings", "Codex 应用的设置") if stash.entry("codex") else tr("Codex's own settings", "Codex 自己的设置")
    return start_notice(plain, tr("For the settings chosen here", "要使用这里选择的设置"))


def restore_function() -> None:
    """Put the function in a profile that can run by now, where none could
    when this OpenProgram connected Codex (PowerShell's execution policy was
    changed since), or that PowerShell reads in place of the one it is in
    (the Documents folder is elsewhere). A function the user took out stays out."""
    from .engine import owned
    with _lock:
        if not (_waiting().is_file() and shellfn.home_profiles() or shellfn.shell_function_unread("codex")):
            return
        if not (owned("codex") or owned("codex_cli")):
            return
        if shellfn.shell_function("codex", _function):
            _waiting().unlink(missing_ok=True)


def _waiting() -> Path:
    """There while the function waits for a profile that can run."""
    return home() / ".no-profile"


def _function(kind: str, _cli: list[str]) -> str:
    program = _program()
    quote = {"fish": shellfn.fish_quote, "powershell": shellfn.ps_literal}.get(kind, shellfn.posix_quote)
    words = " ".join(map(quote, program))
    launcher = quote(program[2])
    if kind == "fish":
        return (f"function codex\n    if test -f {launcher}; and test -x {quote(program[0])}\n"
                f"        {words} $argv\n    else\n        command codex $argv\n    end\nend")
    if kind == "powershell":
        return (f"function codex {{\n    if ((Test-Path -LiteralPath {launcher}) -and "
                f"(Test-Path -LiteralPath {quote(program[0])})) {{ & {words} @args; return }}\n"
                "    $real = Get-Command codex -CommandType ExternalScript,Application -ErrorAction Stop | Select-Object -First 1\n"
                "    & $real @args\n}")
    return ("unalias codex 2>/dev/null || true\ncodex() {\n"
            f'  if [ -f {launcher} ] && [ -x {quote(program[0])} ]; then {words} "$@"; '
            'else command codex "$@"; fi\n}')


def _markers() -> bool:
    from .. import stash
    enabled = False
    for client, filename in (("codex", ".app-connected"), ("codex_cli", ".cli-connected")):
        marker = home() / filename
        if stash.entry(client):
            marker.touch(mode=0o600)
            enabled = True
        else:
            marker.unlink(missing_ok=True)
    return enabled


def prepare_split(at: Wiring) -> None:
    # Seed from the native file before an App write can alter it. Activation
    # of a new connection waits for the engine to commit the planned files.
    with _lock:
        _seed()
        if at.previous:
            ensure_split()


def ensure_split() -> None:
    from .engine import AgentConfigError
    with _lock:
        _seed()
        # Without a shell that runs a profile there is nowhere to put the
        # function, and the settings stand without it (:func:`without_function`).
        if shellfn.shell_function("codex", _function):
            _waiting().unlink(missing_ok=True)
        elif shellfn.home_profiles():
            raise AgentConfigError("Could not configure Codex CLI in a supported terminal shell profile",
                                   zh="无法在支持的终端 Shell 配置文件中配置 Codex CLI")
        else:
            _waiting().touch(mode=0o600)
        _markers()
        (home() / ".active").touch(mode=0o600)


def release_if_unused() -> None:
    with _lock:
        if not home().is_dir():
            return
        if not _markers():
            (home() / ".active").unlink(missing_ok=True)
            _waiting().unlink(missing_ok=True)
            shellfn.drop_shell_function("codex")


def _wire(at: Wiring) -> list[Write]:
    from ..codex.app import catalog_path, catalog_text
    prepare_split(at)
    path = config_path()
    sets = {"model_provider": codex.PROVIDER_ID, "model": at.model,
            **codex._table(at.base("openai-responses"), at.key, account=False)}
    catalog = catalog_text(at.model, list(at.options.get("codex_versions") or []), at.models)
    writes = []
    if catalog is not None:
        target = catalog_path(home())
        sets["model_catalog_json"] = str(target)
        writes.append(Write(target, "file", content=catalog, listing=True))
    deletes = []
    owns = codex._own_mcp(at, path, sets, deletes)
    return [Write(path, "toml", sets=sets, deletes=deletes, owns=owns), *writes]


def _restore_threads(native: Path) -> None:
    from .. import stash
    from ..codex.app import threads_later
    from openprogram.state.store.session.external_import import codex_threads
    if stash.entry("codex_cli"):
        return
    provider = "openprogram_cli"
    old, known = codex_threads.threads_by(native, provider)
    if not known or not old:
        return
    original = codex._doc(config_path()).get("model_provider") or "openai"
    locked = codex_threads.locked_ids(native)
    closed = [key for key in old if key.lower() not in locked]
    codex_threads.move_provider(native, original, from_provider=provider, thread_ids=closed, force=True)
    if len(closed) != len(old):
        threads_later(native, provider, again=_restore_threads)


def _on_route(_folder: Path, connected: bool, _record: dict) -> None:
    if connected:
        ensure_split()
    else:
        _restore_threads(codex.home())
        release_if_unused()


def agent() -> Agent:
    return Agent(id="codex_cli", name="Codex CLI", icon="openai", aliases=("codex-cli",),
                 kind="cli", protocol="openai-responses", bin="codex", path=config_path,
                 fields=[Field("model", "Model")], wire=_wire, on_route=_on_route, start_notice=_start_notice,
                 detect=installed, detect_only=True)
