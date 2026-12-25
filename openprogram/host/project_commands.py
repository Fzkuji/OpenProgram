"""The commands one repeats in a project, and the one that prepares a new worktree of it.

:func:`offered` reads the project's own files and says which commands start,
test, build and check it; :func:`offered_preparation` says what installs its
packages, or what another agent's setup file runs in a new worktree; in a
folder opened for the first time such a file counts once the person agreed to
it (``state.store.project.folder_trust``). Nothing of it runs by itself. A person adds commands of their own, hides offered ones
and may let the preparation run in every new worktree
(``state.store.project.command_settings``); what is kept then is the text of
the command, so a file changed later does not change what runs.

:func:`run` starts a command as a managed process
(``openprogram.host.processes``) of the conversation: its output, its end and
stopping it are those of every other program. The record carries a
``project_command`` field with the name and the folder. :func:`listed` says
how the last run of each command in a folder stands, whichever conversation
started it. A command that serves a web page is a preview
(``openprogram.host.web_preview``), so the two never run beside each other.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from openprogram.host._platform.language import explained
from openprogram.host import web_preview
from openprogram.host.web_preview import NotStarted
from openprogram.state.store.project import command_settings

_log = logging.getLogger(__name__)

TOPIC = command_settings.TOPIC
#: The name the preparation has among the runs of a folder; no command of a person is called so.
PREPARE = "@prepare"
KINDS = ("start", "test", "build", "check", "other")
MAX_OFFERED = 24
#: What the question to the agent holds of the output.
QUESTION_OUTPUT = 6000
_KINDS_BY_NAME = (
    ("start", re.compile(r"(?:start|dev|develop|serve|run|watch|preview|up)(?:[:_-].*)?", re.I)),
    ("test", re.compile(r"(?:tests?|e2e|spec|unit|coverage)(?:[:_-].*)?", re.I)),
    ("build", re.compile(r"(?:build|compile|bundle|dist|package)(?:[:_-].*)?", re.I)),
    ("check", re.compile(r"(?:lint|check|typecheck|type-check|types|tsc|format|fmt|fix)(?:[:_-].*)?", re.I)),
)


@dataclass(frozen=True)
class Command:
    """One command of a project."""

    name: str
    #: One of :data:`KINDS`.
    kind: str
    command: str
    #: The absolute folder it starts in.
    folder: str
    #: The file that says so, or ``""`` for a command of the person.
    source: str = ""

    def public(self, root: Path) -> dict[str, Any]:
        """The command for a client; ``below`` is its folder below the project's, ``""`` for the project's own."""
        below = os.path.relpath(self.folder, root).replace(os.sep, "/")
        return {**asdict(self), "own": not self.source, "below": "" if below == "." else below}


@dataclass(frozen=True)
class Preparation:
    """What makes a fresh copy of the project usable."""

    command: str
    #: The files that say so.
    source: str
    #: Something the command makes is missing in this folder.
    missing: bool


def kind_of(name: str, command: str = "") -> str:
    """What a command is for, by its name, else by what it runs."""
    for text in (name, command.split(" ")[-1] if command else ""):
        for kind, pattern in _KINDS_BY_NAME:
            if text and pattern.fullmatch(text.strip()):
                return kind
    return "other"


# what the project's files offer


def _have(program: str) -> bool:
    return shutil.which(program) is not None


def _scripts(folder: Path, root: Path) -> list[tuple[str, str, str]]:
    package = web_preview._read_json(folder / "package.json")
    scripts = package.get("scripts") if isinstance(package, dict) else None
    if not isinstance(scripts, dict):
        return []
    program = web_preview._program(web_preview._package_manager(folder, root))
    return [(name, f"{program} run {name}", "package.json") for name, text in scripts.items()
            if isinstance(text, str) and text.strip() and re.fullmatch(r"[\w:.-]+", name) and kind_of(name) != "other"]


def _targets(folder: Path) -> list[tuple[str, str, str]]:
    """The targets of a Makefile and the recipes of a justfile that have one of the usual names."""
    found = []
    for file, program, pattern in (
        ("Makefile", "make", r"^([A-Za-z][\w.-]*)\s*:(?!=)"), ("makefile", "make", r"^([A-Za-z][\w.-]*)\s*:(?!=)"),
        ("justfile", "just", r"^@?([A-Za-z][\w-]*)\s*:(?!=)"), ("Justfile", "just", r"^@?([A-Za-z][\w-]*)\s*:(?!=)"),
    ):
        text = web_preview._read_text(folder / file)
        if text and _have(program) and not any(row[1].startswith(program + " ") for row in found):
            found += [(name, f"{program} {name}", file) for name in dict.fromkeys(re.findall(pattern, text, re.M))
                      if kind_of(name) != "other"]
    return found


def _by_language(folder: Path, root: Path) -> list[tuple[str, str, str]]:
    """What the usual tools of a language run, where the project has their files."""
    found: list[tuple[str, str, str]] = []
    pyproject = web_preview._read_text(folder / "pyproject.toml")
    tests = "pytest.ini" if (folder / "pytest.ini").is_file() else next(
        (file for file, section in (("pyproject.toml", "[tool.pytest"), ("tox.ini", "[pytest]"), ("setup.cfg", "[tool:pytest]"))
         if section in web_preview._read_text(folder / file)), "")
    if not tests and (pyproject or (folder / "setup.py").is_file() or (folder / "requirements.txt").is_file()):
        tests = "tests" if any((folder / "tests").glob("test_*.py")) else ""
    if tests:
        if (folder / "uv.lock").is_file() and _have("uv"):
            words = ["uv", "run", "pytest"]
        else:
            words = [web_preview._python(folder, root), "-m", "pytest"]
        found.append(("test", web_preview._line(words), tests))
    if (folder / "Cargo.toml").is_file() and _have("cargo"):
        if (folder / "src" / "main.rs").is_file():
            found.append(("run", "cargo run", "Cargo.toml"))
        found += [("test", "cargo test", "Cargo.toml"), ("build", "cargo build", "Cargo.toml")]
    if (folder / "go.mod").is_file() and _have("go"):
        if (folder / "main.go").is_file():
            found.append(("run", "go run .", "go.mod"))
        found += [("test", "go test ./...", "go.mod"), ("build", "go build ./...", "go.mod")]
    if (folder / "pom.xml").is_file() and _have("mvn"):
        found += [("test", "mvn test", "pom.xml"), ("build", "mvn package", "pom.xml")]
    wrapper = "gradlew.bat" if os.name == "nt" else "gradlew"
    if (folder / wrapper).is_file():
        run = web_preview._line([str(Path(".") / wrapper) if os.name == "nt" else "./gradlew"])
        found += [("test", f"{run} test", wrapper), ("build", f"{run} build", wrapper)]
    solution = next((item.name for pattern in ("*.sln", "*.slnx", "*.csproj") for item in folder.glob(pattern)), "")
    if solution and _have("dotnet"):
        found += [("test", "dotnet test", solution), ("build", "dotnet build", solution)]
    if (folder / "Package.swift").is_file() and _have("swift"):
        found += [("test", "swift test", "Package.swift"), ("build", "swift build", "Package.swift")]
    return found


def _is_project(root: Path) -> bool:
    return root != Path.home() and root.parent != root and root.is_dir()


def offered(folder: str | os.PathLike) -> list[Command]:
    """The commands the files of ``folder`` offer, those to start it first.

    Reads the folder itself; the packages one level below it (two below
    ``apps`` and ``packages``) only when it has no command of its own.
    """
    root = Path(os.path.abspath(folder))
    if not _is_project(root):
        return []

    def of(place: Path, label: str) -> list[Command]:
        rows = _scripts(place, root) + _targets(place) + _by_language(place, root)
        names: set[str] = set()
        found = []
        for name, command, source in rows:
            # The project's own script of that name comes before what a tool runs by default.
            if name not in names:
                names.add(name)
                found.append(Command(f"{label}: {name}" if label else name, kind_of(name), command, str(place), source))
        return found

    found = of(root, "")
    if not found:
        below = web_preview._folders(root)
        below += [item for name in web_preview._WORKSPACES for item in web_preview._folders(root / name)]
        for place in below:
            found += of(place, place.relative_to(root).as_posix())
            if len(found) >= MAX_OFFERED:
                break
    return sorted(found, key=lambda item: KINDS.index(item.kind))[:MAX_OFFERED]


def _first_text(value: Any) -> str:
    """The command in ``value``: a text, or a list of commands to run one after the other."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list) and value and all(isinstance(item, str) and item.strip() for item in value):
        return _in_turn(item.strip() for item in value)
    return ""


