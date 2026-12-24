"""Finding the commands that serve a web project, and reading a server's address."""
from __future__ import annotations

from dataclasses import replace
import json
import socket
import sys
import threading

import pytest

from openprogram.host import web_preview


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


@pytest.fixture(autouse=True)
def posix_shell(monkeypatch):
    monkeypatch.setattr(web_preview, "_shell_is_powershell", lambda: False)


def test_the_dev_script_of_a_package_with_its_manager_and_port(tmp_path):
    write(tmp_path / "package.json", {"scripts": {"build": "vite build", "dev": "vite", "start": "node x.js"},
                                      "devDependencies": {"vite": "5"}})
    (tmp_path / "pnpm-lock.yaml").touch()
    [found] = web_preview.detect(tmp_path)
    assert (found.name, found.command, found.port, found.install) == ("dev", "pnpm run dev", 5173, "pnpm install")
    (tmp_path / "node_modules").mkdir()
    assert web_preview.detect(tmp_path)[0].install == ""


def test_a_port_in_the_script_wins(tmp_path):
    write(tmp_path / "package.json", {"scripts": {"dev": "next dev -p 4100"}})
    assert web_preview.detect(tmp_path)[0].port == 4100


def test_packages_of_a_workspace_are_found_and_named_by_their_folder(tmp_path):
    write(tmp_path / "package.json", {"scripts": {"dev": "turbo dev"}, "packageManager": "yarn@4.1.0"})
    write(tmp_path / "apps/web/package.json", {"scripts": {"dev": "next dev"}})
    write(tmp_path / "node_modules/x/package.json", {"scripts": {"dev": "vite"}})
    [found] = web_preview.detect(tmp_path)
    assert (found.name, found.command) == ("apps/web: dev", "yarn run dev")
    assert found.folder == str(tmp_path / "apps" / "web")


def test_a_program_without_pages_is_not_offered(tmp_path):
    write(tmp_path / "package.json", {"scripts": {"start": "electron ."}, "dependencies": {"vite": "5"}})
    assert web_preview.detect(tmp_path) == []


def test_configurations_of_the_launch_file_come_first(tmp_path):
    write(tmp_path / ".claude/launch.json", {"version": "0.0.1", "configurations": [
        {"name": "site", "runtimeExecutable": "npm", "runtimeArgs": ["run", "dev"], "port": 4000, "cwd": "web",
         "env": {"TOKEN": "secret"}, "autoPort": False}]})
    write(tmp_path / "package.json", {"scripts": {"dev": "vite"}})
    first, second = web_preview.detect(tmp_path)
    assert (first.name, first.port, first.auto_port) == ("site", 4000, False)
    assert first.folder == str(tmp_path / "web") and first.env == {"TOKEN": "secret"}
    assert "env" not in first.public()
    assert second.name == "dev"
    assert web_preview.choose([first, second], "dev") is second
    assert web_preview.choose([first, second]) is first
    assert web_preview.choose([first, second], "none") is None


@pytest.mark.parametrize("file, text, name, port", [
    ("manage.py", "", "django", 8000),
    ("main.py", "from fastapi import FastAPI\napi = FastAPI()\n", "fastapi", 8000),
    ("app.py", "from flask import Flask\napp = Flask(__name__)\n", "flask", 5000),
    ("app.py", "import streamlit as st\n", "streamlit", 8501),
    ("index.html", "<h1>x</h1>", "static pages", None),
])
def test_other_servers(tmp_path, file, text, name, port):
    write(tmp_path / file, text)
    [found] = web_preview.detect(tmp_path)
    assert (found.name, found.port) == (name, port)


def _python_at(folder, *packages):
    """An environment's Python as it lies on the disk, with packages."""
    windows = web_preview.os.name == "nt"
    program = folder / ("Scripts/python.exe" if windows else "bin/python")
    write(program, "")
    write(folder / "pyvenv.cfg", "")
    for name in packages:
        write(folder / ("Lib/site-packages" if windows else "lib/python3.12/site-packages") / name / "__init__.py", "")
    return str(program)


def test_a_python_project_gets_what_its_requirements_name_in_an_environment_of_its_own(tmp_path, monkeypatch):
    monkeypatch.setattr(web_preview, "_line", lambda words: " ".join(map(str, words)))
    system = _python_at(tmp_path / "system", "pip")
    programs = {"python": system, "python3": system}
    monkeypatch.setattr(web_preview.shutil, "which", lambda name: programs.get(name))
    project = tmp_path / "site"
    write(project / "app.py", "from flask import Flask\napp = Flask(__name__)\n")
    [nothing_listed] = web_preview.detect(project)
    assert (nothing_listed.install, nothing_listed.installed_command) == ("", "")

    write(project / "requirements.txt", "flask")
    [found] = web_preview.detect(project)
    name = found.command.split()[0]
    own = str(project / ".venv" / ("Scripts/python.exe" if web_preview.os.name == "nt" else "bin/python"))
    assert found.install == (f"{name} -m venv {project / '.venv'} && {own} -m pip install -r {project / 'requirements.txt'}")
    assert found.install_from == "requirements.txt"
    assert found.installed_command == found.command.replace(name, own, 1)

    _python_at(project / ".venv", "pip")
    [empty] = web_preview.detect(project)
    assert empty.install == f"{own} -m pip install -r {project / 'requirements.txt'}" and empty.installed_command == ""
    _python_at(project / ".venv", "flask")
    [ready] = web_preview.detect(project)
    assert (ready.install, ready.command) == ("", found.installed_command), "installing again is not offered"


