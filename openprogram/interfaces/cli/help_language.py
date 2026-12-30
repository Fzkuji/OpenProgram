"""The help of the command line in Chinese.

The parser holds its texts in English. Their Chinese is in ``help_zh.json``,
by the English text, which ``python -m scripts.generators.cli_help_zh`` takes
from the catalogue of the command line reference
(``scripts/docs_site/reference_zh.json``). A text without a translation is
shown in English. Only loaded when help or an error is printed in Chinese.
"""
from __future__ import annotations

import argparse
import json
import re
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterator

from openprogram.interfaces.cli.terminal import cells

#: Beside this file, with every text the parser can print.
FILE = Path(__file__).with_name("help_zh.json")
#: Python's own words in a help text.
_OWN = {
    "positional arguments": "参数",
    "options": "选项",
    "show this help message and exit": "显示此帮助并退出",
    "show program's version number and exit": "显示版本号并退出",
}
#: A row of the list of commands under the help of ``openprogram``: its lead, and what it says.
_ROW = re.compile(r"^(\s{4,}(?:--print \"\.\.\."
                  r"\"|--resume <id>|\(none\)|worker install|[a-z][a-z-]*)?\s{2,})(\S.*)$")

#: Argparse's sentences about a wrong command line.
_ERRORS = (
    (r"the following arguments are required: (.*)", "缺少参数：{0}"),
    (r"one of the arguments (.*) is required", "需要以下参数之一：{0}"),
    (r"unrecognized arguments: (.*)", "无法识别的参数：{0}"),
    (r"(.*): expected one argument", "{0}：需要一个值"),
    (r"(.*): expected at least one argument", "{0}：至少需要一个值"),
    (r"(.*): expected at most one argument", "{0}：最多一个值"),
    (r"(.*): expected (\d+) arguments?", "{0}：需要 {1} 个值"),
    (r"(.*): invalid choice: (.*) \(choose from (.*)\)", "{0}：无效的值 {1}（可选：{2}）"),
    (r"(.*): invalid int value: (.*)", "{0}：{1} 不是整数"),
    (r"(.*): invalid float value: (.*)", "{0}：{1} 不是数字"),
    (r"(.*): invalid \w+ value: (.*)", "{0}：无效的值 {1}"),
    (r"(.*): not allowed with argument (.*)", "{0}：不能与 {1} 同时使用"),
    (r"ambiguous option: (.*) could match (.*)", "选项 {0} 不明确，可能是 {1}"),
    (r"(--\S+) requires (--\S+) or (--\S+)", "{0} 需要与 {1} 或 {2} 一起使用"),
    (r"(--\S+) requires (.*)", "{0} 需要与 {1} 一起使用"),
    (r"--continue and --resume cannot be used together", "--continue 和 --resume 不能同时使用"),
    (r"(--\S+) starts a new conversation: not with --resume or --continue",
     "{0} 会开始新对话，不能与 --resume 或 --continue 同时使用"),
    (r"--private is for the terminal chat and --print", "--private 只用于终端对话和 --print"),
    (r"--max-turns must be a positive integer", "--max-turns 必须是正整数"),
    (r"--max-budget-usd must be a positive number", "--max-budget-usd 必须是正数"),
    (r"--fallback-model requires at least one PROVIDER/MODEL_ID", "--fallback-model 至少需要一个 PROVIDER/MODEL_ID"),
    (r"(--\S+) requires at least one tool name", "{0} 至少需要一个工具名称"),
    (r"--append-system-prompt must not be empty", "--append-system-prompt 不能为空"),
)


@lru_cache(maxsize=1)
def _catalogue() -> dict[str, str]:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def in_chinese(text: str) -> str:
    """The Chinese of one help text, or the text itself."""
    plain = text.strip()
    return _OWN.get(plain) or _catalogue().get(plain) or text


def list_rows(epilog: str) -> list[tuple[str, str]]:
    """The lines of the list of commands as ``(lead, text)``; a heading's lead is its indent."""
    rows = []
    for line in epilog.split("\n"):
        found = _ROW.match(line)
        if found:
            rows.append((found[1], found[2]))
        else:
            text = line.strip()
            rows.append((line[:len(line) - len(line.lstrip())], text))
    return rows


def _epilog(text: str) -> str:
    return "\n".join(lead + (in_chinese(said) if said else "") for lead, said in list_rows(text))


def error_text(message: str) -> str:
    """Argparse's sentence about a wrong command line, in Chinese where it is a known one."""
    for pattern, words in _ERRORS:
        found = re.fullmatch(pattern, message, re.DOTALL)
        if found:
            return words.format(*found.groups())
    return message


# -- Lines measured in terminal cells -------------------------------------------

_WIDE = "\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef“”‘’…—"
_NOT_FIRST = "，。、；：！？）】》”’%…"
_PIECES = re.compile(rf"\s+|[{_WIDE}][{_NOT_FIRST}]*|[^\s{_WIDE}]+[{_NOT_FIRST}]*")


def wrap(text: str, width: int) -> list[str]:
    """``text`` in lines of at most ``width`` cells, broken at blanks and between Chinese characters."""
    lines, line = [], ""
    for piece in _PIECES.findall(" ".join(text.split())):
        if line and cells(line) + cells(piece.rstrip()) > width:
            lines.append(line.rstrip())
            line = ""
        line += piece if line else piece.lstrip()
    return [*lines, line.rstrip()] if line.strip() else lines or [""]


def fit_formatter(formatter: argparse.HelpFormatter) -> argparse.HelpFormatter:
    """Have ``formatter`` break its lines by cells; a text that is printed as it stands stays so."""
    formatter._split_lines = wrap  # type: ignore[method-assign]
    if type(formatter)._fill_text is argparse.HelpFormatter._fill_text:
        formatter._fill_text = lambda text, width, indent: "\n".join(  # type: ignore[method-assign]
            indent + line for line in wrap(text, width - len(indent)))
    return formatter


@contextmanager
def _chinese_texts(parser: argparse.ArgumentParser) -> Iterator[None]:
    """The texts of ``parser`` in Chinese while its help is written."""
    kept: list[tuple[Any, str, Any]] = []

    def replace(owner: Any, name: str, change: Callable[[str], str] = in_chinese) -> None:
        text = getattr(owner, name, None)
        if isinstance(text, str) and text and text != argparse.SUPPRESS:
            kept.append((owner, name, text))
            setattr(owner, name, change(text))

    try:
        replace(parser, "description")
        replace(parser, "epilog", _epilog)
        for group in parser._action_groups:
            replace(group, "title")
            replace(group, "description")
        for action in parser._actions:
            replace(action, "help")
            for choice in getattr(action, "_choices_actions", ()):
                replace(choice, "help")
        yield
    finally:
        for owner, name, text in reversed(kept):
            setattr(owner, name, text)


def _own_usage(text: str) -> str:
    # The same seven cells, so that the lines below stay under the first.
    return "用法： " + text.removeprefix("usage: ") if text.startswith("usage: ") else text


def help_in_chinese(parser: argparse.ArgumentParser, write: Callable[[], str]) -> str:
    """What ``write`` prints of ``parser``, in Chinese."""
    with _chinese_texts(parser):
        return _own_usage(write())


__all__ = ["FILE", "error_text", "fit_formatter", "help_in_chinese", "in_chinese", "list_rows", "wrap"]
