"""Previews of the web projects a conversation works in.

:func:`detect` reads a project folder and says which commands serve it, and
on which port: the configurations of ``.claude/launch.json`` (the file Claude
Code's preview reads), the scripts of its ``package.json`` files, and the
servers of common Python, Ruby, PHP and static-site frameworks.

:func:`start` runs one of them as a managed process
(``openprogram.host.processes``) of the conversation, so it is listed among
the conversation's running programs, keeps its output there and stops there.
The process record carries a ``preview`` field with the folder, the port and,
once the server answers, the address (:func:`describe`). A preview stops with
its conversation (:func:`stop_conversation`), once the App it was started in
has been closed (:func:`app_left`), and with the Worker (:func:`stop_all`).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

from openprogram.host._platform.language import Both

_log = logging.getLogger(__name__)

#: The window topic signalled, keyed by conversation, when a preview starts, answers or stops.
TOPIC = "web_preview"
MAX_FOUND = 12
#: No App window for this long, looked at twice, means the App was closed: a reload, an update or a
#: computer that wakes up connects again sooner.
APP_LEFT_SECONDS = 30.0
_MAX_FOLDERS = 40
_MAX_FILE_BYTES = 512 * 1024
_SKIPPED = frozenset({"node_modules", "dist", "build", "out", "target", "vendor", "venv", "env", "__pycache__",
                      "coverage", "test", "tests", "docs"})
#: Folders that hold packages rather than being one.
_WORKSPACES = ("apps", "packages", "sites", "services")
_SCRIPTS = ("dev", "develop", "start", "serve")
#: What a script runs when it serves pages, with the port that program uses by default.
_SERVERS: tuple[tuple[str, int], ...] = (
    (r"next\s+dev|next\s*$|next\s+-", 3000), (r"nuxi?t?\s+dev|nuxi\s+dev", 3000), (r"react-scripts\s+start", 3000),
    (r"ng\s+serve", 4200), (r"vue-cli-service\s+serve", 8080), (r"astro\s+dev|astro\s*$", 4321),
    (r"gatsby\s+develop", 8000), (r"remix\s+(?:vite:)?dev", 3000), (r"react-router\s+dev", 5173),
    (r"docusaurus\s+start", 3000), (r"vitepress\s+dev", 5173), (r"vuepress\s+dev", 8080),
    (r"eleventy\b.*--serve", 8080), (r"storybook\s+dev|start-storybook", 6006),
    (r"webpack(?:-dev-server|\s+serve)", 8080), (r"parcel(?!\s+build)", 1234), (r"rsbuild\s+dev", 3000),
    (r"http-server", 8080), (r"live-server", 8080), (r"browser-sync", 3000),
    (r"(?:^|\s)serve(?:\s|$)", 3000), (r"(?:^|[\s;&])vite(?!\s+(?:build|preview))(?:\s|$)", 5173),
)
#: Packages that mean an unrecognized script serves pages.
_WEB_PACKAGES = frozenset({
    "next", "nuxt", "vite", "react-scripts", "@angular/core", "@vue/cli-service", "astro", "gatsby", "express",
    "fastify", "koa", "hono", "@hono/node-server", "@nestjs/core", "@sveltejs/kit", "webpack-dev-server", "parcel",
})
#: Scripts of a server that neither reads PORT nor moves to a free port when it has nobody to ask: it takes
#: ``--port``. Of more than one command in a script nobody can tell which gets the arguments.
_NEEDS_PORT_OPTION = re.compile(
    r"ng\s+serve|gatsby\s+develop|docusaurus\s+start|storybook\s+dev|start-storybook|next\b.*\s(?:-p(?:\d|\b)|--port\b)"
    r"|\bPORT=\d.*\bnext\b")
#: A script that sets PORT itself, over the one it is given.
_SETS_PORT = re.compile(r"\bPORT=\d")
#: Programs of ``_SERVERS`` that serve on PORT and move to no other port when it is taken.
_ONLY_ON_PORT = re.compile(r"\bnext\b|react-scripts\s+start")
_SEVERAL_COMMANDS = re.compile(r"[&|;<>]")
_PORT_IN_SCRIPT = re.compile(r"(?:--port[= ]|(?:^|\s)-p[= ]?|\bPORT=)(\d{2,5})\b")
_URL = re.compile(
    r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[(?:::1?)\])(?::\d{1,5})?(?:/[^\s\"'<>)\]]*)?", re.I)


@dataclass(frozen=True)
class Found:
    """One way to serve a project."""

    #: What it is called: a configuration's name, or the script with the package's folder (``apps/web: dev``).
    name: str
    command: str
    #: The absolute folder the command starts in.
    folder: str
    port: int | None = None
    env: dict[str, str] = field(default_factory=dict)
    #: The command that installs what is missing first, or ``""``.
    install: str = ""
    #: The file that lists what ``install`` installs.
    install_from: str = ""
    #: What serves the project once ``install`` has run, where that is another command: a Python project gets
    #: an environment of its own.
    installed_command: str = ""
    #: ``True``: another port may be passed in ``PORT``. ``False``: this port only.
    auto_port: bool | None = None
    #: What goes between the command and a port to serve on that one, for a server that does not read ``PORT``.
    port_option: str = ""
    source: str = ""

    def public(self) -> dict[str, Any]:
        row = asdict(self)
        # A configuration's variables may hold secrets.
        row.pop("env")
        return row


# finding


def _read_json(path: Path) -> Any:
    text = _read_text(path)
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _read_text(path: Path) -> str:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_FILE_BYTES:
            return ""
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def _folders(folder: Path) -> list[Path]:
    try:
        found = sorted(item for item in folder.iterdir()
                       if not item.name.startswith(".") and item.name.lower() not in _SKIPPED and item.is_dir())
    except OSError:
        return []
    return found[:_MAX_FOLDERS]


def _shell_is_powershell() -> bool:
    from openprogram.host._platform.command_shell import resolve_shell
    return bool(resolve_shell().is_powershell)


def _line(words: Iterable[str]) -> str:
    """``words`` as one command line of the shell commands run in."""
    from openprogram.host._platform.command_shell import resolve_shell
    return resolve_shell().program_line([str(word) for word in words])


def _within(folder: Path, root: Path) -> list[Path]:
    """``folder`` and the folders above it, up to ``root``."""
    found = [folder]
    while folder != root and root in folder.parents:
        folder = folder.parent
        found.append(folder)
    return found


def _package_manager(folder: Path, root: Path) -> str:
    for place in _within(folder, root):
        named = _read_json(place / "package.json")
        named = str(named.get("packageManager") or "") if isinstance(named, dict) else ""
        if named.split("@", 1)[0] in {"npm", "pnpm", "yarn", "bun"}:
            return named.split("@", 1)[0]
        for lock, manager in (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lockb", "bun"),
                              ("bun.lock", "bun"), ("package-lock.json", "npm")):
            if (place / lock).is_file():
                return manager
    return "npm"


def _program(manager: str) -> str:
    # npm's PowerShell script needs an execution policy that allows it; its .cmd file does not.
    return f"{manager}.cmd" if manager != "bun" and _shell_is_powershell() else manager


def _node(folder: Path, root: Path, label: str) -> list[Found]:
    package = _read_json(folder / "package.json")
    scripts = package.get("scripts") if isinstance(package, dict) else None
    if not isinstance(scripts, dict):
        return []
    needs = {name for key in ("dependencies", "devDependencies") if isinstance(package.get(key), dict)
             for name in package[key]}
    for name in _SCRIPTS:
        script = scripts.get(name)
        if not isinstance(script, str) or not script.strip():
            continue
        port = known = next((default for pattern, default in _SERVERS if re.search(pattern, script)), None)
        if port is None:
            if not needs & _WEB_PACKAGES or re.search(r"\belectron\b", script):
                continue
        given = _PORT_IN_SCRIPT.search(script)
        port = int(given[1]) if given else port
        manager = _package_manager(folder, root)
        # npm keeps for itself what stands before a ``--``; the others pass everything on.
        option = " -- --port " if manager == "npm" else " --port "
        if not _NEEDS_PORT_OPTION.search(script) or _SEVERAL_COMMANDS.search(script):
            option = ""
        fixed = not option and _SETS_PORT.search(script) and (known is None or _ONLY_ON_PORT.search(script))
        installed = not needs or any((place / "node_modules").is_dir() or (place / ".pnp.cjs").is_file()
                                     for place in _within(folder, root))
        return [Found(name=f"{label}: {name}" if label else name, command=f"{_program(manager)} run {name}",
                      folder=str(folder), port=port, install="" if installed else f"{_program(manager)} install",
                      install_from="" if installed else "package.json",
                      port_option=option, auto_port=False if fixed else None, source="package.json")]
    return []


def _python(folder: Path, root: Path) -> str:
    for place in _within(folder, root):
        for name in (".venv", "venv"):
            program = place / name / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            if program.is_file():
                return str(program)
    for name in ("python", "python3") if os.name == "nt" else ("python3", "python"):
        program = shutil.which(name)
        if program and not _only_offers_the_store(Path(program)):
            return name
    return sys.executable


def _only_offers_the_store(program: Path) -> bool:
    """Windows' own ``python.exe`` where no Python is installed: it names the Microsoft Store and ends."""
    return os.name == "nt" and program.parent.name.lower() == "windowsapps" \
        and not any(program.parent.glob("PythonSoftwareFoundation.Python.*"))