def _in_turn(commands: Iterable[str]) -> str:
    line = ""
    for command in commands:
        line = web_preview._in_turn(line, command) if line else command
    return line


def _setup_files(root: Path) -> tuple[str, str]:
    """``(command, file)`` of the setup another agent runs in a new worktree of this project, from the files
    the person agreed to."""
    from openprogram.state.store.project.folder_trust import allows

    system = {"nt": "windows"}.get(os.name, "unix")
    # Their one command for every system is written for a POSIX shell.
    posix = not web_preview._shell_is_powershell()
    listed = web_preview._read_json(root / ".cursor" / "worktrees.json")
    if isinstance(listed, dict) and allows(root / ".cursor" / "worktrees.json"):
        for key in (f"setup-worktree-{system}", *(("setup-worktree",) if posix else ())):
            if command := _first_text(listed.get(key)):
                return command, ".cursor/worktrees.json"
    conductor = web_preview._read_json(root / "conductor.json")
    scripts = conductor.get("scripts") if isinstance(conductor, dict) else None
    if posix and isinstance(scripts, dict) and (command := _first_text(scripts.get("setup"))) \
            and allows(root / "conductor.json"):
        return command, "conductor.json"
    try:
        environments = sorted((root / ".codex" / "environments").glob("*.toml"))[:8]
    except OSError:
        environments = []
    for path in environments:
        import tomllib

        try:
            setup = tomllib.loads(web_preview._read_text(path)).get("setup")
        except ValueError:
            continue
        own = {"win32": "win32", "darwin": "darwin"}.get(_platform(), "linux")
        if isinstance(setup, dict):
            special = setup.get(own)
            command = _first_text(special.get("script")) if isinstance(special, dict) else ""
            if (command := command or (_first_text(setup.get("script")) if posix else "")) and allows(path):
                return command, f".codex/environments/{path.name}"
    return "", ""


