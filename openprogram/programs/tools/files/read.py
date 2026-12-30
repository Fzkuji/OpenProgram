"""read function — read a file from disk and return its contents."""

from __future__ import annotations

import base64
import codecs
import hashlib
import io
import itertools
import logging
import mimetypes
import os
import selectors
import stat
import sys
import time
from typing import Any, Callable

from openprogram.host._platform.filesystem import filesystem_path, past_max_path
from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles
from openprogram.state.files.text_encoding import HEAD_BYTES, UndecodableText, decoded, file_text, holds_text, wide_encoding
from openprogram.state.worktree.path_resolve import resolve_path

_log = logging.getLogger(__name__)


MAX_LINES_DEFAULT = 2000
MAX_LINE_LENGTH = 2000
PDF_PAGES_DEFAULT = 20
PDF_MAX_CHARS = 100_000
FIFO_READ_TIMEOUT_S = 20.0
FIFO_MAX_BYTES = 5 * 1024 * 1024
_MAX_BASELINE_BYTES = 64 * 1024 * 1024
_MAX_TAIL_COUNT_CHARS = 64 * 1024 * 1024
_STREAM_READ_CHUNK_CHARS = 65536
_BINARY_EXTENSIONS = {".docx", ".docm", ".pptx", ".pptm", ".xlsx", ".xlsm", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico"}

_NO_REGION = "Error: region is a part of an image, and {} is not one that can be read"
_MAX_OUTLINE_SIG_CHARS = 80

FILE_UNCHANGED_STUB = (
    "# {shown} (lines {start}-{end} of {total} unchanged since earlier read "
    "in this context; pass force=true to re-read verbatim)"
)

_DESCRIPTION = (
    "Read a file (`file_path` MUST be absolute) with 1-based line numbers: text (<=2000 lines/chars; "
    "unchanged re-reads already in context return a 1-line stub unless `force`), code (`outline` for AST symbols), "
    f"PDF (default {PDF_PAGES_DEFAULT} pages), Office (Word/slides/spreadsheets via `cells`), "
    "images (visual; `region` crops), or binary metadata."
)


def _detect_image_mime(file_path: str) -> str | None:
    """The media type of an image as its first bytes say, for a regular file, or None."""
    from openprogram.models.providers.shared.image_scaling import mime_of
    try:
        st = os.stat(filesystem_path(file_path))
        if not stat.S_ISREG(st.st_mode):
            return None
        with open(filesystem_path(file_path), "rb") as stream:
            return mime_of(stream.read(32))
    except OSError:
        return None


def _read_image(path: str, size: int, data: Callable[[], bytes], region: list[int] | None = None,
                *, shown: str | None = None, warning: str | None = None) -> Any:
    """An image as the model sees it (``image_scaling``), with a line that names the file
    (``shown``, or ``path``, which is what a further read takes). ``size`` is the file's and
    ``data`` reads it. Without an image that can be sent, the line says why."""
    from openprogram.models.providers.shared import image_scaling
    from openprogram.models.providers.types import AgentToolResult, ImageContent, TextContent

    shown = shown or path
    lead = f"{warning}\n" if warning else ""
    try:
        if size > image_scaling.MAX_SOURCE_BYTES:
            raise image_scaling.Unreadable(f"larger than the {image_scaling.MAX_SOURCE_BYTES} bytes that are read")
        raw = data()
        media = image_scaling.mime_of(raw[:32]) or "application/octet-stream"
        image = image_scaling.fit(raw, tuple(region) if region else None)
    except image_scaling.Unreadable as exc:
        if region:
            return f"{lead}Error: {shown}: {exc}"
        media = mimetypes.guess_type(shown)[0] or "application/octet-stream"
        return f"{lead}# {shown} (binary, {size} bytes, {media})\nThe image cannot be shown: {exc}."
    text = f"{lead}# {shown} (binary, {size} bytes, {media})"
    if region:
        part = ", ".join(str(edge) for edge in image.region)
        text = f"{lead}# {shown} (region [{part}] of {image.original[0]}x{image.original[1]} px, {media})"
    note = image_scaling.note(image, path)
    if note:
        text += f"\n{note}"
    return AgentToolResult(content=[
        TextContent(text=text),
        ImageContent(data=base64.b64encode(image.data).decode("ascii"), mime_type=image.mime),
    ])


def _is_pdf(file_path: str) -> bool:
    """PDF by extension, or by the %PDF magic for extensionless files."""
    if file_path.lower().endswith(".pdf"):
        return True
    try:
        st = os.stat(filesystem_path(file_path))
        if not stat.S_ISREG(st.st_mode):
            return False
        with open(filesystem_path(file_path), "rb") as f:
            return f.read(5) == b"%PDF-"
    except OSError:
        return False


def _is_binary(file_path: str) -> bool:
    if os.path.splitext(file_path)[1].lower() in _BINARY_EXTENSIONS:
        return True
    if _detect_image_mime(file_path) is not None:
        return True
    try:
        st = os.stat(filesystem_path(file_path))
        if not stat.S_ISREG(st.st_mode):
            return True
        with open(filesystem_path(file_path), "rb") as stream:
            return not holds_text(stream.read(HEAD_BYTES))
    except OSError:
        return False


def _read_pdf(file_path: str, offset: int, limit: int) -> str:
    """Extract text page by page via pypdf. ``offset``/``limit`` are
    page-based here (1-based first page / page count); a caller leaving
    the line default gets the first PDF_PAGES_DEFAULT pages."""
    try:
        from pypdf import PdfReader
        from pypdf.errors import FileNotDecryptedError
    except ImportError:
        return (
            "Error: PDF reading is unavailable in this installation; "
            "reinstall the complete OpenProgram release."
        )

    try:
        reader = PdfReader(filesystem_path(file_path))
        total = len(reader.pages)
    except FileNotDecryptedError:
        from ._office import PASSWORD
        return f"# {file_path} (PDF)\nIts text cannot be read: {PASSWORD}."
    except Exception as e:
        return f"Error reading {file_path}: {type(e).__name__}: {e}"

    start = max(1, offset) - 1
    pages = PDF_PAGES_DEFAULT if limit == MAX_LINES_DEFAULT else max(1, limit)
    end = min(total, start + pages)
    if start >= total:
        return (f"# {file_path} (PDF, {total} pages)\n"
                f"(empty range: offset {offset} is past the last page)")

    from openprogram.state.store.session.weight import quarters

    chunks: list[str] = []
    chars = 0
    used_q = 0
    # The page's text with its header and note, the numbers at their widest,
    # within one read's weight (``_page_quarters``).
    max_q = _page_quarters() - quarters(
        _pdf_header(file_path, total, total, total) + "\n" + _pdf_note(total))
    truncated_at: int | None = None
    any_text = False
    for i in range(start, end):
        try:
            text = (reader.pages[i].extract_text() or "").strip()
            # pypdf leaves unpaired surrogates behind on math-font
            # glyphs (U+1D4xx split in a broken CMap). A lone
            # surrogate poisons every later utf-8 encode — history
            # persistence and the provider payload both crash on it.
            # errors="replace" turns the bad code points into "?".
            text = text.encode("utf-8", "replace").decode("utf-8")
        except Exception:
            text = ""
        if text:
            any_text = True
        chunk = (f"[page {i + 1}]\n{text}" if text
                 else f"[page {i + 1}]\n(no text on this page)")
        # A page that would take the text past one read's length starts
        # the next read instead; the first page is kept whatever its size.
        joined = len(chunk) + (2 if chunks else 0)
        joined_q = quarters(chunk) + (8 if chunks else 0)
        if chunks and (chars + joined > PDF_MAX_CHARS or used_q + joined_q > max_q):
            truncated_at = i
            break
        chunks.append(chunk)
        chars += joined
        used_q += joined_q

    if not any_text:
        return (f"Error: {file_path}: this PDF has no text layer — pages {start + 1}-{end} "
                f"of {total} contain no extractable text (likely a scanned "
                "image PDF; OCR is required to read it). To see the pages, "
                "draw them as pictures with convert.pages of the office-files "
                "skill and read those.")

    shown_end = truncated_at or end
    body = "\n\n".join(chunks)
    if truncated_at is not None:
        body += _pdf_note(truncated_at)
    return _pdf_header(file_path, start + 1, shown_end, total) + "\n" + body


def _pdf_header(file_path: str, first: int, last: int, total: int) -> str:
    return f"# {file_path} (PDF, pages {first}-{last} of {total}; offset/limit are pages)"


def _pdf_note(truncated_at: int) -> str:
    return (f"\n\n…[truncated at page {truncated_at}: output exceeded "
            f"one read's length — use offset={truncated_at + 1} to continue]")


def _read_fifo_bounded(file_path: str, timeout_s: float | None = None) -> tuple[bool, str]:
    """Read a named pipe (FIFO) with a hard wall-clock bound so an idle or
    writerless pipe (e.g. a locked secrets manager mount) fails instead of
    hanging the turn indefinitely."""
    if not hasattr(os, "O_NONBLOCK"):
        return False, f"Error: {file_path} is a named pipe and cannot be read safely on this platform"
    limit_s = FIFO_READ_TIMEOUT_S if timeout_s is None else max(0.01, float(timeout_s))
    try:
        fd = os.open(file_path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        return False, f"Error reading named pipe {file_path}: {type(exc).__name__}: {exc}"

    chunks: list[bytes] = []
    total_bytes = 0
    eof = False
    capped = False
    sel = selectors.DefaultSelector()
    try:
        sel.register(fd, selectors.EVENT_READ)
        deadline = time.monotonic() + limit_s
        while not eof:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not sel.select(timeout=remaining):
                break
            while True:
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    break
                if not chunk:
                    eof = True
                    break
                room = FIFO_MAX_BYTES - total_bytes
                if room <= 0:
                    capped = True
                    eof = True
                    break
                if len(chunk) > room:
                    chunks.append(chunk[:room])
                    total_bytes += room
                    capped = True
                    eof = True
                    break
                chunks.append(chunk)
                total_bytes += len(chunk)
    except OSError as exc:
        return False, f"Error reading named pipe {file_path}: {type(exc).__name__}: {exc}"
    finally:
        try:
            sel.close()
        finally:
            os.close(fd)

    if not eof:
        return (
            False,
            f"Error: timed out reading named pipe {file_path} after {limit_s:g}s "
            "(no writer — for example, a locked secrets manager).",
        )
    text = b"".join(chunks).decode("utf-8", errors="replace")
    if capped:
        text += f"\n…[named pipe output truncated at {FIFO_MAX_BYTES} bytes]"
    return True, text


def _mark_read_baseline(file_path: str) -> None:
    """Record this file's on-disk state as the agent's read-before-edit
    baseline (Claude-Code-style): a later edit/write validates against
    it so the agent can't clobber a concurrent user change unseen.
    Fingerprints the WHOLE file even on a paged read — the contract is
    about the file changing on disk, not the page. No-op outside a turn.
    """
    try:
        from openprogram.state.store.snapshot import read_tracking as _rt
        _rt.mark_seen(file_path)
    except Exception:
        # The read baseline is bookkeeping; without it a later edit asks for a re-read.
        _log.debug("read baseline not recorded for %s", file_path, exc_info=True)


def _hash_file_sha1(native_path: str) -> tuple[str, int] | None:
    """Stream-compute ``(sha1_hex, byte_size)`` for *native_path*, or ``None`` on error."""
    h = hashlib.sha1()
    size = 0
    try:
        with open(native_path, "rb") as stream:
            while chunk := stream.read(65536):
                h.update(chunk)
                size += len(chunk)
    except OSError:
        return None
    return h.hexdigest(), size


def _stat_key(native_path: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(native_path)
        return st.st_size, st.st_mtime_ns, st.st_ino
    except OSError:
        return None


def _unchanged_stub(
    shown: str,
    start_line: int,
    end_line: int,
    total_lines: int,
    *,
    warning: str | None = None,
) -> str:
    line = FILE_UNCHANGED_STUB.format(shown=shown, start=start_line, end=end_line, total=total_lines)
    return f"{warning}\n{line}" if warning else line


def _outline_unavailable(shown: str, reason: str, *, warning: str | None = None) -> str:
    line = f"# {shown} (outline unavailable: {reason} — call read without outline=true)"
    return f"{warning}\n{line}" if warning else line


def format_outline(
    file_path: str,
    text: str,
    offset: int = 1,
    limit: int = MAX_LINES_DEFAULT,
    *,
    shown: str,
    warning: str | None = None,
) -> str:
    """Format a compact, line-numbered AST symbol outline for *text* of *file_path*."""
    from openprogram.state.code_index import SUPPORTED_OUTLINE_SUFFIXES, extract_file_outline, source_lines
    from openprogram.state.store.session.weight import quarters

    total_lines = len(source_lines(file_path, text))
    lang, symbols, error_note = extract_file_outline(file_path, content=text)
    if lang is None:
        ext = os.path.splitext(file_path)[1].lower() or "<none>"
        supported = ", ".join(SUPPORTED_OUTLINE_SUFFIXES)
        return _outline_unavailable(
            shown,
            f"unsupported file type {ext!r}, {total_lines} lines; supported: {supported}",
            warning=warning,
        )
    if error_note is not None:
        return _outline_unavailable(shown, f"{error_note}, {total_lines} lines", warning=warning)

    filtered = offset > 1 or limit < MAX_LINES_DEFAULT
    range_start = max(1, offset)
    range_end = range_start + max(1, limit) - 1
    if filtered:
        symbols = [
            s for s in symbols
            if (s.end_line or s.line) >= range_start and s.line <= range_end
        ]

    range_note = f", lines {range_start}-{min(total_lines, range_end)}" if filtered else ""
    if not symbols:
        header = f"# {shown} (outline, {total_lines} lines, {lang}{range_note}, 0 symbols — call read without outline=true)"
        return f"{warning}\n{header}" if warning else header

    header = f"# {shown} (outline, {total_lines} lines, {lang}{range_note}, {len(symbols)} symbols)"
    if warning:
        header = f"{warning}\n{header}"

    max_q = _page_quarters()
    used_q = quarters(header) + 1
    rows: list[str] = []
    truncated_at: int | None = None
    for idx, sym in enumerate(symbols):
        s_line = sym.line
        e_line = sym.end_line or s_line
        loc = f"L{s_line}" if e_line <= s_line else f"L{s_line}-L{e_line}"
        depth = sym.qualname.count(".")
        indent = "  " * depth
        sig = sym.signature or ""
        if len(sig) > _MAX_OUTLINE_SIG_CHARS:
            sig = sig[: _MAX_OUTLINE_SIG_CHARS - 2] + "…)"
        row = f"{indent}{loc}  {sym.kind} {sym.qualname}{sig}"
        row_q = quarters(row) + 1
        note_reserve = quarters(f"\n…[{len(symbols) - idx} more symbols omitted; narrow with offset/limit]")
        if rows and used_q + row_q + note_reserve > max_q:
            truncated_at = idx
            break
        rows.append(row)
        used_q += row_q

    body = header + "\n" + "\n".join(rows)
    if truncated_at is not None:
        omitted = len(symbols) - truncated_at
        next_line = symbols[truncated_at].line
        body += f"\n…[{omitted} more symbols omitted; continue with offset={next_line}]"
    return body


def _read_outline(
    file_path: str,
    offset: int,
    limit: int,
    *,
    file_size: int,
    shown: str,
    warning: str | None = None,
) -> str:
    """Decode *file_path* and return its structural AST symbol outline."""
    if file_size > _MAX_BASELINE_BYTES:
        return _outline_unavailable(
            shown,
            f"file exceeds {_MAX_BASELINE_BYTES // (1024 * 1024)} MB outline limit",
            warning=warning,
        )
    native = filesystem_path(file_path)
    try:
        with open(native, "rb") as head:
            first = head.read(HEAD_BYTES)
        wide = wide_encoding(first)
        encoding = wide[0][:6] if wide else "utf-8-sig" if first.startswith(codecs.BOM_UTF8) else "utf-8"
        legacy = _legacy_text(file_path) if encoding == "utf-8" else None
        if legacy:
            text = legacy[0]
        else:
            with open(native, "r", encoding=encoding, errors="replace") as stream:
                text = stream.read()
    except OSError as exc:
        return f"Error reading {file_path}: {type(exc).__name__}: {exc}"
    return format_outline(file_path, text, offset, limit, shown=shown, warning=warning)


def _use_hashline(hashline: bool | None = None, edit_mode: str | None = None) -> bool:
    if hashline is not None:
        return bool(hashline)
    if edit_mode is not None and str(edit_mode).strip():
        return str(edit_mode).strip().lower() == "hashline"
    mod = sys.modules.get("openprogram.programs.tools.files.hashline")
    if mod is not None:
        return mod.is_hashline_enabled()
    return os.environ.get("OPENPROGRAM_EDIT_MODE", "").strip().lower() == "hashline"


def execute(file_path: str,
            offset: int | None = 1,
            limit: int | None = MAX_LINES_DEFAULT,
            region: list[int] | None = None,
            cells: str | None = None,
            outline: bool = False,
            force: bool = False,
            *,
            hashline: bool | None = None,
            edit_mode: str | None = None) -> Any:
    """Read a file and return its contents with line numbers.

    Args:
        file_path: Absolute path.
        offset: 1-based start line/page/slide.
        limit: Max lines (2000) or PDF pages (20).
        region: Image crop [l, t, r, b] px.
        cells: Sheet/range (e.g. "Sheet1!A1:F40").
        outline: AST symbol outline only.
        force: Bypass unchanged-file stub.
    """
    if region is not None and len(region) != 4:
        return "Error: region is [left, top, right, bottom], in pixels of the image"
    # Strict tool schemas represent omitted optional arguments as null.
    # Normalize these pagination defaults before either text or PDF handling.
    offset = 1 if offset is None else offset
    limit = MAX_LINES_DEFAULT if limit is None else limit
    outline = bool(outline)
    force = bool(force)
    use_hashline = _use_hashline(hashline, edit_mode)

    # An SSH conversation reads the remote disk.
    from ._remote import is_mesh_uri, mesh_read, remote_target
    _remote_fs = remote_target()
    from . import _remote
    # A file attached to the conversation is on this computer, wherever the conversation works.
    kept = _remote.kept_here(file_path) if _remote_fs is not None else None
    if kept is not None:
        file_path = kept
    elif _remote_fs is not None:
        return _remote.read(_remote_fs, file_path, offset, limit, region, cells, outline=outline)
    if is_mesh_uri(file_path):
        if region is not None:
            return _NO_REGION.format(file_path)
        return mesh_read(file_path, offset, limit, outline=outline)

    # Worktree-aware resolution: relative paths bind to the active
    # worktree root when one is set; absolute paths outside the
    # worktree get a soft warning but still proceed (D6).
    resolved_path, outside_warning = resolve_path(file_path)
    file_path = resolved_path
    if not os.path.isabs(file_path):
        return f"Error: file_path must be absolute, got {file_path!r}"
    if not os.path.exists(filesystem_path(file_path)):
        try:
            from openprogram.state import attachments as _attachments
            from openprogram.runtime.execution.run_control import get_current_session_id

            session_id = get_current_session_id()
            alias = _attachments.resolve_session_attachment(
                file_path,
                session_id,
                _attachments.readable_roots(session_id),
            )
            if alias is not None:
                file_path = str(alias)
        except Exception:
            # Attachment aliasing is optional; the path is read as given.
            _log.debug("attachment alias unresolved for %s", file_path, exc_info=True)
    from openprogram.host.sandbox import validate_read_path
    violation = validate_read_path(past_max_path(file_path))
    if violation:
        from openprogram.runtime.permissions import refusal
        raise refusal.sandbox("read", violation)
    native = filesystem_path(file_path)
    if not os.path.exists(native):
        return f"Error: file not found: {file_path}"
    if os.path.isdir(native):
        return f"Error: {file_path} is a directory, not a file"

    if region is not None and _detect_image_mime(file_path) is None:
        return _NO_REGION.format(file_path)

    try:
        st = os.stat(native)
    except OSError as exc:
        return f"Error reading {file_path}: {type(exc).__name__}: {exc}"

    if stat.S_ISSOCK(st.st_mode) or stat.S_ISBLK(st.st_mode) or stat.S_ISCHR(st.st_mode):
        return f"Error: {file_path} is a special device or socket, not a readable file"

    if stat.S_ISFIFO(st.st_mode):
        ok, fifo_out = _read_fifo_bounded(file_path)
        if not ok:
            return fifo_out
        if outline:
            return format_outline(file_path, fifo_out, offset, limit, shown=file_path, warning=outside_warning)
        return numbered_page(
            fifo_out.splitlines(), offset, limit,
            shown=file_path, path=file_path, warning=outside_warning,
            hashline=use_hashline)

    from . import _office
    if _office.is_office(file_path, native):
        if outline:
            return _outline_unavailable(file_path, "office document", warning=outside_warning)
        _mark_read_baseline(file_path)
        return _office.read_office(native, st.st_size, offset, limit, cells,
                                   shown=file_path, path=file_path, warning=outside_warning)
    if cells:
        return _office.NO_CELLS.format(file_path)

    if _is_pdf(file_path):
        if outline:
            return _outline_unavailable(file_path, "PDF document", warning=outside_warning)
        _mark_read_baseline(file_path)
        out = _read_pdf(file_path, offset, limit)
        if outside_warning:
            out = f"{outside_warning}\n{out}"
        return out

    if _is_binary(file_path):
        if outline:
            return _outline_unavailable(file_path, "binary file", warning=outside_warning)
        _mark_read_baseline(file_path)
        try:
            info = os.stat(native)
            if not stat.S_ISREG(info.st_mode):
                return f"Error reading {file_path}: not a regular file"
            media_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
        except OSError as exc:
            return f"Error reading {file_path}: {type(exc).__name__}: {exc}"
        if _detect_image_mime(file_path) is not None:
            def data() -> bytes:
                with open(native, "rb") as stream:
                    return stream.read()

            try:
                return _read_image(file_path, info.st_size, data, region, warning=outside_warning)
            except OSError as exc:
                return f"Error reading {file_path}: {type(exc).__name__}: {exc}"
        out = f"# {file_path} (binary, {info.st_size} bytes, {media_type})"
        if outside_warning:
            out = f"{outside_warning}\n{out}"
        return out

    if outline:
        return _read_outline(
            file_path,
            offset,
            limit,
            file_size=st.st_size,
            shown=file_path,
            warning=outside_warning,
        )

    return _read_text_streamed(
        file_path,
        offset,
        limit,
        file_size=st.st_size,
        shown=file_path,
        path=file_path,
        warning=outside_warning,
        force=force,
        hashline=use_hashline,
        hashline_explicit=hashline is True,
    )


def _page_quarters() -> int:
    """How much one read's text may weigh, in quarters (``state.store.session.weight``):
    a page ends before the agent loop's bound (``spill.result_cap``,
    smaller on a model with a small window) would cut it. Guides and
    AGENTS.md files are sent beside the result, not in it, so they take
    nothing from the page."""
    from openprogram.state.store.session.files import spill
    return spill.result_cap() * 4


def _continue_note(shown_end: int, end: int, total: int | str, path: str) -> str:
    return (f"\n\n…[page ends at line {shown_end} of {total}: lines {shown_end + 1}-{end} "
            f"are not shown, to keep one read within its length — use "
            f'offset={shown_end + 1} to continue: read("{path}", offset={shown_end + 1}, '
            f"limit={end - shown_end})]")


def _iter_bounded_lines(stream: Any, keep_chars: int = MAX_LINE_LENGTH + 1):
    """Yield logical lines from *stream* keeping at most *keep_chars* per line.

    Reads fixed-size chunks via ``stream.readline(...)`` so multi-GB files or
    single-line minified dumps never allocate unbounded strings in memory.
    Yields ``(truncated_line_without_newline, raw_chars_read)``.
    """
    buf: list[str] = []
    kept = 0
    line_chars = 0
    while True:
        chunk = stream.readline(_STREAM_READ_CHUNK_CHARS)
        if not chunk:
            if buf or line_chars > 0:
                yield "".join(buf), line_chars
            break
        line_chars += len(chunk)
        ended = chunk.endswith("\n")
        if ended:
            chunk = chunk[:-1]
        if kept < keep_chars and chunk:
            take = chunk[: keep_chars - kept]
            buf.append(take)
            kept += len(take)
        if ended:
            yield "".join(buf), line_chars
            buf.clear()
            kept = 0
            line_chars = 0


_NOT_UTF8 = "[this file is not valid UTF-8 and states no encoding; \ufffd marks what could not be decoded]"


def _is_not_utf8(file_path: str, lines: int) -> bool:
    """Whether decoding the first ``lines`` lines as UTF-8 fails: U+FFFD can also be the file's own text."""
    try:
        with open(filesystem_path(file_path), "r", encoding="utf-8") as f:
            for _ in itertools.islice(_iter_bounded_lines(f), lines):
                pass
    except UnicodeDecodeError:
        return True
    except OSError:
        pass
    return False


def _legacy_text(file_path: str) -> tuple[str, str] | None:
    """``(text, what the model is told)`` of a file that is not UTF-8 and whose encoding is
    declared or is the system's code page. ``None`` for UTF-8 and for an unknown encoding."""
    native = filesystem_path(file_path)
    try:
        utf8 = codecs.getincrementaldecoder("utf-8")()
        with open(native, "rb") as stream:
            while chunk := stream.read(1024 * 1024):
                utf8.decode(chunk)
        utf8.decode(b"", final=True)
        return None
    except UnicodeDecodeError:
        pass
    with open(native, "rb") as stream:
        return legacy_text(stream.read())


def legacy_text(raw: bytes) -> tuple[str, str] | None:
    """:func:`_legacy_text` for bytes known not to be UTF-8."""
    try:
        file = file_text(raw)
    except UndecodableText as exc:
        return (decoded(raw), f"[this file {exc}]") if exc.mixed else None
    if file.declared:
        return file.text, f"[this file is in {file.name}, as it declares; an edit keeps this encoding]"
    note = f"this file is not UTF-8 and states no encoding; it is shown in {file.name}"
    if file.also:
        return file.text, (f"[{note}, the code page of this system. Its bytes fit {' and '.join(file.also)} too, "
                           "so text that looks garbled is in one of these]")
    return file.text, f"[{note}, and an edit keeps this encoding]"


def _compute_line_cap(
    total_display: int | str,
    wide_total: int,
    shown: str,
    path: str,
    warning: str | None,
    max_page_q: int,
) -> tuple[int, int]:
    from openprogram.state.store.session.weight import quarters

    fixed = (quarters(f"# {shown} (lines {wide_total}-{wide_total} of {total_display})\n")
             + (quarters(warning) + 1 if warning else 0)
             + quarters(_continue_note(wide_total, wide_total, total_display, path)))
    budget = max_page_q - fixed
    line_cap = max(80, min(MAX_LINE_LENGTH, (budget - quarters(f"{wide_total:>6}\t…[truncated]")) // 4))
    return budget, line_cap


def _read_text_streamed(
    file_path: str,
    offset: int,
    limit: int,
    *,
    file_size: int,
    shown: str,
    path: str,
    warning: str | None = None,
    force: bool = False,
    hashline: bool = False,
    hashline_explicit: bool = False,
) -> str:
    """Stream text file line-by-line with bounded memory while preserving ``numbered_page`` output."""
    from openprogram.state.store.session.weight import quarters
    from openprogram.state.store.snapshot import read_tracking as _rt

    start = max(1, offset) - 1
    want = max(1, limit)
    max_page_q = _page_quarters()
    native = filesystem_path(file_path)

    # The whole file is the baseline, also of a page. It is recorded before the text is read, so a
    # save in between makes the next edit ask for a new read.
    bounded = file_size <= _MAX_BASELINE_BYTES
    active_session = bounded and _rt.is_active_session()

    # Unchanged-file re-read deduplication: when the active uncompacted branch
    # already holds this exact file hash covering the requested line range at
    # compatible line truncation, emit a cache-safe 1-line stub.
    if active_session and not force and not hashline_explicit:
        prior = _rt.delivered_ranges(file_path)
        if prior:
            hashed = _hash_file_sha1(native)
            if hashed is not None:
                cur_sha1, _cur_size = hashed
                matching_totals = [r.total_lines for r in prior if r.sha1 == cur_sha1 and r.total_lines >= 1]
                if matching_totals:
                    prior_total = matching_totals[-1]
                    _, req_line_cap = _compute_line_cap(
                        prior_total, prior_total, shown, path, warning, max_page_q,
                    )
                    hit = _rt.check_delivered(
                        file_path,
                        cur_sha1,
                        offset=offset,
                        limit=limit,
                        line_cap=req_line_cap,
                        ranges=prior,
                    )
                    if hit is not None:
                        req_start, req_end, hit_total = hit
                        return _unchanged_stub(shown, req_start, req_end, hit_total, warning=warning)

    st_before = _stat_key(native) if active_session else None
    window: list[str] = []
    approx_q = 0
    total = 0
    tail_chars = 0
    total_exact = True

    if bounded:
        _mark_read_baseline(file_path)

    try:
        with open(native, "rb") as head:
            first = head.read(HEAD_BYTES)
        wide = wide_encoding(first)
        # Each of these reads the byte order mark and leaves it out, as edit does.
        encoding = wide[0][:6] if wide else "utf-8-sig" if first.startswith(codecs.BOM_UTF8) else "utf-8"
        legacy = _legacy_text(file_path) if encoding == "utf-8" and bounded else None
        if legacy:
            warning = f"{warning}\n{legacy[1]}" if warning else legacy[1]
        with (io.StringIO(legacy[0], newline=None) if legacy
              else open(native, "r", encoding=encoding, errors="replace")) as f:
            for line_idx, (line_text, raw_chars) in enumerate(_iter_bounded_lines(f, MAX_LINE_LENGTH + 1)):
                total = line_idx + 1
                if line_idx < start:
                    continue
                if len(window) < want and (not window or approx_q <= max_page_q):
                    window.append(line_text)
                    approx_q += quarters(f"{line_idx + 1:>6}\t{line_text[:MAX_LINE_LENGTH]}") + 1
                    continue
                tail_chars += raw_chars
                if tail_chars > _MAX_TAIL_COUNT_CHARS:
                    # Check whether any unread data remains before marking total as lower-bounded.
                    probe = f.read(1)
                    if probe:
                        total_exact = False
                    break
    except Exception as e:
        return f"Error reading {file_path}: {type(e).__name__}: {e}"

    if not wide and not legacy and any("\ufffd" in text for text in window) and _is_not_utf8(file_path, start + len(window)):
        warning = f"{warning}\n{_NOT_UTF8}" if warning else _NOT_UTF8

    if not bounded and total_exact and start == 0 and total <= want:
        _mark_read_baseline(file_path)

    total_display: int | str = total if total_exact else f"{total}+"
    end = min(total, start + want) if total_exact else (start + want)
    wide_total = total if total_exact else max(total, end)

    budget, line_cap = _compute_line_cap(total_display, wide_total, shown, path, warning, max_page_q)

    rows: list[str] = []
    used = 0
    any_line_truncated = False
    format_hl = None
    if hashline:
        from .hashline import format_line as format_hl
    for idx_offset, raw_text in enumerate(window):
        i = start + idx_offset
        if i >= end:
            break
        text = raw_text
        if len(text) > line_cap:
            text = text[:line_cap] + "…[truncated]"
            any_line_truncated = True
        row = format_hl(i + 1, raw_text, display_line=text) if format_hl is not None else f"{i + 1:>6}\t{text}"
        weight = quarters(row) + 1
        if rows and used + weight > budget:
            break
        rows.append(row)
        used += weight

    shown_end = start + len(rows) if rows else (total if total_exact else start)
    header = f"# {shown} (lines {start + 1}-{shown_end} of {total_display})"
    if warning:
        header = f"{warning}\n{header}"
    if not rows:
        return header + "\n(empty range)"

    if active_session and total_exact and st_before is not None and _stat_key(native) == st_before:
        hashed_after = _hash_file_sha1(native)
        if hashed_after is not None and _stat_key(native) == st_before:
            try:
                _rt.mark_delivered(
                    file_path,
                    hashed_after[0],
                    hashed_after[1],
                    start_line=start + 1,
                    end_line=shown_end,
                    total_lines=total,
                    line_cap=line_cap,
                    truncated_lines=any_line_truncated,
                )
            except Exception:
                _log.debug("delivered read range not recorded for %s", file_path, exc_info=True)

    body = header + "\n" + "\n".join(rows)
    if shown_end < end:
        body += _continue_note(shown_end, end, total_display, path)
    return body


def numbered_page(lines: list[str], offset: int, limit: int, *, shown: str,
                  path: str, warning: str | None = None,
                  hashline: bool = False) -> str:
    """Lines ``offset``..``offset+limit-1`` in ``cat -n`` form, as one page.

    The page is contiguous from ``offset``: when the asked range is longer
    than one read may be, it ends on the last whole line that fits and says
    the offset to continue from, so the model reads on from there rather
    than receiving a head and tail with the middle cut out. The header and
    that note are counted in the page's length, and on a page too short
    for a line of ``MAX_LINE_LENGTH`` a line is cut to what fits.
    """
    from openprogram.state.store.session.weight import quarters

    total = len(lines)
    start = max(1, offset) - 1
    end = min(total, start + max(1, limit))
    # The longest header and note this range can have, numbers at their widest.
    fixed = (quarters(f"# {shown} (lines {total}-{total} of {total})\n")
             + (quarters(warning) + 1 if warning else 0)
             + quarters(_continue_note(total, total, total, path)))
    budget = _page_quarters() - fixed
    # A line is cut to what fits however dense its script (4 quarters a
    # character at most).
    line_cap = max(80, min(MAX_LINE_LENGTH, (budget - quarters(f"{total:>6}\t…[truncated]")) // 4))
    rows: list[str] = []
    used = 0
    format_hl = None
    if hashline:
        from .hashline import format_line as format_hl
    for i in range(start, end):
        raw_text = lines[i]
        text = raw_text
        if len(text) > line_cap:
            text = text[:line_cap] + "…[truncated]"
        row = format_hl(i + 1, raw_text, display_line=text) if format_hl is not None else f"{i + 1:>6}\t{text}"
        weight = quarters(row) + 1
        if rows and used + weight > budget:
            break
        rows.append(row)
        used += weight
    shown_end = start + len(rows) if rows else end
    header = f"# {shown} (lines {start + 1}-{shown_end} of {total})"
    if warning:
        header = f"{warning}\n{header}"
    if not rows:
        return header + "\n(empty range)"
    body = header + "\n" + "\n".join(rows)
    if shown_end < end:
        body += _continue_note(shown_end, end, total, path)
    return body


# Explicit resident schema keeps opt-in ``hashline`` / ``edit_mode`` out of the
# default tool prefix (zero prompt-snapshot token regression).
_READ_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "file_path": {"type": "string", "description": "Absolute path."},
        "offset": {"type": "integer", "description": "1-based start line/page/slide."},
        "limit": {"type": "integer", "description": "Max lines (2000) or PDF pages (20)."},
        "region": {"type": "array", "items": {"type": "integer"}, "description": "Image crop [l, t, r, b] px."},
        "cells": {"type": "string", "description": 'Sheet/range (e.g. "Sheet1!A1:F40").'},
        "outline": {"type": "boolean", "description": "AST symbol outline only."},
        "force": {"type": "boolean", "description": "Bypass unchanged-file stub."},
    },
    "required": ["file_path"],
}

# Workflows import ``execute`` as a normal Python function; model tool
# dispatch uses the separately registered ``read`` AgentTool.
read = function(
    name="read",
    accept_edits_safe=True,
    description=_DESCRIPTION,
    parameters=_READ_PARAMETERS,
    toolset=["core", "research"],
    path_params={"file_path": "read"},
)(execute)


# Only this implementation reads without effect: a replacement under the same
# name is not let through as an inspection (``permissions.recovery``).
tool_profiles.register(read.name, tool_profiles.ToolProfile(
    inspects=lambda tool: getattr(tool, "execute", None) is read.execute,
))


__all__ = ["FILE_UNCHANGED_STUB", "execute", "format_outline", "read"]