def _package_folders(python: str) -> list[Path]:
    """The folders the packages of ``python``, a path or a name on PATH, are in; empty when they are not
    at a usual place, as with a launcher that picks a Python by itself."""
    program = Path(python if os.path.isabs(python) else shutil.which(python) or "")
    if not program.name:
        return []
    if os.name == "nt":
        # An environment has its python.exe in Scripts.
        prefix = program.parent.parent if program.parent.name.lower() == "scripts" else program.parent
        found = [prefix / "Lib" / "site-packages"]
        patterns = [(Path(os.environ.get("APPDATA") or prefix) / "Python", "Python*/site-packages")]
    else:
        owned = (program.parent.parent / "pyvenv.cfg").is_file()
        prefix = (program if owned else Path(os.path.realpath(program))).parent.parent
        found = []
        patterns = [(prefix / "lib", "python3*/site-packages"), (prefix / "lib", "python3*/dist-packages")]
        if not owned:
            patterns += [(Path("/usr/lib/python3"), "dist-packages"), (Path("/usr/local/lib"), "python3*/dist-packages"),
                         (Path.home() / ".local" / "lib", "python3*/site-packages")]
    found = [place for place in found if place.is_dir()]
    if os.name == "nt" and not found:
        return []
    for place, pattern in patterns:
        try:
            found += [item for item in place.glob(pattern) if item.is_dir()]
        except OSError:
            continue
    return found


