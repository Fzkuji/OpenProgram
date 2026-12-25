"""Messages and user pages give commands the reader's system has.

Windows has no ``lsof``, ``brew`` or POSIX shell, and Windows PowerShell 5.1
has no ``&&`` and no ``NAME=value command``.
"""
from __future__ import annotations

import ast
import errno
import html
import re
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(("platform", "end", "find"), [
    ("win32", "taskkill /PID 4242 /F", "netstat -ano"),
    ("linux", "kill 4242", "lsof -iTCP:1455"),
    ("darwin", "kill 4242", "lsof -iTCP:1455"),
])
def test_a_taken_callback_port_names_its_holder_and_how_to_end_it(monkeypatch, platform, end, find):
    from openprogram.host.worker import ports
    from openprogram.models.auth.methods import pkce_oauth

    monkeypatch.setattr(pkce_oauth.sys, "platform", platform)
    taken = OSError(errno.EADDRINUSE, "in use")
    owner = ports.PortOwner(pids=[4242], kind="other", detail="PID 4242: codex login")
    monkeypatch.setattr(ports, "describe_port_owner", lambda _port: owner)
    for said in pkce_oauth._port_refused_reason(1455, taken):  # in English and in Chinese
        assert "PID 4242: codex login" in said and f"`{end}`" in said

    # The Worker holds the port for a sign-in started in the App: nothing tells the user to end it.
    worker = ports.PortOwner(pids=[4242], kind="openprogram", detail="PID 4242: python -m openprogram.host.worker.run")
    monkeypatch.setattr(ports, "describe_port_owner", lambda _port: worker)
    said, said_zh = pkce_oauth._port_refused_reason(1455, taken)
    assert "sign-in" in said and "PID 4242" in said and "kill" not in said
    assert "PID 4242" in said_zh and "kill" not in said_zh

    monkeypatch.setattr(ports, "describe_port_owner", lambda _port: None)
    assert all(find in said for said in pkce_oauth._port_refused_reason(1455, taken))


def test_a_port_windows_reserves_is_not_blamed_on_a_process(monkeypatch):
    from openprogram.host.worker import ports
    from openprogram.models.auth.methods import pkce_oauth

    monkeypatch.setattr(pkce_oauth.sys, "platform", "win32")
    monkeypatch.setattr(ports, "describe_port_owner", lambda _port: None)
    said, _said_zh = pkce_oauth._port_refused_reason(1455, OSError(errno.EACCES, "forbidden"))
    assert "excludedportrange" in said and "process is" not in said


def test_install_hints_name_a_command_of_this_system(monkeypatch):
    import importlib

    from openprogram.interfaces.speech import audio

    agents = importlib.import_module("openprogram.programs.tools.agents.agent.agent.agent")
    monkeypatch.setattr(agents, "_outside_installed", lambda *_a, **_k: False)
    antigravity = agents.outside_helper("antigravity")
    assert "https://antigravity.google" in antigravity
    if sys.platform == "win32":
        assert "| bash" not in antigravity
        assert "winget install Gyan.FFmpeg" in audio.MISSING and "brew" not in audio.MISSING
    else:
        assert "| bash" in antigravity
        assert "brew install ffmpeg" in audio.MISSING


def test_ffmpeg_installed_after_the_worker_started_is_found_on_windows(monkeypatch):
    from openprogram.host._platform import tool_folders
    from openprogram.interfaces.speech import audio

    monkeypatch.setattr(audio.sys, "platform", "win32")
    monkeypatch.setattr(tool_folders, "registry_path", lambda: ["C:/tools/ffmpeg"])
    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"{path}/{name}.exe" if path else None)
    assert audio.ffmpeg() == "C:/tools/ffmpeg/ffmpeg.exe"


def _texts(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def test_no_terminal_message_joins_two_commands():
    files = [*(ROOT / "openprogram/interfaces/cli").rglob("*.py"),
             ROOT / "openprogram/models/providers/catalog/registry.py"]
    joined = re.compile(r"&& (?:npm|openprogram|codex|git|cd|pip|uv)\b")
    assert [str(path) for path in files if any(joined.search(text) for text in _texts(path))] == []


def test_no_text_gives_the_api_key_option_without_a_key():
    """``--api-key`` takes the key as its value; without one the command is refused."""
    bare = re.compile(r"providers (?:login|keys) [^`\n]*--api-key(?![-\w]| +[\w\"'$<])")
    files = [path for path in (ROOT / "openprogram").rglob("*.py") if "--api-key" in path.read_text(encoding="utf-8")]
    wrong = [path for path in files if any(bare.search(text) for text in _texts(path))]
    wrong += [page for page in _user_pages()
              if any(bare.search(html.unescape(block)) for block in _code(page))]
    assert [path.relative_to(ROOT).as_posix() for path in wrong] == []


def _user_pages() -> list[Path]:
    docs = ROOT / "docs"
    return [page for page in sorted(docs.rglob("*.html"))
            if not {"design", "_site", "_static_root"} & set(page.relative_to(docs).parts)]


def _code(page: Path) -> list[str]:
    text = page.read_text(encoding="utf-8")
    return [html.unescape(block) for block in re.findall(r"<code[^>]*>(.*?)</code>", text, re.S)]


def test_a_page_that_sets_a_variable_or_pipes_one_shows_powershell_too():
    assignment = re.compile(r"^\s*(?:export [A-Z_]+=|[A-Z_]{4,}=\S+ openprogram\b|printf .*\| *openprogram\b)", re.M)
    missing = []
    for page in _user_pages():
        code = _code(page)
        if any(assignment.search(block) for block in code) and not any("$env:" in block for block in code):
            missing.append(page.relative_to(ROOT).as_posix())
    assert missing == []


def test_the_help_for_a_key_from_stdin_shows_powershell_too():
    import argparse

    from openprogram.interfaces.cli.commands.providers.parser import add_key_arguments

    parser = argparse.ArgumentParser(prog="x")
    add_key_arguments(parser)
    said = " ".join(parser.format_help().split())
    assert 'printf %s "$KEY" |' in said and "$env:KEY |" in said


def test_a_page_with_the_posix_installer_command_shows_the_windows_one():
    pages = [page for page in _user_pages()
             if "https://openprogram.io/install | sh" in page.read_text(encoding="utf-8")]
    assert pages
    assert [page.name for page in pages
            if "https://openprogram.io/install.ps1" not in page.read_text(encoding="utf-8")] == []
