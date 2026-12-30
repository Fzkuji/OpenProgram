"""The language of the command line, decided once when a command starts.

``OPENPROGRAM_LANG`` for one start, else the setting ``interface.language``
(``openprogram language``), else the computer's. It is for what a person reads
on a terminal: output that goes into a file or another program, and every
``--json`` answer, stay English, so nothing that scripts read depends on who
runs them.
"""
from __future__ import annotations

import os
import sys
from typing import Any, Sequence

from openprogram.host._platform import language

SETTING = "interface.language"
_FOR_SCRIPTS = ("--json", "--output-format", "--input-format", "--json-schema")


def _shows_chinese(stream: Any) -> bool:
    try:
        "中文“”，。".encode(getattr(stream, "encoding", None) or "ascii")
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def begin(argv: Sequence[str], *, profile: str | None = None) -> None:
    """Choose the language of this command from its words, before its help or an error is printed.
    ``profile`` is the one whose setting counts, when the words name one."""
    from openprogram.interfaces.cli.terminal import is_tty

    # An option of an agent's own command line follows "--" or a program's name; a mistake here only means English.
    for_scripts = any(word.partition("=")[0] in _FOR_SCRIPTS for word in argv)
    if for_scripts or not is_tty(sys.stdout) or not _shows_chinese(sys.stdout):
        language.use_for_process("en")
        return
    from openprogram.state.paths import get_active_profile, set_active_profile

    active = get_active_profile()
    try:
        if profile:
            set_active_profile(profile)
        from openprogram.state.user.language import of_user

        language.use_for_process(of_user())
    finally:
        if profile:
            set_active_profile(active)


def end_for_scripts(args: Any) -> None:
    """English after all, for an abbreviated ``--json``."""
    if (getattr(args, "json", False)
            or getattr(args, "output_format", None) in ("json", "stream-json")
            or getattr(args, "input_format", None) == "stream-json"):
        language.use_for_process("en")


def cmd_language(args: Any) -> int:
    """``openprogram language [auto|en|zh]``: show or choose it."""
    from openprogram.interfaces.cli import terminal
    from openprogram.interfaces.cli.commands._output import emit_error, emit_json

    if args.language:
        from openprogram.state.settings import set_setting

        result = set_setting(SETTING, args.language)
        if result.get("error"):
            return emit_error(str(result["error"]), as_json=args.json)
    from openprogram.state.user.language import setting as stored

    setting = stored()
    once = language.from_environment()
    shown = once or language.chosen(setting)
    if args.json:
        emit_json({"setting": setting, "language": shown, "environment": once or None, "system": language.system_language()})
        return 0
    if language.told() == "zh" or terminal.is_tty(sys.stdout) and _shows_chinese(sys.stdout):
        language.use_for_process(shown)
    tr = language.tr
    names = {"en": "English", "zh": "中文"}
    said = tr(f"Automatic ({names[language.system_language()]})", f"自动（{names[language.system_language()]}）") if setting == "auto" else names[setting]
    print(tr(f"Language: {said}", f"语言：{said}"))
    if once:
        name = next(name for name in language.ENVIRONMENT if language.code_of(os.environ.get(name)))
        print(tr(f"This start: {names[once]}, by {name}", f"本次启动：{names[once]}（由 {name} 指定）"))
    print(tr("It holds for the command line, the terminal interface and chat channels whose messages do not tell their language.",
             "对命令行、终端界面，以及无法从消息判断语言的聊天渠道有效。"))
    if not args.language:
        print(tr("Change it: openprogram language auto|en|zh", "更改：openprogram language auto|en|zh"))
    return 0


__all__ = ["SETTING", "begin", "cmd_language", "end_for_scripts"]