def _python_install(folder: Path, root: Path, modules: tuple[str, ...]) -> tuple[str, str, str]:
    """``(command, file, python)``: what installs the packages ``file`` lists into an environment of the
    project, and that environment's Python. Empty when ``modules`` are there, or nothing lists the packages."""
    python = _python(folder, root)
    places = _package_folders(python)
    # Where packages are not at a usual place nobody can tell that one is missing.
    if not places or all(any((place / name).exists() for place in places) for name in modules):
        return "", "", ""
    uv = shutil.which("uv")
    program = Path("Scripts/python.exe" if os.name == "nt" else "bin/python")
    for place in _within(folder, root):
        own = str(place / ".venv" / program)
        if uv and (place / "uv.lock").is_file():
            return _line(["uv", "sync", "--project", str(place)]), "uv.lock", own
        listed = place / "requirements.txt"
        if not listed.is_file():
            continue
        environment = os.path.isabs(python) and python != sys.executable
        if environment and any((packages / "pip").is_dir() for packages in places):
            return _line([python, "-m", "pip", "install", "-r", str(listed)]), listed.name, python
        if environment:
            create, own = "", python
        elif uv:
            create = _line(["uv", "venv", str(place / ".venv")])
        elif python != sys.executable:
            create = _line([python, "-m", "venv", str(place / ".venv")])
        else:
            # Only OpenProgram's own Python is here, and an update replaces it.
            return "", "", ""
        if environment and not uv:
            return "", "", ""
        fill = _line(["uv", "pip", "install", "--python", own, "-r", str(listed)] if uv
                     else [own, "-m", "pip", "install", "-r", str(listed)])
        return _in_turn(create, fill) if create else fill, listed.name, own
    return "", "", ""


