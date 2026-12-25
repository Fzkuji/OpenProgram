"""The command line speaks to a person in their language, and to a script always in English."""
from __future__ import annotations

import io
import json
import sys

import pytest

from openprogram.host._platform import language
from openprogram.interfaces.cli import help_language, terminal
from openprogram.interfaces.cli import language as cli_language
from openprogram.interfaces.cli.parser import build_parser
from scripts.generators import cli_help_zh


class _Terminal(io.StringIO):
    encoding = "utf-8"

    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def chinese_user(monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_LANG", "zh")
    monkeypatch.setattr(language, "_process", "")
    monkeypatch.setattr(terminal, "is_tty", lambda stream: getattr(stream, "isatty", lambda: False)())


def _begin(monkeypatch, *argv: str, out: io.StringIO | None = None) -> str:
    monkeypatch.setattr(sys, "stdout", out or _Terminal())
    cli_language.begin(argv)
    return language.current()


def test_a_terminal_gets_the_persons_language_and_nothing_else_does(monkeypatch) -> None:
    assert _begin(monkeypatch, "status") == "zh"
    assert _begin(monkeypatch, "status", out=io.StringIO()) == "en", "a pipe or a file"
    for words in (["storage", "--json"], ["--print", "x", "--output-format=json"], ["--print", "x", "--output-format", "stream-json"]):
        assert _begin(monkeypatch, *words) == "en", words

    class OldConsole(_Terminal):
        encoding = "cp437"

    assert _begin(monkeypatch, "status", out=OldConsole()) == "en", "a console that cannot show it"


def test_the_help_is_chinese_and_leaves_the_parser_as_it_was(monkeypatch) -> None:
    monkeypatch.setenv("COLUMNS", "100")
    parser = build_parser()
    english = parser.format_help()
    language.use_for_process("zh")
    chinese = parser.format_help()
    assert "用法：" in chinese and "选项" in chinese and "open the chat" not in chinese
    assert "    sessions        管理会话" in chinese, "the names stay in their column"
    assert all(terminal.cells(line) <= 100 for line in chinese.split("命令：")[0].splitlines())
    language.use_for_process("en")
    assert parser.format_help() == english


def test_an_error_in_the_words_is_told_in_chinese(monkeypatch, capsys) -> None:
    language.use_for_process("zh")
    parser = build_parser()
    for words, said in ((["sessions", "list", "--limit", "x"], "不是整数"), (["storage", "clear"], "缺少参数"),
                        (["staus"], "没有命令“staus”"), (["language", "fr"], "无效的值")):
        with pytest.raises(SystemExit) as stopped:
            parser.parse_args(words)
        assert stopped.value.code == 2
        assert said in capsys.readouterr().err, words


def test_every_help_text_has_its_chinese() -> None:
    assert cli_help_zh.missing() == {}, "add them to scripts/docs_site/reference_zh.json"
    assert help_language.FILE.read_text(encoding="utf-8") == cli_help_zh.render(), "run python -m scripts.generators.cli_help_zh"


def test_a_line_breaks_between_characters_but_not_before_a_full_stop() -> None:
    assert help_language.wrap("显示磁盘占用。并清理 openprogram storage 可以删除的内容", 14) == [
        "显示磁盘占用。", "并清理", "openprogram", "storage 可以删", "除的内容"]
    assert help_language.wrap("", 20) == [""]


def test_the_command_shows_and_sets_it(monkeypatch, capsys) -> None:
    kept: list = []
    monkeypatch.setattr("openprogram.state.settings.set_setting", lambda key, value: kept.append((key, value)) or {"applied": "live"})
    monkeypatch.setattr("openprogram.state.user.language.setting", lambda: "auto")
    args = build_parser().parse_args(["language", "zh", "--json"])
    assert cli_language.cmd_language(args) == 0
    told = json.loads(capsys.readouterr().out)
    assert kept == [("interface.language", "zh")] and told["environment"] == "zh" and told["setting"] == "auto"
    monkeypatch.setattr("openprogram.state.settings.set_setting", lambda *_a: {"error": "the disk is full"})
    assert cli_language.cmd_language(args) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "the disk is full"}


def test_the_progress_of_a_printed_run_is_in_the_readers_language(monkeypatch):
    """Its events come from inside the agent's run, which speaks English for the model."""
    from types import SimpleNamespace

    from openprogram.interfaces.cli.print_mode import print_progress

    monkeypatch.setattr("openprogram.interfaces.cli.commands.conversations.targets.short_id", lambda name: name)

    def shown(reader: str) -> str:
        err, out = io.StringIO(), io.StringIO()
        run = SimpleNamespace(model="p/m", ended="completed", execution_id="", session_id="a41c",
                              permission_mode="ask", error_reason=None, private=False)
        with language.speaking(reader):
            progress = print_progress.Progress(run, err=err, out=out, animate=False, stream_answer=False)
        with language.speaking("en"):
            progress.event({"type": "tool_use", "tool": "bash", "tool_call_id": "1", "input": {"command": "npm test"}})
            progress.event({"type": "tool_result", "tool": "bash", "tool_call_id": "1", "result": "ok"})
        with language.speaking(reader):
            progress.finish()
        return err.getvalue()

    assert "Ran npm test" in shown("en") and "Done in" in shown("en")
    assert "已运行 npm test" in shown("zh") and "完成，用时" in shown("zh")