def test_the_locked_packages_are_installed_with_uv(tmp_path, monkeypatch):
    monkeypatch.setattr(web_preview, "_line", lambda words: " ".join(map(str, words)))
    system = _python_at(tmp_path / "system", "pip")
    monkeypatch.setattr(web_preview.shutil, "which", lambda name: system)
    write(tmp_path / "site/manage.py", "")
    write(tmp_path / "site/uv.lock", "")
    [found] = web_preview.detect(tmp_path / "site")
    assert (found.install, found.install_from) == (f"uv sync --project {tmp_path / 'site'}", "uv.lock")


def test_openprograms_own_python_is_not_the_base_of_an_environment(tmp_path, monkeypatch):
    monkeypatch.setattr(web_preview.shutil, "which", lambda name: None)
    monkeypatch.setattr(web_preview.sys, "executable", _python_at(tmp_path / "runtime", "pip"))
    write(tmp_path / "site/manage.py", "")
    write(tmp_path / "site/requirements.txt", "django")
    assert web_preview.detect(tmp_path / "site")[0].install == ""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' own python.exe")
def test_the_program_that_only_names_the_store_is_no_python(tmp_path, monkeypatch):
    write(tmp_path / "WindowsApps/python.exe", "")
    monkeypatch.setattr(web_preview.shutil, "which", lambda name: str(tmp_path / "WindowsApps/python.exe"))
    assert web_preview._python(tmp_path, tmp_path) == sys.executable
    (tmp_path / "WindowsApps/PythonSoftwareFoundation.Python.3.12_x").mkdir()
    assert web_preview._python(tmp_path, tmp_path) == "python"


def test_a_laravel_project_without_its_packages(tmp_path):
    write(tmp_path / "artisan", "")
    write(tmp_path / "composer.json", {})
    assert (web_preview.detect(tmp_path)[0].install, web_preview.detect(tmp_path)[0].install_from) \
        == ("composer install", "composer.json")
    write(tmp_path / "vendor/autoload.php", "")
    assert web_preview.detect(tmp_path)[0].install == ""


def test_the_home_folder_is_no_project(tmp_path, monkeypatch):
    write(tmp_path / "index.html", "x")
    monkeypatch.setattr(web_preview.Path, "home", classmethod(lambda cls: tmp_path))
    assert web_preview.detect(tmp_path) == []


def test_addresses_are_read_without_colours_and_in_a_form_a_browser_opens():
    printed = "  Local: http://localhost:\x1b[1m5173\x1b[22m/\n  API http://0.0.0.0:8000.\n http://[::]:9000/ https://example.com:1"
    assert web_preview.find_urls(printed) == [
        "http://localhost:5173/", "http://localhost:8000", "http://localhost:9000/"]
    assert web_preview.find_urls(printed, 8000)[0] == "http://localhost:8000"


@pytest.fixture
def conversation(tmp_path, monkeypatch):
    import openprogram.state.paths as paths
    from openprogram.runtime.execution.run_control import reset_current_session_id, set_current_session_id

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    (tmp_path / "state").mkdir()
    token = set_current_session_id("preview-session")
    yield "preview-session"
    try:
        web_preview.stop("preview-session")
    finally:
        reset_current_session_id(token)


def test_a_preview_is_listed_once_answers_and_stops(tmp_path, conversation):
    write(tmp_path / "site/index.html", "<h1>x</h1>")
    [found] = web_preview.detect(tmp_path / "site")
    started = web_preview.start(found, report_exit=False)
    ready = web_preview.wait(started["id"], 30)
    assert ready["status"] == "ready" and ready["url"].startswith("http://127.0.0.1:")
    assert web_preview.start(found)["id"] == started["id"]
    assert [row["id"] for row in web_preview.listed(conversation)] == [started["id"]]
    assert ready["url"] in web_preview.note_for_model(conversation)
    assert web_preview.stop(conversation) == ["static pages"]
    assert web_preview.listed(conversation) == [] and web_preview.note_for_model(conversation) == ""


def test_a_server_that_ends_is_shown_as_failed(tmp_path, conversation):
    command = web_preview._line([sys.executable, "-c", "print('no module'); raise SystemExit(3)"])
    started = web_preview.start(web_preview.Found("bad", command, str(tmp_path)), report_exit=False)
    ended = web_preview.wait(started["id"], 30)
    assert (ended["status"], ended["exit_code"]) == ("failed", 3)
    assert "no module" in web_preview.output(started["id"])
    assert web_preview.listed(conversation)[0]["status"] == "failed"