def _other(folder: Path, root: Path, label: str) -> list[Found]:
    """A server of a framework outside Node, or the folder's own pages."""
    def found(name: str, words: list[str], port: int | None, source: str, modules: tuple[str, ...] = (),
              install: str = "", install_from: str = "", port_option: str = "") -> list[Found]:
        """``modules``: the Python packages the server needs; ``words`` then begin with the Python."""
        after = ""
        if modules:
            install, install_from, python = _python_install(folder, root, modules)
            after = _line([python, *words[1:]]) if install and python != words[0] else ""
        return [Found(name=f"{label}: {name}" if label else name, command=_line(words), folder=str(folder),
                      port=port, install=install, install_from=install_from, installed_command=after,
                      port_option=port_option, source=source)]

    if (folder / "manage.py").is_file():
        return found("django", [_python(folder, root), "manage.py", "runserver"], 8000, "manage.py", ("django",),
                     port_option=" ")
    for file in ("app.py", "main.py", "server.py", "streamlit_app.py"):
        text = _read_text(folder / file)
        if not text:
            continue
        module = file[:-3]
        if re.search(r"^\s*(?:import streamlit|from streamlit)\b", text, re.M):
            return found("streamlit", [_python(folder, root), "-m", "streamlit", "run", file,
                                       "--server.headless", "true"], 8501, file, ("streamlit",))
        if match := re.search(r"^(\w+)\s*(?::\s*\w+\s*)?=\s*FastAPI\(", text, re.M):
            return found("fastapi", [_python(folder, root), "-m", "uvicorn", f"{module}:{match[1]}", "--reload"],
                         8000, file, ("fastapi", "uvicorn"), port_option=" --port ")
        if match := re.search(r"^(\w+)\s*=\s*Flask\(", text, re.M):
            return found("flask", [_python(folder, root), "-m", "flask", "--app", f"{module}:{match[1]}", "run",
                                   "--debug"], 5000, file, ("flask",), port_option=" --port ")
        if re.search(r"^\s*(?:import gradio|from gradio)\b", text, re.M):
            return found("gradio", [_python(folder, root), file], 7860, file, ("gradio",))
    if (folder / "bin" / "rails").is_file():
        return found("rails", ["ruby", "bin/rails", "server"], 3000, "bin/rails")
    if (folder / "artisan").is_file():
        missing = (folder / "composer.json").is_file() and not (folder / "vendor" / "autoload.php").is_file()
        return found("laravel", ["php", "artisan", "serve"], 8000, "artisan",
                     install="composer install" if missing else "", install_from="composer.json" if missing else "")
    if any((folder / name).is_file() for name in ("hugo.toml", "hugo.yaml", "hugo.json")):
        return found("hugo", ["hugo", "server"], 1313, "hugo")
    if (folder / "_config.yml").is_file() and (folder / "Gemfile").is_file():
        return found("jekyll", ["bundle", "exec", "jekyll", "serve"], 4000, "_config.yml",
                     port_option=" --port ")
    if (folder / "index.html").is_file():
        # The runtime's own Python serves plain pages, on a port the system picks.
        return found("static pages", [sys.executable, "-I", "-u", "-m", "http.server", "0", "--bind", "127.0.0.1"],
                     None, "index.html")
    return []


def _words(item: dict, key: str) -> list[str]:
    given = item.get(key)
    return [str(word) for word in given] if isinstance(given, list) else []


def _launch_file(root: Path) -> list[Found]:
    """The configurations of ``.claude/launch.json``."""
    listed = _read_json(root / ".claude" / "launch.json")
    listed = listed.get("configurations") if isinstance(listed, dict) else None
    found = []
    for item in listed if isinstance(listed, list) else ():
        if not isinstance(item, dict):
            continue

        program = str(item.get("runtimeExecutable") or "").strip()
        line = [program, *_words(item, "runtimeArgs")] if program else []
        if item.get("program"):
            line = [*(line or ["node"]), str(item["program"]), *_words(item, "args")]
        if not line:
            continue
        line = [word.replace("${workspaceFolder}", str(root)) for word in line]
        folder = str(item.get("cwd") or "").replace("${workspaceFolder}", str(root))
        env = item.get("env") if isinstance(item.get("env"), dict) else {}
        port, auto = item.get("port"), item.get("autoPort")
        found.append(Found(
            name=str(item.get("name") or " ".join(line))[:80], command=_line(line),
            folder=os.path.normpath(os.path.join(root, folder)) if folder else str(root),
            port=port if type(port) is int and 0 < port < 65536 else None,
            env={str(key): str(value) for key, value in env.items()},
            auto_port=auto if isinstance(auto, bool) else None, source=".claude/launch.json"))
    return found


