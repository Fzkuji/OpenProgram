"""Starting a local model server a call needs (``streaming/local_server.py``), with a fake server program."""
from __future__ import annotations

import asyncio
import os
import socket
import stat
import sys
import textwrap
import time
import urllib.request
from types import SimpleNamespace

import pytest

from openprogram.host._platform.processes import kill_process_tree
from openprogram.models.providers.streaming import local_server

_FAKE_SERVER = textwrap.dedent('''\
    import http.server, sys, time
    port, delay, code = int(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3])
    print("fake server starting", flush=True)
    time.sleep(delay)
    if code:
        print("fake server failed: model not found", flush=True)
        sys.exit(code)
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"data": [{"id": "m"}]}'
            self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a): pass
    http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
''')


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def fake(tmp_path, monkeypatch):
    # An executable, as ``ollama`` is: a shell script running the fake server
    # (a ``#!`` line cannot name an interpreter whose path has spaces).
    script = tmp_path / "fake_server.py"
    script.write_text(_FAKE_SERVER)
    windows = sys.platform == "win32"
    program = tmp_path / ("fake-server.cmd" if windows else "fake-server")
    program.write_text(f'@"{sys.executable}" "{script}" %*\n' if windows else
                       f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    program.chmod(program.stat().st_mode | stat.S_IEXEC)
    port = _free_port()
    config: dict = {}
    monkeypatch.setattr("openprogram.models.providers.settings.config_read.read_providers_config", lambda: config)
    monkeypatch.setattr("openprogram.state.paths.get_logs_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(local_server, "READY_TIMEOUT_S", 10.0)
    local_server.forget_failures()
    started: list = []
    yield SimpleNamespace(program=program, port=port, config=config, base=f"http://127.0.0.1:{port}/v1",
                          logs=tmp_path / "logs", started=started)
    for process in local_server._started.values():
        if process.poll() is None:
            kill_process_tree(process.pid)
            process.wait(5)
    local_server._started.clear()
    local_server.forget_failures()


def _answers(base: str) -> bool:
    try:
        with urllib.request.urlopen(base + "/models", timeout=1) as response:
            return response.status == 200
    except OSError:
        return False


def _model(base: str, provider: str = "ollama"):
    return SimpleNamespace(provider=provider, base_url=base, api="openai-completions", id="m")


def test_off_by_default_starts_nothing(fake):
    fake.config["ollama"] = {"server": {"command": [str(fake.program), str(fake.port), "0", "0"]}}
    assert not local_server.needs_check(_model(fake.base))
    assert local_server.ensure_running_blocking("ollama", fake.base) is False
    assert not local_server._started


def test_starts_the_server_then_the_call_goes_on(fake):
    fake.config["ollama"] = {"server": {"autostart": True,
                                        "command": [str(fake.program), str(fake.port), "0.3", "0"]}}
    began = time.monotonic()
    asyncio.run(local_server.ensure_running(_model(fake.base)))
    assert _answers(fake.base)
    assert time.monotonic() - began < 10
    assert "fake server starting" in (fake.logs / "local-server-ollama.log").read_text()
    # Running now: the next call starts nothing.
    assert local_server.ensure_running_blocking("ollama", fake.base) is False


def test_a_server_already_running_is_left_alone(fake):
    fake.config["ollama"] = {"server": {"autostart": True,
                                        "command": [str(fake.program), str(fake.port), "0", "0"]}}
    assert local_server.ensure_running_blocking("ollama", fake.base) is True
    own = local_server._started["ollama"]
    assert local_server.ensure_running_blocking("ollama", fake.base) is False
    assert local_server._started["ollama"] is own and own.poll() is None


def test_a_failing_start_says_why_and_is_not_retried_at_once(fake):
    fake.config["vllm"] = {"server": {"autostart": True,
                                      "command": f"{fake.program} {fake.port} 0 3"}}
    with pytest.raises(local_server.LocalServerStartError) as first:
        local_server.ensure_running_blocking("vllm", fake.base)
    assert "exited with code 3" in str(first.value) and "model not found" in str(first.value)
    began = time.monotonic()
    with pytest.raises(local_server.LocalServerStartError):
        local_server.ensure_running_blocking("vllm", fake.base)
    assert time.monotonic() - began < 1


def test_a_program_given_by_name_starts(fake, monkeypatch):
    """As ``npx`` is, which is a ``.cmd`` file on Windows."""
    monkeypatch.setenv("PATH", str(fake.program.parent) + os.pathsep + os.environ["PATH"])
    fake.config["vllm"] = {"server": {"autostart": True, "command": f"fake-server {fake.port} 0 0"}}
    assert local_server.ensure_running_blocking("vllm", fake.base) is True
    assert _answers(fake.base)


def test_a_quoted_path_in_the_command_line_starts(fake, tmp_path):
    """``--command`` is one string: a path with blanks is quoted in it."""
    folder = tmp_path / "Program Files"
    folder.mkdir()
    script = folder / "fake server.py"
    script.write_text(_FAKE_SERVER)
    fake.config["llamacpp"] = {"server": {"autostart": True,
                                           "command": f'"{sys.executable}" "{script}" {fake.port} 0 0'}}
    assert local_server.server_settings("llamacpp")[1] == [sys.executable, str(script), str(fake.port), "0", "0"]
    assert local_server.ensure_running_blocking("llamacpp", fake.base) is True
    assert _answers(fake.base)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows command-line rules")
def test_a_windows_command_line_keeps_its_backslashes():
    assert local_server._command_of(r' "C:\Program Files\llama\llama-server.exe" -m C:\models\a.gguf --alias="my model" ') == [
        r"C:\Program Files\llama\llama-server.exe", "-m", r"C:\models\a.gguf", "--alias=my model"]


def test_a_server_that_never_answers_times_out(fake, monkeypatch):
    monkeypatch.setattr(local_server, "READY_TIMEOUT_S", 1.0)
    fake.config["vllm"] = {"server": {"autostart": True,
                                      "command": [str(fake.program), str(fake.port), "30", "0"]}}
    with pytest.raises(local_server.LocalServerStartError, match="did not answer"):
        local_server.ensure_running_blocking("vllm", fake.base)


def test_no_command_and_a_missing_program_are_errors(fake, monkeypatch):
    monkeypatch.setattr(local_server.shutil, "which", lambda name: None)
    fake.config["vllm"] = {"server": {"autostart": True}}
    with pytest.raises(local_server.LocalServerStartError, match="no start command"):
        local_server.ensure_running_blocking("vllm", fake.base)
    local_server.forget_failures()
    fake.config["vllm"] = {"server": {"autostart": True, "command": [str(fake.program) + "-missing"]}}
    with pytest.raises(local_server.LocalServerStartError, match="could not run"):
        local_server.ensure_running_blocking("vllm", fake.base)


def test_default_commands_need_the_program(monkeypatch, tmp_path):
    monkeypatch.setattr(local_server.shutil, "which", lambda name: f"/opt/bin/{name}" if name == "ollama" else None)
    assert local_server.default_command("ollama") == ["/opt/bin/ollama", "serve"]
    assert local_server.default_command("lmstudio") is None
    assert local_server.default_command("vllm") is None


def test_a_remote_address_is_never_started(fake):
    fake.config["ollama"] = {"server": {"autostart": True, "command": [str(fake.program), "1", "0", "0"]}}
    assert local_server.ensure_running_blocking("ollama", "http://192.0.2.7:11434/v1") is False
    assert not local_server._started


def test_cloud_models_are_not_checked(fake):
    assert not local_server.needs_check(_model("https://api.openai.com/v1", provider="openai"))


def test_settings_round_trip(monkeypatch):
    from openprogram.models.providers.settings import storage

    saved: dict = {}

    def update(mutator):
        return mutator(saved)

    monkeypatch.setattr(storage, "_update_providers_cfg", update)
    monkeypatch.setattr(storage, "_read_providers_cfg", lambda: saved)
    view = storage.set_provider_config("ollama", {"server_autostart": True, "server_command": "ollama serve"})
    assert view["server_autostart"] is True and view["server_command"] == "ollama serve"
    assert saved["ollama"]["server"] == {"autostart": True, "command": "ollama serve"}
    assert "error" in storage.set_provider_config("openai", {"server_autostart": True})
    assert "error" in storage.set_provider_config("ollama", {"server_command": 3})


def test_the_call_path_asks_before_its_request(monkeypatch):
    from openprogram.models.providers.streaming import stream as stream_module
    from openprogram.models.providers.types import Context

    async def refuse(model):
        raise local_server.LocalServerStartError("Ollama is not running")

    monkeypatch.setattr(local_server, "ensure_running", refuse)

    class Provider:
        def stream_simple(self, *args, **kwargs):  # pragma: no cover - never reached
            raise AssertionError("the request went out")

    async def consume():
        async for _ in stream_module.stream_simple_with_provider(
                Provider(), _model("http://127.0.0.1:1/v1"), Context(system_prompt="", messages=[])):
            pass

    with pytest.raises(local_server.LocalServerStartError, match="not running"):
        asyncio.run(consume())