def _platform() -> str:
    import sys

    return sys.platform


def _node_install(folder: Path) -> tuple[str, str] | None:
    package = web_preview._read_json(folder / "package.json")
    if not isinstance(package, dict) or not any(package.get(key) for key in ("dependencies", "devDependencies", "workspaces")):
        return None
    manager = web_preview._package_manager(folder, folder)
    if not _have(manager):
        return None
    lock = next((name for name in ("pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb", "package-lock.json")
                 if (folder / name).is_file()), "")
    words = {"npm": "ci" if lock == "package-lock.json" else "install", "pnpm": "install --frozen-lockfile",
             "yarn": "install --immutable" if (folder / ".yarnrc.yml").is_file() else "install --frozen-lockfile",
             "bun": "install --frozen-lockfile"}[manager]
    return f"{web_preview._program(manager)} {words if lock else 'install'}", lock or "package.json"


def _python_install(folder: Path) -> tuple[str, str] | None:
    for lock, program, command in (("uv.lock", "uv", "uv sync"), ("poetry.lock", "poetry", "poetry install"),
                                   ("Pipfile.lock", "pipenv", "pipenv sync --dev"), ("pdm.lock", "pdm", "pdm sync")):
        if (folder / lock).is_file():
            return (command, lock) if _have(program) else None
    if not (folder / "requirements.txt").is_file():
        return None
    inside = str(Path(".venv") / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    if _have("uv"):
        return _in_turn(("uv venv .venv", web_preview._line(["uv", "pip", "install", "--python", inside, "-r",
                                                            "requirements.txt"]))), "requirements.txt"
    python = next((name for name in (("python", "python3") if os.name == "nt" else ("python3", "python"))
                   if (at := shutil.which(name)) and not web_preview._only_offers_the_store(Path(at))), "")
    if not python:
        return None
    return _in_turn((f"{python} -m venv .venv", web_preview._line([inside, "-m", "pip", "install", "-r",
                                                                  "requirements.txt"]))), "requirements.txt"


def offered_preparation(folder: str | os.PathLike) -> Preparation | None:
    """What installs the packages of the project in ``folder``, or ``None`` when its files name nothing.

    The setup another agent has for new worktrees comes first, then the lock
    files and lists of packages, with submodules before them.
    """
    root = Path(os.path.abspath(folder))
    if not _is_project(root):
        return None
    command, source = _setup_files(root)
    if command:
        return Preparation(command, source, not any((root / name).exists() for name in ("node_modules", ".venv")))
    steps: list[tuple[str, str]] = []
    missing = False
    if (root / ".gitmodules").is_file():
        steps.append(("git submodule update --init --recursive", ".gitmodules"))
        for path in re.findall(r"^\s*path\s*=\s*(.+?)\s*$", web_preview._read_text(root / ".gitmodules"), re.M):
            place = root / path
            missing = missing or not place.is_dir() or not any(place.iterdir())
    if node := _node_install(root):
        steps.append(node)
        missing = missing or not any((root / name).exists() for name in ("node_modules", ".pnp.cjs"))
    if python := _python_install(root):
        steps.append(python)
        missing = missing or not any((root / name).exists() for name in (".venv", "venv"))
    for file, program, install, made in (("composer.lock", "composer", "composer install", "vendor"),
                                         ("Gemfile.lock", "bundle", "bundle install", ""),
                                         ("mix.lock", "mix", "mix deps.get", "deps")):
        if (root / file).is_file() and _have(program):
            steps.append((install, file))
            missing = missing or bool(made and not (root / made).exists())
    if not steps:
        return None
    return Preparation(_in_turn(step for step, _file in steps), ", ".join(file for _step, file in steps), missing)


# the commands of a folder


def commands(folder: str | os.PathLike) -> list[Command]:
    """The person's own commands, then the offered ones they did not hide or replace."""
    root = Path(os.path.abspath(folder))
    kept = command_settings.get(root)
    own = [Command(item["name"], kind_of(item["name"], item["command"]), item["command"],
                   str(root / item["folder"]) if item.get("folder") else str(root))
           for item in kept["buttons"] if item.get("name") and item.get("command")]
    left_out = {*kept["hidden"], *(item.name for item in own)}
    return [*own, *(item for item in offered(root) if item.name not in left_out)]


def _is_worktree(folder: Path) -> bool:
    from openprogram.state.store.project.folder_trust import main_place

    here = folder.resolve()
    return os.path.normcase(str(main_place(here))) != os.path.normcase(str(here))


def _state(store, name: str, row: dict[str, str]) -> dict[str, Any] | None:
    """How the run in ``row`` stands; ``None`` once its record is gone, a day after it ended."""
    from openprogram.host.processes.store import LIVE

    record = store.get(row["id"])
    if record is None:
        return None
    status = "running" if record["status"] in LIVE else "stopped" if record["status"] == "stopped" else \
        "unknown" if record["status"] == "unknown" else "passed" if record.get("exit_code") == 0 else "failed"
    return {"id": record["id"], "session_id": record["session_id"], "name": name, "status": status,
            "command": record["command"], "exit_code": record.get("exit_code"), "started_at": record["started_at"],
            "ended_at": record.get("ended_at"), "last_line": record.get("last_line") or "",
            "page": (record.get("preview") or {}).get("url") or ""}


def listed(folder: str | os.PathLike) -> dict[str, Any]:
    """The commands of ``folder``, how each one's last run stands, and what prepares the folder.

    ``prepare`` is ``None`` when nothing is set and nothing is offered. Its
    ``due`` says that this folder has not been prepared: the installed packages
    are missing, or a command was set and it never ran in this worktree.
    """
    root = Path(os.path.abspath(folder))
    kept = command_settings.get(root)
    last = command_settings.runs(root)
    states: dict[str, dict[str, Any] | None] = {}
    if last:
        from openprogram.host.processes import ProcessStore

        with ProcessStore().held() as store:
            states = {name: _state(store, name, row) for name, row in last.items()}
    rows = [{**item.public(root), "run": states.get(item.name)} for item in commands(root)]
    offer = offered_preparation(root)
    worktree = _is_worktree(root)
    command = kept["prepare"] if kept["prepare"] is not None else offer.command if offer else ""
    prepare = None
    if offer is not None or kept["prepare"]:
        missing = offer.missing if offer is not None else worktree and PREPARE not in last
        state = states.get(PREPARE)
        prepare = {"command": command, "own": kept["prepare"] is not None, "for_new": kept["prepare_new"],
                   "offer": offer.command if offer else "", "source": offer.source if offer else "",
                   "due": bool(command) and (missing or bool(state and state["status"] == "failed"))
                   and (state is None or state["status"] != "running"), "run": state}
    return {"folder": str(root), "worktree": worktree, "commands": rows, "prepare": prepare,
            "hidden": [item.name for item in offered(root) if item.name in kept["hidden"]]}


def set_preparation(folder: str | os.PathLike, **changes: Any) -> None:
    """Change ``prepare`` or ``prepare_new``, as ``command_settings.set_folder`` keeps them.

    What runs by itself in new worktrees is always a text the person has seen, never what a file says by then:
    switched on, and when ``prepare`` goes back to the offer (``None``), the command offered now is kept.
    """
    kept = command_settings.get(folder)
    on = changes.get("prepare_new", kept["prepare_new"]) is True
    command = changes.get("prepare", kept["prepare"])
    if on and command is None:
        offer = offered_preparation(folder)
        command = changes["prepare"] = offer.command if offer else None
    if on and not (isinstance(command, str) and command.strip()):
        if changes.get("prepare_new") is True:
            raise explained(ValueError("nothing prepares this project: no command is set, and its files name none; set one first"),
                            "没有准备这个项目的命令：没有设置命令，项目文件中也没有；请先设置一条")
        changes["prepare_new"] = False
    command_settings.set_folder(folder, **changes)


# running

#: From the look for a run that goes on to the record of the new one: two clicks start one process.
_starting = threading.Lock()


def _launch(root: Path, name: str, command: str, folder: str, *, title: str, env: dict[str, str]) -> dict[str, Any]:
    from openprogram.host.machines import get_active_backend
    from openprogram.host.processes import ProcessStore, current_owner, start

    if get_active_backend().backend_id != "local":
        raise NotStarted("The commands of a project run on this computer, and this conversation's commands run on "
                         "another machine.", "other_machine",
                         zh="项目的命令在本机运行，而这个对话的命令在另一台机器上运行。")
    if not os.path.isdir(folder):
        raise NotStarted(f"The folder {folder} does not exist.", "folder_missing", folder, zh=f"文件夹 {folder} 不存在。")
    session_id, _execution, _call = current_owner()
    with _starting:
        store = ProcessStore()
        row = command_settings.runs(root).get(name)
        state = _state(store, name, row) if row else None
        if state is not None and state["status"] == "running":
            return state
        try:
            record = start(command, folder, store=store, env={"PYTHONUNBUFFERED": "1", **env})
        except (OSError, ValueError, RuntimeError) as exc:
            raise NotStarted(f"The command could not be started: {exc}", "command_failed", str(exc),
                             zh=f"无法启动命令：{getattr(exc, 'zh', '') or exc}") from exc
        # The person sees its end where they started it; no turn is started for it.
        store.update(record["id"], background=True, reported=True, title=title[:120],
                     project_command={"name": name, "folder": str(root)})
        command_settings.ran(root, name, record["id"], session_id)
        found = _state(store, name, {"id": record["id"]})
    assert found is not None
    return found


def run(folder: str | os.PathLike, name: str, *, install: bool = False) -> dict[str, Any]:
    """Run the command ``name`` of ``folder`` for the conversation of this context, without waiting for its end.

    One that already runs in this folder is returned as it is. ``install``
    installs missing packages first, for a command that serves a web page.
    """
    root = Path(os.path.abspath(folder))
    if name == PREPARE:
        return prepare(root)
    found = next((item for item in commands(root) if item.name == name), None)
    if found is None:
        raise NotStarted(f"The project has no command called {name}.", "not_found", name, zh=f"项目没有名为 {name} 的命令。")
    page = next((item for item in web_preview.detect(root)
                 if item.command == found.command and os.path.normcase(item.folder) == os.path.normcase(found.folder)),
                None) if found.kind == "start" else None
    if page is None:
        return _launch(root, name, found.command, found.folder, title=name, env={})
    from openprogram.host.processes import ProcessStore

    preview = web_preview.start(page, report_exit=False, install=install)
    store = ProcessStore()
    store.update(preview["id"], project_command={"name": name, "folder": str(root)})
    command_settings.ran(root, name, preview["id"], str(preview["session_id"]))
    state = _state(store, name, {"id": preview["id"]})
    assert state is not None
    return state


def prepare(folder: str | os.PathLike, command: str | None = None) -> dict[str, Any]:
    """Run what prepares ``folder``: ``command``, else the one set for the project, else the offered one."""
    root = Path(os.path.abspath(folder))
    if command is None:
        kept = command_settings.get(root)["prepare"]
        offer = offered_preparation(root) if kept is None else None
        command = kept or (offer.command if offer else "")
    if not command:
        raise NotStarted("Nothing prepares this project: no command is set, and its files name none.", "not_found", PREPARE,
                         zh="没有准备这个项目的命令：没有设置命令，项目文件中也没有。")
    return _launch(root, PREPARE, command, str(root), title="Prepare the folder", env=_source_folder(root))


def _source_folder(root: Path) -> dict[str, str]:
    """Where a preparation finds the main checkout, for files Git does not hold; also under the names the
    setup files of other agents use."""
    from openprogram.state.store.project.folder_trust import main_place

    source = str(main_place(root.resolve()))
    return {"OPENPROGRAM_SOURCE_FOLDER": source, "ROOT_WORKTREE_PATH": source, "CONDUCTOR_ROOT_PATH": source,
            "CODEX_SOURCE_TREE_PATH": source, "CODEX_WORKTREE_PATH": str(root)}


def folder_owner(folder: str | os.PathLike) -> str:
    """Who owns the processes that are started for a folder outside a conversation."""
    return f"folder-{hashlib.sha256(os.path.normcase(os.path.abspath(folder)).encode()).hexdigest()[:16]}"


def folder_in_worktree(worktree: str | os.PathLike, source_repo: str | os.PathLike,
                       project: str | os.PathLike | None) -> str:
    """The project's folder in ``worktree``: the same place below it as in ``source_repo``, also when that is a
    worktree of the project's repository itself."""
    from openprogram.state.store.project.folder_trust import main_place

    if project:
        try:
            place = Path(worktree) / main_place(Path(project).resolve()).relative_to(main_place(Path(source_repo).resolve()))
        except (OSError, ValueError):
            return str(worktree)
        if place.is_dir():
            return str(place)
    return str(worktree)


def prepare_new(folder: str | os.PathLike) -> dict[str, Any] | None:
    """A worktree was just made: run the project's command for new worktrees there, when the person wants that.

    ``None`` when they do not. The worktree is usable whatever becomes of it:
    a command that could not be started is told as ``{"status": "failed", "error"}``.
    """
    try:
        kept = command_settings.get(folder)
        return prepare(folder, kept["prepare"]) if kept["prepare_new"] and kept["prepare"] else None
    except (NotStarted, OSError, RuntimeError) as exc:
        _log.warning("the new worktree %s is not prepared: %s", folder, exc)
        return {"status": "failed", "name": PREPARE, "error": str(exc)}


def note_about(state: dict[str, Any] | None, folder: str | os.PathLike) -> str:
    """One line for the agent about a worktree that was just made, or ``""``."""
    if state is None:
        offer = offered_preparation(folder)
        if offer is None or not offer.missing or command_settings.get(folder)["prepare"] == "":
            return ""
        return (f"The project's packages are not installed in this worktree. If you need them, `{offer.command}` "
                f"installs what {offer.source} lists.")
    if state.get("error"):
        return f"The project's prepare command did not start ({state['error']}). The worktree is usable without it."
    return (f"The project's prepare command `{state['command']}` runs in this worktree now, as background process "
            f"{state['id']}. What it installs may be missing until it ends; when it fails, the worktree is usable all "
            "the same.")


def standing_note(folder: str | os.PathLike) -> str:
    """One line for the prompt of the turns in a worktree that was prepared, or ``""``. It says the same while the
    command runs and afterwards, so that the prompt does not change with it."""
    # A project can be a folder of its repository; it is prepared there, and the turns begin at the top of the worktree.
    row = command_settings.runs(folder).get(PREPARE) or command_settings.last_below(folder, PREPARE)
    if row is None:
        return ""
    from openprogram.host.processes import ProcessStore

    record = ProcessStore().get(row["id"])
    if record is None:
        return ""
    return (f"The project's prepare command `{record['command']}` was started in this worktree as background process "
            f"{record['id']}; while it runs, or when it failed, what it installs is missing here.")


def stop(folder: str | os.PathLike, name: str) -> dict[str, Any] | None:
    """Stop the run of ``name`` in ``folder``; how it stands then."""
    from openprogram.host.processes import ProcessStore, control

    row = command_settings.runs(folder).get(name)
    if row is None:
        return None
    store = ProcessStore()
    state = _state(store, name, row)
    if state is None or state["status"] != "running":
        return state
    control(store, row["id"], "stop")
    command_settings.announce()
    return _state(store, name, row)


def leave_folder(folder: str) -> None:
    """``folder`` is about to be removed: its commands stop, since Windows removes no folder a program works in."""
    from openprogram.host.processes import ProcessStore, control
    from openprogram.host.processes.store import LIVE

    for process_id in command_settings.runs_below(folder):
        store = ProcessStore()
        record = store.get(process_id)
        if record is not None and record["status"] in LIVE:
            try:
                control(store, process_id, "stop")
            except (OSError, RuntimeError):
                _log.warning("command %s in %s not stopped", process_id, folder, exc_info=True)
    command_settings.forget_runs(folder)


def question(folder: str | os.PathLike, name: str, *, chinese: bool = False) -> str:
    """The text that asks the agent about the last run of ``name``, with the end of its output, or ``""``."""
    row = command_settings.runs(folder).get(name)
    if row is None:
        return ""
    from openprogram.host.processes import ProcessStore

    state = _state(ProcessStore(), name, row)
    if state is None:
        return ""
    output = web_preview.output(row["id"], last=QUESTION_OUTPUT)
    # A fence longer than any in the output keeps the output in one block.
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", output)), default=0))
    code = "?" if state["exit_code"] is None else state["exit_code"]
    if chinese:
        head = f"本项目的命令 `{state['command']}` 在 {folder} 中失败，退出码 {code}。请找出原因并修复，然后重新运行它。"
        return f"{head}\n\n输出的末尾：\n\n{fence}\n{output}\n{fence}" if output else f"{head}\n\n它没有任何输出。"
    head = (f"The project's command `{state['command']}` failed in {folder} (exit code {code}). Find the cause, fix it, "
            "and run the command again.")
    return f"{head}\n\nThe end of its output:\n\n{fence}\n{output}\n{fence}" if output else f"{head}\n\nIt printed nothing."


def wait(process_id: str, seconds: float) -> dict[str, Any] | None:
    """How the run stands once it ended, or after ``seconds``."""
    from openprogram.host.processes import ProcessStore

    store = ProcessStore()
    deadline = time.monotonic() + seconds
    while True:
        record = store.get(process_id)
        if record is None:
            return None
        state = _state(store, (record.get("project_command") or {}).get("name") or "", {"id": process_id})
        if state is None or state["status"] != "running" or time.monotonic() >= deadline:
            return state
        time.sleep(0.2)


__all__ = [
    "Command", "KINDS", "NotStarted", "PREPARE", "Preparation", "TOPIC", "commands", "folder_in_worktree", "folder_owner", "kind_of",
    "leave_folder", "listed", "note_about", "offered", "offered_preparation", "prepare", "prepare_new", "question", "run",
    "set_preparation", "standing_note", "stop", "wait",
]