def detect(root: str | os.PathLike) -> list[Found]:
    """The ways to serve the project in ``root``, the likeliest first.

    Reads the folder and the package folders one level below it (two below
    ``apps`` and ``packages``); starts nothing. The home folder is no project.
    """
    root = Path(os.path.abspath(root))
    if root == Path.home() or root.parent == root or not root.is_dir():
        return []
    found = _launch_file(root)
    found += _node(root, root, "") or _other(root, root, "")
    below = _folders(root)
    below += [folder for name in _WORKSPACES for folder in _folders(root / name)]
    for folder in below:
        if len(found) >= MAX_FOUND:
            break
        label = folder.relative_to(root).as_posix()
        # Pages that are only files below a project are usually another tool's output.
        found += _node(folder, root, label) or [item for item in _other(folder, root, label)
                                                if item.source != "index.html" or not found]
    names: set[str] = set()
    unique = []
    for item in found:
        if item.name not in names:
            names.add(item.name)
            unique.append(item)
    return unique[:MAX_FOUND]


def choose(found: list[Found], name: str = "") -> Found | None:
    """The one called ``name``, or the first when no name is given."""
    if not name:
        return found[0] if found else None
    return next((item for item in found if item.name == name), None)


# the address


def find_urls(output: str, port: int | None = None) -> list[str]:
    """The local addresses a server printed, in the form a browser opens; those on ``port`` first."""
    from openprogram.host.processes.progress import ANSI

    found = [re.sub(r"//(?:0\.0\.0\.0|\[::1?\])", "//localhost", match[0].rstrip(".,;:"), count=1)
             for match in _URL.finditer(ANSI.sub("", output))]
    return sorted(dict.fromkeys(found), key=lambda url: bool(port) and _port(url) != port)


def _port(url: str) -> int | None:
    try:
        parts = urlsplit(url)
        return parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None


def _answers(port: int) -> bool:
    """Whether something accepts connections on ``port`` of this computer (IPv6 or IPv4)."""
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=0.4):
                return True
        except OSError:
            continue
    return False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))
        return held.getsockname()[1]


# running


def _signal(session_id: str | None) -> None:
    from openprogram.host._platform import changes
    changes.publish(TOPIC)
    changes.signal(TOPIC, *([session_id] if session_id else []))


def _records(store, session_id: str) -> list[dict]:
    """The preview processes of a conversation and its sub-agents, newest first."""
    from openprogram.host.processes import scoped_records
    return [record for record in scoped_records(store, session_id) if record.get("preview")]


def describe(store, record: dict) -> dict[str, Any]:
    """A preview as it stands: ``starting``, ``ready`` with its address, ``stopped`` or ``failed``.

    The address is the one the server printed, else the expected port once it
    answers. It is written to the record when found.
    """
    from openprogram.host.processes.store import ACTIVE

    preview = record["preview"]
    running = record["status"] in ACTIVE
    url = preview.get("url") or ""
    if running and not url:
        port = preview.get("port")
        printed = find_urls(store.output(record["id"]), port)
        url = next((item for item in printed if _answers(_port(item) or 0)), "")
        if not printed and port and _answers(port):
            url = f"http://localhost:{port}/"
        if url:
            preview = {**preview, "url": url}
            store.update(record["id"], preview=preview)
            _signal(record.get("session_id"))
    status = ("ready" if url else "starting") if running else \
        "stopped" if record["status"] == "stopped" else "failed"
    return {"id": record["id"], "session_id": record.get("session_id"), "name": preview["name"],
            "command": record["command"], "folder": preview["folder"], "url": url, "status": status,
            "installs": bool(preview.get("installs")),
            "exit_code": record.get("exit_code"), "started_at": record["started_at"],
            "last_line": record.get("last_line") or ""}


def listed(session_id: str) -> list[dict[str, Any]]:
    """The conversation's previews that run, and those that ended on their own and were not started again."""
    from openprogram.host.processes import ProcessStore

    store = ProcessStore()
    seen: set[tuple[str, str]] = set()
    rows = []
    for record in _records(store, session_id):
        key = (record["preview"]["folder"], record["preview"]["name"])
        if key in seen:
            continue
        seen.add(key)
        row = describe(store, record)
        if row["status"] != "stopped":
            rows.append(row)
    return rows


class NotStarted(RuntimeError):
    """The preview could not be started; the message is for a person.

    ``code`` names the reason and ``detail`` its port, folder or cause, for a page in another language; the
    message brings its Chinese for the command line (``Both``)."""

    def __init__(self, message: str, code: str = "not_started", detail: str = ""):
        super().__init__(message)
        self.code, self.detail = code, detail


