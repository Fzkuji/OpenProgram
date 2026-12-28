"""One Chinese word for one thing: the table of docs/reference/design/ui/reader-language.html holds for every pair of texts."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PAGE = ROOT / "docs/reference/design/ui/reader-language.html"
SOURCES = ("apps/web/app", "apps/web/components", "apps/web/lib", "apps/desktop/main", "apps/desktop/shell",
           "apps/cli/src", "apps/mobile/ios/OpenProgram", "openprogram")
HELP = ("scripts/docs_site/reference_zh.json", "openprogram/interfaces/cli/help_zh.json")
BUILT = 600_000                                     # a file as long as this is a bundle

TEXT = r'[furbFURB]{0,2}("(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\])*`)'
#: The English text and its Chinese right after it, in every language of the sources.
PAIR = re.compile(TEXT + r"\s*(?:,|:|, zh:|,\s*zh=|,\s*\w+_zh=)\s*" + TEXT)
CHINESE = re.compile("[\u4e00-\u9fff]")
#: Sessions that are no conversation.
OTHER_SESSION = re.compile("(?:登录|桌面|终端)会话")
#: Told to a model, not to a person.
FOR_A_MODEL = {"openprogram/runtime/agent_registry/builtin_agents.py"}


def _words(english: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:{'|'.join(re.escape(word.strip()) for word in english.split(','))})(?:s|es)?\b", re.I)


def _table() -> list[tuple[re.Pattern[str], str, list[str]]]:
    table = PAGE.read_text(encoding="utf-8").split('id="terms-table"', 1)[1].split("</table>", 1)[0]
    table = re.sub("</?code[^>]*>", "", table)
    rows = re.findall(r'<th scope="row">(.*?)</th><td>(.*?)</td><td>(.*?)</td>', table)
    return [(_words(english), chinese, [word.strip() for word in wrong.split(",")]) for english, chinese, wrong in rows]


def _wrong(english: str, chinese: str, table) -> list[str]:
    meant = [row for row in table if row[0].search(english)]
    if re.search(r"\bproxy\b", english, re.I):
        chinese = chinese.replace("代理", "")
    if re.search(r"\bapprov(?:e|es|ed|ing)\b", english, re.I):
        chinese = chinese.replace("批准", "")
    chinese = OTHER_SESSION.sub("", chinese)
    return [f"{word}, not {right}" for _, right, others in meant for word in others if word in chinese]


def _pairs(text: str):
    at = 0
    while match := PAIR.search(text, at):
        english, chinese = match[1][1:-1], match[2][1:-1]
        paired = CHINESE.search(chinese) and not CHINESE.search(english)
        at = match.end() if paired else match.start() + 1
        if paired:
            yield text.count("\n", 0, match.start(2)) + 1, english, chinese


def _help(entries: dict):
    for english, chinese in entries.items():
        if isinstance(chinese, dict):
            yield from _help(chinese)
        elif isinstance(chinese, str):
            yield english, chinese


def test_a_thing_has_one_chinese_word():
    table = _table()
    assert len(table) >= 6, "the table of terms is not found"
    faults, read = [], 0
    for top in SOURCES:
        for path in (ROOT / top).rglob("*"):
            if (
                path.suffix not in {".ts", ".tsx", ".js", ".py", ".swift"}
                or "node_modules" in path.parts
                or "_frontend" in path.parts
            ):
                continue
            name = path.relative_to(ROOT).as_posix()
            if name in FOR_A_MODEL or not path.is_file() or path.stat().st_size > BUILT:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if not CHINESE.search(text):
                continue
            for line, english, chinese in _pairs(text):
                read += 1
                faults += [f"{name}:{line} {fault}: {chinese}" for fault in _wrong(english, chinese, table)]
    for name in HELP:
        for english, chinese in _help(json.loads((ROOT / name).read_text(encoding="utf-8"))):
            read += 1
            faults += [f"{name} {fault}: {chinese}" for fault in _wrong(english, chinese, table)]
    assert read > 10_000, f"only {read} pairs were found"
    assert not faults, "\n".join(faults)


def test_the_words_of_another_thing_stay():
    table = _table()
    assert _wrong("Open the conversation", "打开会话", table) == ["会话, not 对话"]
    assert not _wrong("Your login session ended", "登录会话已结束", table)
    assert not _wrong("The agent uses a proxy", "Agent 使用代理", table)
    assert not _wrong("Approve what waits for approval", "批准等待审批的操作", table)
