"""``openprogram chat-link``: the link says what was given, within the limit the page has."""
from __future__ import annotations

import io
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from openprogram.interfaces.cli.commands.conversations import chat_link
from openprogram.interfaces.cli.parser import build_parser


def printed(capsys, *argv) -> str:
    assert chat_link.run(build_parser().parse_args(["chat-link", *argv])) == 0
    return capsys.readouterr().out.strip()


def test_the_link_carries_the_message_the_project_and_the_model(capsys):
    link = urlsplit(printed(capsys, "Fix", "a&b=c 你好\n#1", "--project", "My site", "--model", "openai/gpt-5"))
    assert (link.scheme, link.netloc, link.path) == ("openprogram", "new", "")
    assert parse_qs(link.query) == {"message": ["Fix a&b=c 你好\n#1"], "project": ["My site"], "model": ["openai/gpt-5"]}
    assert "+" not in link.query, "a space is written so that every reader takes it for one"
    assert printed(capsys) == "openprogram://new"


def test_a_link_for_the_browser_names_this_computers_page(capsys, monkeypatch):
    from openprogram.operations.worker import lifecycle
    monkeypatch.setattr(lifecycle, "read_worker_port", lambda: None)
    monkeypatch.setattr(lifecycle, "resolve_worker_port", lambda: 18123)
    assert printed(capsys, "hi", "--web") == "http://127.0.0.1:18123/chat?new=1&message=hi"


def test_the_message_is_read_from_standard_input_and_limited(capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("line one\nline two\n"))
    assert parse_qs(urlsplit(printed(capsys, "-")).query)["message"] == ["line one\nline two"]
    args = build_parser().parse_args(["chat-link", "x" * (chat_link.MAX_MESSAGE + 1)])
    assert chat_link.run(args) == 2
    assert "at most 10,000" in capsys.readouterr().err


def test_the_development_app_has_its_own_scheme(capsys, monkeypatch):
    from openprogram.state import paths
    monkeypatch.setattr(paths, "get_active_profile", lambda: "dev")
    assert printed(capsys, "hi") == "openprogram-dev://new?message=hi"


def test_a_link_too_long_for_a_browser_on_windows_is_printed_with_a_warning(capsys):
    args = build_parser().parse_args(["chat-link", "字" * 300])
    assert chat_link.run(args) == 0
    said = capsys.readouterr()
    assert said.out.startswith("openprogram://new?message=%E5%AD%97")
    assert "2,000" in said.err and "--web" in said.err
    assert chat_link.run(build_parser().parse_args(["chat-link", "--web", "字" * 300])) == 0
    assert capsys.readouterr().err == ""


def test_the_page_has_the_same_limit():
    source = Path(chat_link.__file__).parents[5] / "apps/web/lib/chat/chat-link/new-chat-link.ts"
    if not source.exists():
        pytest.skip("installed without the web sources")
    found = re.search(r"MAX_LINK_MESSAGE = ([\d_]+);", source.read_text(encoding="utf-8"))
    assert found and int(found.group(1)) == chat_link.MAX_MESSAGE