def _in_turn(first: str, then: str) -> str:
    """One command line: ``then`` runs once ``first`` has succeeded."""
    if _shell_is_powershell():
        # Windows PowerShell 5.1 has no ``&&``.
        return f"{first}; if ($LASTEXITCODE -ne 0) {{ exit $LASTEXITCODE }}; {then}"
    return f"{first} && {then}"


#: From the look for one that runs to the record of the new one: two starts of the same server are one.
_starting = threading.Lock()


def start(found: Found, *, run_command: str | None = None, folder: str | None = None,
          report_exit: bool = True, install: bool = False) -> dict[str, Any]:
    """Run ``found`` for the conversation of this context and return its state without waiting for the server.

    One that already runs is returned as it is. ``run_command`` and ``folder``
    are the command and folder that were approved, when they differ.
    ``report_exit`` lets the agent be told when the server ends on its own.
    ``install`` runs the command that installs what is missing first, in the
    same process: stopping the preview stops it too.
    """
    from openprogram.host.machines import get_active_backend
    from openprogram.host.processes import ProcessStore, current_owner
    from openprogram.host.processes import start as start_process
    from openprogram.host.processes.store import LIVE

    if get_active_backend().backend_id != "local":
        raise NotStarted(Both("A preview runs on this computer, and this conversation's commands run on another machine.",
                              "预览在这台电脑上运行，而这个对话的命令在另一台机器上运行。"), "other_machine")
    session_id, _execution, _call = current_owner()
    installs = install and bool(found.install)
    command, folder = run_command or (installs and found.installed_command) or found.command, folder or found.folder
    if not os.path.isdir(folder):
        raise NotStarted(Both(f"The folder {folder} does not exist.", f"文件夹 {folder} 不存在。"), "folder_missing", folder)
    with _starting:
        store = ProcessStore()
        for record in _records(store, session_id):
            served = record["preview"].get("command") or record["command"]
            if record["status"] in LIVE and served == command and record["preview"]["folder"] == folder:
                return describe(store, record)
        port, line = found.port, command
        # A server started for an agent opens no browser window of its own and writes its output unbuffered.
        env = {"BROWSER": "none", "PYTHONUNBUFFERED": "1", **found.env}
        if port and (_answers(port) or (found.auto_port is not False and _about_to_serve(port))):
            if found.auto_port is False:
                raise NotStarted(
                    Both(f"Port {port} is in use by another program, and this configuration allows no other port.",
                         f"端口 {port} 已被其他程序占用，而这个配置不允许使用其他端口。"),
                    "port_taken", str(port))
            # Most servers take PORT or move to the next free port themselves; the address they print says
            # which. The others are told in their own way, unless another command was approved than the one found.
            port = _free_port()
            env["PORT"] = str(port)
            if found.port_option and command in (found.command, found.installed_command):
                line = f"{command}{found.port_option}{port}"
        elif port and found.auto_port:
            env["PORT"] = str(port)
        try:
            record = start_process(_in_turn(found.install, line) if installs else line, folder, store=store, env=env)
        except (OSError, ValueError, RuntimeError) as exc:
            raise NotStarted(Both(f"The command could not be started: {exc}", f"无法启动命令：{exc}"),
                             "command_failed", str(exc)) from exc
        record = store.update(record["id"], background=True, title=f"Web preview: {found.name}"[:120],
                              **({} if report_exit else {"reported": True}),
                              preview={"name": found.name, "folder": folder, "port": port,
                                       "command": command, "installs": installs,
                                       "worker": _computer(), "app": _app_open(), "url": ""})
    _signal(session_id)
    return describe(store, record)


def _about_to_serve(port: int) -> bool:
    """Whether a preview started on this computer is expected on ``port`` and does not answer yet."""
    here = _computer()
    return bool(_live_where(lambda record: record["preview"].get("port") == port and not record["preview"].get("url")
                            and record["preview"].get("worker") == here))


def wait(preview_id: str, seconds: float) -> dict[str, Any]:
    """The preview's state once its server answers or ended, or after ``seconds``."""
    from openprogram.host.cancellation import check_cancelled
    from openprogram.host.processes import ProcessStore

    store = ProcessStore()
    deadline = time.monotonic() + seconds
    while True:
        record = store.get(preview_id)
        if record is None:
            raise NotStarted(Both("The preview's process record is gone.", "预览的进程记录已不存在。"))
        state = describe(store, record)
        if state["status"] != "starting" or time.monotonic() >= deadline:
            return state
        check_cancelled()
        time.sleep(0.3)


