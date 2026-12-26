"""Which language a person is answered in: who asked, the setting, the computer."""
from __future__ import annotations

import contextvars
import json

import pytest

from openprogram.host._platform import language
from openprogram.interfaces.server import client_language
from openprogram.state.user import language as user_language


@pytest.fixture(autouse=True)
def nobody_told(monkeypatch):
    for name in (*language.ENVIRONMENT, "LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(language, "_system_setting", lambda: "")
    monkeypatch.setattr(language, "_process", "")


def test_the_one_who_asked_counts_before_the_process() -> None:
    assert (language.current(), language.told()) == ("en", "")
    language.use_for_process("zh")
    with language.speaking("en"):
        assert language.tr("Stopped.", "已停止。") == "Stopped."
        with language.speaking("klingon"):
            assert language.current() == "en", "an unknown language changes nothing"
    assert language.tr("Stopped.", "已停止。") == "已停止。"


def test_a_copied_context_keeps_the_language_of_whoever_asked() -> None:
    with language.speaking("zh"):
        copied = contextvars.copy_context()
    assert copied.run(language.current) == "zh" and language.current() == "en"


def test_an_agent_run_answers_the_model_in_english() -> None:
    from openprogram.runtime.agent.loop import hooks

    with language.speaking("zh"):
        entered = hooks.begin_run()
        assert language.current() == "en"
        hooks.end_run(entered)
        assert language.current() == "zh"


@pytest.mark.parametrize(("text", "expected"), [
    ("把报告发给我", "zh"), ("send me the PDF 报告", "zh"), ("send me the report", "en"),
    ("レポートを送って", "en"), ("보고서를 보내줘", "en"), ("42 !", ""), ("", ""),
])
def test_the_language_of_a_text(text: str, expected: str) -> None:
    assert language.of_text(text) == expected


def test_the_computer_the_environment_and_the_setting(monkeypatch) -> None:
    monkeypatch.setattr(language, "_system_setting", lambda: "zh-Hans-CN")
    assert language.system_language() == "zh"
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    assert language.system_language() == "en"
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("LANG", "zh_TW.UTF-8")
    assert language.chosen("auto") == "zh" and language.chosen("en") == "en"
    monkeypatch.setenv("OPENPROGRAM_LANGUAGE", "en")
    assert language.from_environment() == "en"
    monkeypatch.setenv("OPENPROGRAM_LANG", "zh")
    assert language.from_environment() == "zh"


def test_the_setting_replaces_what_the_terminal_interface_kept_for_itself(monkeypatch, tmp_path) -> None:
    config: dict = {}
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: config)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    assert user_language.setting() == "auto" and user_language.of_user() == "en"
    (tmp_path / "cli-config.json").write_text(json.dumps({"theme": "dark", "language": "zh"}), encoding="utf-8")
    assert user_language.setting() == "zh" and user_language.of_user() == "zh"
    config["interface"] = {"language": "auto"}
    assert user_language.setting() == "auto"
    monkeypatch.setenv("OPENPROGRAM_LANG", "zh")
    assert user_language.of_user() == "zh"


@pytest.mark.parametrize(("headers", "expected"), [
    ([(b"cookie", b"a=b; agentic_locale=zh; c=d"), (b"accept-language", b"en")], "zh"),
    ([(b"accept-language", b"zh-CN,zh;q=0.9,en;q=0.8")], "zh"),
    ([(b"accept-language", b"en-US;q=0.5, zh-Hans;q=0.8")], "zh"),
    ([(b"accept-language", b"de-DE,de;q=0.9,en;q=0.3,zh;q=broken")], "en"),
    ([(b"accept-language", b"fr"), (b"cookie", b"not_agentic_locale=zh")], ""),
])
def test_what_a_request_tells(headers, expected: str) -> None:
    assert client_language.of_headers(headers) == expected


def _run(coroutine):
    try:
        coroutine.send(None)
    except StopIteration:
        return
    raise AssertionError("nothing here waits")


def test_a_request_is_answered_and_forwarded_in_its_clients_language() -> None:
    seen: list = []

    async def app(scope, _receive, _send) -> None:
        seen.append((language.current(), dict(scope["headers"])))

    middleware = client_language.ClientLanguageMiddleware(app)
    scope = {"type": "http", "headers": [(b"cookie", b"agentic_locale=zh"), (b"accept-language", b"en")]}
    _run(middleware(scope, None, None))
    _run(middleware({"type": "http", "headers": []}, None, None))
    assert seen[0] == ("zh", {b"cookie": b"agentic_locale=zh", b"accept-language": b"zh"})
    assert scope["headers"][-1] == (b"accept-language", b"zh"), "the middleware outside sees the same request"
    assert seen[1] == ("en", {}) and language.current() == "en"


def test_a_connection_keeps_the_language_it_named_last() -> None:
    class Socket:
        scope = {"headers": [(b"accept-language", b"zh")]}

    socket = Socket()
    assert client_language.of_socket(socket) == "zh"
    command = {"action": "chat", "text": "/knowledge", "language": "en"}
    client_language.note(socket, command)
    assert command == {"action": "chat", "text": "/knowledge"} and client_language.of_socket(socket) == "en"
    client_language.note(socket, {"action": "chat"})
    client_language.note(socket, {"action": "chat", "language": "klingon"})
    assert client_language.of_socket(socket) == "en"
    assert client_language.of_socket(object()) == "", "a stand-in without headers has told nothing"


def test_a_sentence_and_an_error_raised_with_it_carry_the_chinese() -> None:
    refused = ValueError(language.Both("Title cannot be empty", "标题不能为空"))
    kept = language.Both.of(refused)
    assert json.dumps({"error": kept}) == '{"error": "Title cannot be empty"}' and str(refused) == kept
    assert (kept.zh, language.chinese_of(refused), language.chinese_of(ValueError("only English"))) == (
        "标题不能为空", "标题不能为空", "")
    assert language.said(refused) == "Title cannot be empty"
    with language.speaking("zh"):
        assert language.said(refused) == language.said(kept) == "标题不能为空"
        assert language.said("only English") == "only English"


def test_a_stored_command_error_is_worded_for_whoever_reads_it() -> None:
    from openprogram.interfaces.server.ws_errors import in_reader_language, operation_error_frame

    stored = json.loads(json.dumps(operation_error_frame({"action": "chat"}, code="machine_unreachable")["data"]))
    assert in_reader_language(stored) == stored and stored["message"] == "That computer is not connected"
    with language.speaking("zh"):
        assert in_reader_language(stored) == {**stored, "message": "那台电脑没有连接"}
        assert in_reader_language({**stored, "message": "its own words"})["message"] == "its own words"
