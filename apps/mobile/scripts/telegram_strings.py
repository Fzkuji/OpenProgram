#!/usr/bin/env python3
"""Telegram's strings in one language, for an app that is not Telegram.

    telegram_strings.py <Telegram's Localizable.strings> <overrides> <output> [<its English one>]

Telegram's licence lets its code be used under another name only: every
"Telegram" in a string's text becomes "OpenProgram". Then the strings in
<overrides> (ios/TelegramKit/Strings.overrides for English,
Strings.zh-Hans.overrides for Chinese, the same `"Key" = "Text";` lines)
replace Telegram's for the same keys: the words for what this app shows in
Telegram's places, such as a project where Telegram has a group.
Keys, their order and everything else stay as Telegram has them. A language
Telegram's translators have not finished lacks some of its English keys: for
those <overrides> holds the text, and it is added at the end.
"""
import re
import sys

ENTRY = re.compile(r'^(\s*"(?P<key>(?:[^"\\]|\\.)*)"\s*=\s*")(?P<value>(?:[^"\\]|\\.)*)(?="\s*;)', re.M)


def renamed(text: str) -> str:
    return text.replace("Telegram", "OpenProgram").replace("TELEGRAM", "OPENPROGRAM")


def main() -> None:
    source, overrides, output, *english = sys.argv[1:]
    with open(overrides, encoding="utf-8") as file:
        replaced = {match["key"]: match["value"] for match in ENTRY.finditer(file.read())}
    seen = set()

    def entry(match: re.Match) -> str:
        key = match["key"]
        seen.add(key)
        return match[1] + replaced.get(key, renamed(match["value"]))

    # A string's text may run over several lines.
    with open(source, encoding="utf-8") as file:
        text = ENTRY.sub(entry, file.read())
    known = set()
    for path in english:
        with open(path, encoding="utf-8") as file:
            known = {match["key"] for match in ENTRY.finditer(file.read())}
    added = [key for key in replaced if key not in seen]
    missing = sorted(set(added) - known)
    if missing:
        sys.exit(f"{overrides} names keys Telegram does not have: " + ", ".join(missing))
    text = text.rstrip("\n") + "\n" + "".join(f'"{key}" = "{replaced[key]}";\n' for key in added)
    with open(output, "w", encoding="utf-8") as file:
        file.write(text)


if __name__ == "__main__":
    main()