#: A server that serves on 8000 or the port in its arguments, and on no taken one, as Django's does.
TAKES_ONE_PORT = '''import socket, sys, time
port = int(sys.argv[2]) if len(sys.argv) > 2 else {port}
held = socket.socket()
if sys.platform == "win32":
    held.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
held.bind(("127.0.0.1", port))
held.listen()
print(f"Starting development server at http://127.0.0.1:{{port}}/", flush=True)
time.sleep(60)
'''


def test_a_server_that_reads_no_PORT_is_told_a_free_one_when_its_own_is_taken(tmp_path, conversation, monkeypatch):
    from openprogram.host._platform.command_shell import resolve_shell

    monkeypatch.setattr(web_preview, "_shell_is_powershell", lambda: resolve_shell().is_powershell)
    monkeypatch.setattr(web_preview, "_python", lambda *_folders: sys.executable)
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        write(tmp_path / "manage.py", TAKES_ONE_PORT.format(port=port))
        [found] = web_preview.detect(tmp_path)
        assert found.name == "django"
        started = web_preview.start(replace(found, port=port), report_exit=False)
        ready = web_preview.wait(started["id"], 30)
    assert ready["status"] == "ready", web_preview.output(started["id"])
    assert web_preview._port(ready["url"]) != port
    assert web_preview.start(replace(found, port=port))["id"] == started["id"], "the same server on its other port"


@pytest.mark.parametrize("files, option", [
    ({"main.py": "from fastapi import FastAPI\napp = FastAPI()\n"}, " --port "),
    ({"app.py": "from flask import Flask\napp = Flask(__name__)\n"}, " --port "),
    ({"_config.yml": "", "Gemfile": ""}, " --port "),
    ({"package.json": {"scripts": {"start": "ng serve"}}}, " -- --port "),
    ({"package.json": {"scripts": {"dev": "next dev -p 4100"}}, "yarn.lock": ""}, " --port "),
    # These read PORT or move to a free port themselves.
    ({"package.json": {"scripts": {"dev": "next dev"}}}, ""),
    ({"package.json": {"scripts": {"dev": "vite"}}}, ""),
    # The arguments would go to the last command.
    ({"package.json": {"scripts": {"start": "ng serve & node api.js"}}}, ""),
])
def test_how_a_server_is_told_its_port(tmp_path, files, option):
    for name, text in files.items():
        write(tmp_path / name, text)
    assert web_preview.detect(tmp_path)[0].port_option == option


def test_what_is_missing_is_installed_first_in_the_same_process(tmp_path, conversation, monkeypatch):
    from openprogram.host._platform.command_shell import resolve_shell

    monkeypatch.setattr(web_preview, "_shell_is_powershell", lambda: resolve_shell().is_powershell)
    write(tmp_path / "site/index.html", "<h1>x</h1>")
    [site] = web_preview.detect(tmp_path / "site")
    quoted = "print('installed')"
    found = replace(site, install=web_preview._line([sys.executable, "-c", quoted]))
    started = web_preview.start(found, report_exit=False, install=True)
    assert started["installs"] is True
    ready = web_preview.wait(started["id"], 30)
    assert ready["status"] == "ready" and "installed" in web_preview.output(started["id"])
    assert web_preview.start(site)["id"] == started["id"], "the same server, however it was started"
    from openprogram.host.processes import ProcessStore
    from openprogram.host.processes.store import public_record
    record = public_record(ProcessStore().get(started["id"]))
    assert record["page"] == ready["url"] and record["background"], "listed with what the conversation runs"
    web_preview.stop(conversation)
    failing = replace(site, install=web_preview._line([sys.executable, "-c", "raise SystemExit(7)"]))
    ended = web_preview.wait(web_preview.start(failing, report_exit=False, install=True)["id"], 30)
    assert (ended["status"], ended["exit_code"]) == ("failed", 7), "without its packages the server is not started"


def test_windows_powershell_has_no_double_ampersand(monkeypatch):
    assert web_preview._in_turn("npm install", "npm run dev") == "npm install && npm run dev"
    monkeypatch.setattr(web_preview, "_shell_is_powershell", lambda: True)
    line = web_preview._in_turn("npm.cmd install", "npm.cmd run dev")
    assert "&&" not in line and "exit $LASTEXITCODE" in line and line.endswith("; npm.cmd run dev")


def test_previews_started_in_the_app_stop_once_its_windows_are_gone(monkeypatch):
    stopped, finished = [], threading.Event()

    def stop_where(wanted):
        here = web_preview._computer()
        stopped.extend(wanted({"preview": {"app": app, "worker": here}}) for app in (True, False))
        finished.set()

    monkeypatch.setattr(web_preview, "APP_LEFT_SECONDS", 0.01)
    monkeypatch.setattr(web_preview, "_stop_where", stop_where)
    monkeypatch.setattr(web_preview, "_app_open", lambda: True)
    running = [{}]
    monkeypatch.setattr(web_preview, "_live_where", lambda wanted: running)
    web_preview.app_left()
    assert not finished.wait(0.2)
    monkeypatch.setattr(web_preview, "_app_open", lambda: False)
    running.clear()
    web_preview.app_left()
    assert not finished.wait(0.2), "without a preview there is nothing to stop"
    running.append({})
    web_preview.app_left()
    assert finished.wait(5) and stopped == [True, False]