def output(preview_id: str, last: int = 6000) -> str:
    """The end of what the server printed, without escape codes."""
    from openprogram.host.processes import ProcessStore
    from openprogram.host.processes.progress import ANSI
    return ANSI.sub("", ProcessStore().output(preview_id, last=last)).strip()


def stop(session_id: str, preview_id: str = "") -> list[str]:
    """Stop one preview of the conversation, or all of them; the names of those stopped."""
    from openprogram.host.processes import ProcessStore, control
    from openprogram.host.processes.store import LIVE

    store = ProcessStore()
    names = []
    for record in _records(store, session_id):
        if record["status"] in LIVE and preview_id in ("", record["id"]):
            store.update(record["id"], reported=True)
            control(store, record["id"], "stop")
            names.append(record["preview"]["name"])
    if names:
        _signal(session_id)
    return names


def stop_conversation(session_id: str) -> None:
    """The conversation was deleted or archived: its previews and those of its sub-agents stop, on a
    thread of their own."""
    def run() -> None:
        from openprogram.host.processes import ProcessStore

        try:
            if not _recorded():
                return
            own = {record["id"] for record in _records(ProcessStore(), session_id)}
            _stop_where(lambda record: record["id"] in own)
        except Exception:
            _log.warning("previews of conversation %s not stopped", session_id, exc_info=True)

    threading.Thread(target=run, name="stop-previews", daemon=True).start()


def stop_all() -> None:
    """The Worker stops: so do the previews started on this computer."""
    here = _computer()
    _stop_where(lambda record: record["preview"].get("worker") == here)


def _app_open() -> bool:
    from openprogram.host.resources import desktop_link
    return bool(desktop_link.registered_desktop_windows())


_app_watch = threading.Lock()


def app_left() -> None:
    """The App's last window disconnected: unless one connects again, the previews started in the App stop.

    One started with no App open (from a browser or by a scheduled run) keeps running.
    """
    here = _computer()

    def of_the_app(record: dict) -> bool:
        return bool(record["preview"].get("app")) and record["preview"].get("worker") == here

    def run() -> None:
        try:
            if not _live_where(of_the_app):
                return
            for _ in range(2):
                time.sleep(APP_LEFT_SECONDS)
                if _app_open():
                    return
            _stop_where(of_the_app)
        except Exception:
            _log.warning("previews not stopped after the App closed", exc_info=True)
        finally:
            _app_watch.release()

    if _app_watch.acquire(blocking=False):
        threading.Thread(target=run, name="previews-after-app", daemon=True).start()


def _live_where(wanted) -> list[dict]:
    """The records of the running previews that are ``wanted``."""
    from openprogram.host.processes import ProcessStore
    from openprogram.host.processes.store import LIVE

    if not _recorded():
        return []
    return [record for record in ProcessStore().list()
            if record.get("preview") and record["status"] in LIVE and wanted(record)]


def _stop_where(wanted) -> None:
    from openprogram.host.processes import ProcessStore, control

    for record in _live_where(wanted):
        store = ProcessStore()
        store.update(record["id"], reported=True)
        control(store, record["id"], "stop", wait=False)


def _recorded() -> bool:
    """Whether there are process records at all; looking at them would create the file."""
    from openprogram.host.processes import ProcessStore, uses_postgres
    return uses_postgres() or Path(str(ProcessStore().path)).exists()


def _computer() -> str:
    return socket.gethostname()


def note_for_model(session_id: str | None) -> str:
    """One line for the prompt while previews of the conversation answer, or ``""``."""
    if not session_id or not _recorded():
        return ""
    from openprogram.host.processes import ProcessStore

    urls = [f"{record['preview']['name']} at {record['preview']['url']}"
            for record in ProcessStore().list_live([session_id])
            if record.get("preview") and record["preview"].get("url")]
    if not urls:
        return ""
    return ('<web_preview trust="runtime">\n'
            f"The project's web preview runs: {', '.join(urls)}. After you change the interface, look at it with "
            'project_preview(action="check"): it reloads the page and returns its screenshot, console errors and '
            "failed requests.\n</web_preview>")
