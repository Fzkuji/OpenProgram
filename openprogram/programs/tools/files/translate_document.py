"""translate_document tool — a Word, PowerPoint, Excel or PDF file in another language, as a new file beside it."""
from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import tempfile
from typing import Any

from openprogram.programs._host.runtime import ToolReturn, function
from openprogram.runtime.permissions import refusal, tool_profiles

NAME = "translate_document"
DESCRIPTION = (
    "Translate a whole Word (.docx), PowerPoint (.pptx), Excel (.xlsx) or PDF file into another language. Writes a new file "
    "beside it (report.de.docx) and leaves the original alone; styles, layout, pictures, tables, links, formulas and numbers "
    "stay. A PDF becomes a Word file. The document goes through the conversation's model in parts, with the person's glossary, "
    "so do not read the file first or translate it yourself. A call that was stopped or failed goes on where it was when it is "
    "called again with the same file and language. For a part of a document use the office-files skill instead."
)


def _paths(file_path: str, language: str, output_path: str) -> tuple[str, str]:
    """``(the file, the new file)`` as absolute paths of the conversation's machine."""
    from ._remote import remote_target, resolve_remote
    from ._translation import TranslationError, new_name

    there = remote_target()
    if there is not None:
        source, error = resolve_remote(file_path, there)
        if source is None:
            raise TranslationError((error or "").removeprefix("Error: "))
        target = output_path and resolve_remote(output_path, there)[0]
        return source, target or new_name(source, language, lambda path: there.stat(path).exists)
    from openprogram.host._platform.filesystem import drive_path, filesystem_path
    from openprogram.state.worktree.path_resolve import resolve_path

    source = resolve_path(drive_path(file_path))[0]
    if not os.path.isabs(source):
        raise TranslationError(f"file_path must be absolute, got {file_path!r}")
    target = resolve_path(drive_path(output_path))[0] if output_path else ""
    if target and not os.path.isabs(target):
        raise TranslationError(f"output_path must be absolute, got {output_path!r}")
    return source, target or new_name(source, language, lambda path: os.path.lexists(filesystem_path(path)))


def _target(args: Mapping[str, Any]) -> list[str]:
    """The file a call writes, for the permission decision."""
    from ._translation import TranslationError

    try:
        return [_paths(str(args.get("file_path") or ""), str(args.get("language") or ""), str(args.get("output_path") or ""))[1]]
    except (TranslationError, OSError, ConnectionError, ValueError):
        return []  # the call itself says what is wrong


tool_profiles.register(NAME, tool_profiles.ToolProfile(
    written_paths=_target,
    file_changes=lambda args: [tool_profiles.FileChange("add", path) for path in _target(args)],
))


@function(name=NAME, description=DESCRIPTION, toolset=["core"], unsafe_in=["plan"], accept_edits_safe=True, path_params={"file_path": "read"}, url_params=[])
def translate_document(file_path: str, language: str, output_path: str = "", glossary: str = "", on_update=None):
    """Translate a document into another language, as a new file.

    Args:
        file_path: Absolute path of the .docx, .pptx, .xlsx or .pdf file.
        language: The language to translate into, as a name or a code, such as "German" or "zh-CN".
        output_path: Absolute path of the new file. Omit it to put it beside the original with the language in its name.
        glossary: Terms with a fixed translation the user gave for this document, one "term = translation" on each line. The user's own glossary in Settings is used anyway.
        on_update: Injected.
    """
    from . import _translation as engine
    from openprogram.state.facts.execution import current_session_id

    try:
        source, target = _paths(file_path, language, output_path)
        if why := engine.unsupported(source):
            return _failed(why)
        there = _there()
        wanted = os.path.splitext(engine.new_name(source, language, lambda _path: False))[1].lower()
        if os.path.splitext(target)[1].lower() != wanted:
            return _failed(f"the translation of this file is a {wanted} file; give output_path that ending")
        if output_path and _exists(there, target):
            return _failed(f"{target} exists already; name another output_path")
        if there is None:
            from openprogram.host._platform.filesystem import past_max_path
            from openprogram.host.sandbox import validate_write_path

            # Said now, and not after every text was translated.
            if violation := validate_write_path(past_max_path(target)):
                raise refusal.sandbox(NAME, violation)
        terms = {**engine.glossary_of(_own_glossary()), **engine.glossary_of(glossary)}
        ask = engine.Asker(engine.models_for(current_session_id()), current_session_id())
        with tempfile.TemporaryDirectory(prefix="openprogram-translated-", ignore_cleanup_errors=True) as folder:
            here = _copy(there, source, folder)
            made = str(Path(folder) / ("made" + os.path.splitext(target)[1].lower()))
            result = engine.translate(here, made, language, ask=ask, glossary=terms, known_as=f"{there.machine if there else ''}:{source}",
                                      progress=_progress(on_update))
            target, said = _publish(there, target, made, None if output_path else lambda: _paths(file_path, language, "")[1])
    except engine.TranslationError as exc:
        return _failed(str(exc))
    except (OSError, ConnectionError) as exc:
        return _failed(f"{type(exc).__name__}: {exc}")
    if said.startswith("Error"):
        return ToolReturn(text=f"{said}\nThe translation is kept: call translate_document again when that is solved, and only the file is written.", is_error=True)
    engine.forget(result)
    return report(result, target)


