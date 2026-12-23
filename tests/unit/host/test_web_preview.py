"""Finding the commands that serve a web project, and reading a server's address."""
from __future__ import annotations

import json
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


def test_previews_started_in_the_app_stop_once_its_windows_are_gone(monkeypatch):
    stopped, finished = [], threading.Event()

    def stop_where(wanted):
        here = web_preview._computer()
        stopped.extend(wanted({"preview": {"app": app, "worker": here}}) for app in (True, False))
        finished.set()

    monkeypatch.setattr(web_preview, "APP_LEFT_SECONDS", 0.01)
    monkeypatch.setattr(web_preview, "_stop_where", stop_where)
    monkeypatch.setattr(web_preview, "_app_open", lambda: True)
    web_preview.app_left()
    assert not finished.wait(0.2)
    monkeypatch.setattr(web_preview, "_app_open", lambda: False)
    web_preview.app_left()
    assert finished.wait(5) and stopped == [True, False]
