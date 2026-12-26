"""``openprogram translate``: a Word, PowerPoint, Excel or PDF file in another language, as a new file.

The same translation as the ``translate_document`` tool and ``/translate``
(``programs/tools/files/_translation.py``), without a conversation. It shows
how far it is; Ctrl+C ends it, and the same command goes on where it was.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
from typing import Any

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json


def _glossary(given: str) -> dict[str, str]:
    """The terms of ``--glossary``, a file or the terms themselves, added to those in the settings."""
    from openprogram.programs.tools.files import _translation as engine
    from openprogram.state.files.text_encoding import text_or_none
    from openprogram.state.settings import setting_value

    own = engine.glossary_of(setting_value("documents.glossary"))
    if not given:
        return own
    path = Path(given).expanduser()
    if "=" in given and not path.is_file():
        return {**own, **engine.glossary_of(given)}
    text = text_or_none(path) if path.is_file() else None
    if text is None:
        raise engine.TranslationError(tr(f"The glossary {given} is not a text file. Give a file with one `term = translation` on each line.",
                                         f"术语表 {given} 不是文本文件。请提供每行一条 `术语 = 译文` 的文件。"))
    return {**own, **engine.glossary_of(text)}


def _place(made: str, target: str, language: str, source: str, chosen: bool) -> str:
    """Puts the new file at its path, or beside it when another program made a file there meanwhile; its path."""
    from openprogram.host._platform.filesystem import filesystem_path
    from openprogram.programs.tools.files import _translation as engine

    data = Path(made).read_bytes()
    while True:
        try:
            stream = open(filesystem_path(target), "xb")  # noqa: SIM115 - closed below, and removed when it is not whole
        except FileExistsError as exc:
            if chosen:
                raise engine.TranslationError(tr(
                    f"{target} was made in the meantime by something else. Give another file with --output; "
                    "the translation is kept, so only the file is written.",
                    f"翻译期间其他程序创建了 {target}。请用 --output 指定另一个文件；译文已保留，只需重新写入文件。")) from exc
            target = engine.new_name(source, language, lambda path: os.path.lexists(filesystem_path(path)))
            continue
        try:
            with stream:
                stream.write(data)
        except BaseException:
            Path(filesystem_path(target)).unlink(missing_ok=True)
            raise
        return target


def _report_zh(result: Any, target: str) -> str:
    """``report`` in Chinese; that one is also what a model reads."""
    from openprogram.programs.tools.files._translation import reason_zh

    by = f"（使用 {'、'.join(result.models)}）" if result.models else ""
    lines = [f"已将 {result.texts} 段文字翻译成 {result.language}{by}：{target}"]
    if result.terms:
        lines.append("全文统一使用的术语：" + "；".join(f"{term} = {new}" for term, new in list(result.terms.items())[:20]))
    if result.left:
        shown = [f"{text[:120]!r}（{reason_zh(why)}）" for text, why in list(result.left.items())[:10]]
        lines.append(f"{len(result.left)} 段文字没有翻译：" + "；".join(shown))
    return "\n".join(lines + result.remarks_zh)


def cmd_translate(args: Any) -> int:
    from openprogram.host._platform.filesystem import filesystem_path
    from openprogram.interfaces.cli.terminal import Live
    from openprogram.programs.tools.files import _translation as engine
    from openprogram.programs.tools.files.translate_document import report
    from openprogram.state.settings import setting_value

    source = os.path.abspath(os.path.expanduser(args.file))
    language = args.to or str(setting_value("documents.language") or "")
    target = ""
    try:
        if not language:
            raise engine.TranslationError(tr("Say the language: openprogram translate FILE --to German",
                                             "请指定语言：openprogram translate 文件 --to German"))
        engine.language_of(language)
        if not os.path.isfile(filesystem_path(source)):
            raise engine.TranslationError(tr(f"There is no file {source}.", f"没有文件 {source}。"))
        engine.require_supported(source)
        usual = engine.new_name(source, language, lambda path: os.path.lexists(filesystem_path(path)))
        target = os.path.abspath(os.path.expanduser(args.output)) if args.output else usual
        if os.path.splitext(target)[1].lower() != os.path.splitext(usual)[1].lower():
            raise engine.TranslationError(tr(
                f"The translation of this file is a {os.path.splitext(usual)[1]} file; give --output that ending.",
                f"此文件的译文是 {os.path.splitext(usual)[1]} 文件；--output 请使用这个扩展名。"))
        if os.path.lexists(filesystem_path(target)):
            raise engine.TranslationError(tr(f"{target} exists already; name another file with --output.",
                                             f"{target} 已存在；请用 --output 指定另一个文件。"))
        if not os.path.isdir(filesystem_path(os.path.dirname(target))):
            raise engine.TranslationError(tr(f"There is no folder {os.path.dirname(target)}.", f"没有文件夹 {os.path.dirname(target)}。"))
        if not os.access(filesystem_path(os.path.dirname(target)), os.W_OK):
            raise engine.TranslationError(tr(
                f"The folder {os.path.dirname(target)} cannot be written to. Name another file with --output.",
                f"无法写入文件夹 {os.path.dirname(target)}。请用 --output 指定另一个文件。"))
        ask = engine.Asker(engine.models_for(None, args.model or ""))
        glossary = _glossary(args.glossary or "")
        with tempfile.TemporaryDirectory(prefix="openprogram-translated-", ignore_cleanup_errors=True) as folder:
            made = os.path.join(folder, "made" + os.path.splitext(target)[1].lower())
            with Live(stream=sys.stderr) as live:
                result = engine.translate(source, made, language, ask=ask, glossary=glossary, known_as=f":{source}",
                                          progress=lambda text, chinese, _done=None: live.show(tr(text, chinese), timed=False))
            target = _place(made, target, language, source, bool(args.output))
        engine.forget(result)
    except KeyboardInterrupt:
        print(tr("Stopped. What is translated is kept; the same command goes on from there.",
                 "已停止。已翻译的内容会保留；再次运行同一命令即可继续。"), file=sys.stderr)
        return 130
    except (engine.TranslationError, OSError) as exc:
        return emit_error(said(exc), as_json=args.json)
    if args.json:
        emit_json({"file": target, "language": result.language, "texts": result.texts, "models": result.models, "terms": result.terms, "left": result.left, "remarks": result.remarks})
    else:
        print(tr(report(result, target), _report_zh(result, target)))
    return 0


__all__ = ["cmd_translate"]
