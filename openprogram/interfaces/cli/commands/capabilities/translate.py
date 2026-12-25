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
        raise engine.TranslationError(f"The glossary {given} is not a text file. Give a file with one `term = translation` on each line.")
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
                raise engine.TranslationError(f"{target} was made in the meantime by something else. Give another file with --output; "
                                              "the translation is kept, so only the file is written.") from exc
            target = engine.new_name(source, language, lambda path: os.path.lexists(filesystem_path(path)))
            continue
        try:
            with stream:
                stream.write(data)
        except BaseException:
            Path(filesystem_path(target)).unlink(missing_ok=True)
            raise
        return target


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
            raise engine.TranslationError("Say the language: openprogram translate FILE --to German")
        engine.language_of(language)
        if not os.path.isfile(filesystem_path(source)):
            raise engine.TranslationError(f"There is no file {source}.")
        if why := engine.unsupported(source):
            raise engine.TranslationError(why)
        usual = engine.new_name(source, language, lambda path: os.path.lexists(filesystem_path(path)))
        target = os.path.abspath(os.path.expanduser(args.output)) if args.output else usual
        if os.path.splitext(target)[1].lower() != os.path.splitext(usual)[1].lower():
            raise engine.TranslationError(f"The translation of this file is a {os.path.splitext(usual)[1]} file; give --output that ending.")
        if os.path.lexists(filesystem_path(target)):
            raise engine.TranslationError(f"{target} exists already; name another file with --output.")
        if not os.path.isdir(filesystem_path(os.path.dirname(target))):
            raise engine.TranslationError(f"There is no folder {os.path.dirname(target)}.")
        if not os.access(filesystem_path(os.path.dirname(target)), os.W_OK):
            raise engine.TranslationError(f"The folder {os.path.dirname(target)} cannot be written to. Name another file with --output.")
        ask = engine.Asker(engine.models_for(None, args.model or ""))
        glossary = _glossary(args.glossary or "")
        with tempfile.TemporaryDirectory(prefix="openprogram-translated-", ignore_cleanup_errors=True) as folder:
            made = os.path.join(folder, "made" + os.path.splitext(target)[1].lower())
            with Live(stream=sys.stderr) as live:
                result = engine.translate(source, made, language, ask=ask, glossary=glossary, known_as=f":{source}",
                                          progress=lambda said, _chinese, _done=None: live.show(said, timed=False))
            target = _place(made, target, language, source, bool(args.output))
        engine.forget(result)
    except KeyboardInterrupt:
        print("Stopped. What is translated is kept; the same command goes on from there.", file=sys.stderr)
        return 130
    except (engine.TranslationError, OSError) as exc:
        return emit_error(str(exc), as_json=args.json)
    if args.json:
        emit_json({"file": target, "language": result.language, "texts": result.texts, "models": result.models, "terms": result.terms, "left": result.left, "remarks": result.remarks})
    else:
        print(report(result, target))
    return 0


__all__ = ["cmd_translate"]