def _progress(on_update):
    """Puts what is done now into the call's row (``tool_progress`` frames), in both languages of the interface."""
    if on_update is None:
        return lambda _said, _chinese, _done=None: None
    from openprogram.models.providers.types import AgentToolResult

    def tell(said: str, chinese: str, done: int | None = None) -> None:
        amounts = {} if done is None else {"progress": done, "total": 100}
        on_update(AgentToolResult(content=[], details={"progress": {"text": said, "text_zh": chinese, **amounts}}))

    return tell


def report(result, target: str) -> str:
    """What was made and what to look at, in a few lines."""
    by = f" with {', '.join(result.models)}" if result.models else ""
    lines = [f"Translated {result.texts} texts into {result.language}{by}: {target}"]
    if result.terms:
        lines.append("Terms used throughout: " + "; ".join(f"{term} = {new}" for term, new in list(result.terms.items())[:20]))
    if result.left:
        shown = [f"{text[:120]!r} ({why})" for text, why in list(result.left.items())[:10]]
        lines.append(f"{len(result.left)} texts are not translated: " + "; ".join(shown))
    return "\n".join(lines + result.remarks)


def _there():
    from ._remote import remote_target

    return remote_target()


def _own_glossary() -> str:
    from openprogram.state.settings import setting_value

    return str(setting_value("documents.glossary") or "")


def _copy(there, source: str, folder: str) -> str:
    """The file on this computer; one of another machine is copied here."""
    if there is not None:
        info = there.stat(source)
        if not info.exists or info.is_dir:
            raise FileNotFoundError(f"file not found: {source}")
        here = os.path.join(folder, "in" + os.path.splitext(source)[1].lower())
        Path(here).write_bytes(there.read_bytes(source))
        return here
    from openprogram.host._platform.filesystem import filesystem_path, past_max_path
    from openprogram.host.sandbox import validate_read_path

    if violation := validate_read_path(past_max_path(source)):
        raise refusal.sandbox(NAME, violation)
    if not os.path.isfile(filesystem_path(source)):
        raise FileNotFoundError(f"file not found: {source}")
    return source


def _exists(there, path: str) -> bool:
    from openprogram.host._platform.filesystem import filesystem_path

    return there.stat(path).exists if there is not None else os.path.lexists(filesystem_path(path))


def _publish(there, target: str, made: str, another) -> tuple[str, str]:
    """``(its path, what the write said)`` of the new file, in the file history and in the undo of the turn.

    A file that is there already is not replaced: ``another`` names a free
    path, and is None when the caller chose this one.
    """
    if _exists(there, target):
        if another is None:
            return target, f"Error: {target} was made in the meantime by something else; name another output_path"
        target = another()
    if there is not None:
        from ._remote import OnMachine
        from .changing import Change, Refused, carry_out

        try:
            return target, carry_out(OnMachine(there), [Change(target, None, Path(made).read_bytes(), "write")])
        except Refused as exc:
            return target, str(exc)
    from .write import execute

    return target, execute(target, source_path=made)


def _failed(text: str) -> ToolReturn:
    return ToolReturn(text=f"Error: {text}", is_error=True)


__all__ = ["DESCRIPTION", "NAME", "report", "translate_document"]
