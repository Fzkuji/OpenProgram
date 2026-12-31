"""Keeping chat attachments with the conversation and shaping them for dispatch."""
from __future__ import annotations

import logging
import asyncio

from openprogram.host._platform.disk_space import is_disk_full
from openprogram.host._platform.language import Both, chinese_of
from openprogram.state.files.text_encoding import holds_text

from .message_input import MessageRefused

_log = logging.getLogger(__name__)


def _keep(session_id: str, raw: bytes, name: str, media_type: str | None = None):
    """Keep the bytes of an attachment in the conversation's ``files/`` until its message names them; the path."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.record.database import StoreError
    from openprogram.state.store.session.files.held import hold

    try:
        return hold(default_db()._session_dir(session_id), raw, name=name, type=media_type, attached=True)
    except (OSError, StoreError) as exc:
        from openprogram.state import disk_room
        if is_disk_full(exc):
            raise MessageRefused(disk_room.CODE, Both(f"The disk is full, so {name} cannot be saved",
                                                      f"磁盘已满，无法保存 {name}")) from exc
        raise MessageRefused("attachment_refused", Both(f"Cannot save attachment: {name}", f"无法保存附件：{name}")) from exc


def _unreadable(name: str) -> MessageRefused:
    return MessageRefused("attachment_refused", Both(f"Cannot read attachment: {name}", f"无法读取附件：{name}"))


# Hard per-file / per-turn caps. Browser uploads are also frontend-capped
# (image-attach.ts MAX_DOC_BYTES), so these mainly defend non-browser
# sources (future remote channels) and bound the git-workdir blob bloat
# (attachments are committed, so an oversized blob is permanent history).
MAX_ATTACH_MB = 32


MAX_ATTACH_BYTES = MAX_ATTACH_MB * 1024 * 1024


MAX_TURN_ATTACH_BYTES = 64 * 1024 * 1024


# Bytes of head text delivered once, on the turn a file is attached, as a
# first-look preview. The agent pages the rest with its bounded read
# tool — so prompt cost stays O(1) per file regardless of file size.
PREVIEW_CAP = 4096


def _decoded_kind(raw: bytes, name: str) -> str:
    """Classify saved bytes as 'pdf' | 'text' | 'binary' for preview/count."""
    import os
    ext = os.path.splitext(name)[1].lower()
    if ext == ".pdf" or raw[:5] == b"%PDF-":
        return "pdf"
    return "text" if holds_text(raw) else "binary"


def _pdf_count_and_preview(raw: bytes):
    """``("<N> pages", head_preview)`` for a PDF, or ``(None, None)``.

    Page-1 text + a capped per-page first-line outline so the model can
    jump to the relevant page range instead of scanning. Any failure
    (corrupt / encrypted / pypdf missing / slow) degrades to a count-less,
    preview-less mention — the small-file fast path never regresses.
    """
    try:
        import io
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(raw))
        pages = len(reader.pages)
    except Exception:
        return (None, None)
    parts: list[str] = []
    try:
        first = (reader.pages[0].extract_text() or "").strip()
        if first:
            parts.append(first[: PREVIEW_CAP // 2])
    except Exception:
        # The preview just lacks the first-page text.
        _log.debug("PDF first-page text unavailable", exc_info=True)
    outline: list[str] = []
    for i, pg in enumerate(reader.pages[:50]):
        try:
            lines = [ln for ln in (pg.extract_text() or "").splitlines() if ln.strip()]
            head_line = lines[0].strip()[:80] if lines else ""
        except Exception:
            head_line = ""
        outline.append(f"  p{i + 1}: {head_line}")
    if pages > 50:
        outline.append(f"  …({pages - 50} more pages)")
    if outline:
        parts.append("[page outline]\n" + "\n".join(outline))
    preview = ("\n\n".join(parts))[:PREVIEW_CAP] if parts else None
    return (f"{pages} pages", preview)


def _count_and_preview(raw: bytes, kind: str):
    """``(count_str, preview_text)`` for the head preview, per file kind.

    text -> ``('<N> lines', <=PREVIEW_CAP head)``; pdf -> page count +
    outline; binary -> ``(None, None)`` (no text preview — the agent uses
    ``bash`` on the path).
    """
    if kind == "text":
        total = raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0)
        truncated = len(raw) > PREVIEW_CAP
        head = raw[:PREVIEW_CAP].decode("utf-8", errors="replace")
        if truncated:
            head = head + "\n…[truncated — read the path for the rest]"
        return (f"{total} lines", head)
    if kind == "pdf":
        return _pdf_count_and_preview(raw)
    return (None, None)


def _inject_mention(text: str, name: str, dest, count, oversize: bool,
                    size_bytes: int = 0, mime: str = "",
                    source_path: str = "", saved_version: bool = False) -> str:
    """Rewrite this file's path-less ``[attachment: name (meta)]`` mention
    to embed the saved absolute path + (page/line) count — or mark it
    oversize. The count goes INSIDE the captured parens group so the
    single-token invariant holds and the chip / title strip regexes keep
    matching.

    No mention to rewrite (images — the composer emits a preview strip,
    not a mention) → append a complete one built by
    ``attachments.format_marker``, so both branches leave the message
    carrying the exact same lexicon.
    """
    import re
    from openprogram.state.messages import attachment_markers as _att
    marker_name = _att.safe_marker_text(name)
    pat = re.compile(
        r"\[attachment:\s*" + re.escape(marker_name)
        + r"\s*\(([^)\]]*)\)\]"
    )
    if source_path:
        # Only the current payload's provenance can preserve an existing
        # marker. A same-name browser upload has no source_path and must still
        # receive its own saved path.
        for whole, found_name, found_path in _att.find_markers(text):
            encoded = _att.JSON_MENTION_RE.fullmatch(whole)
            if encoded is not None and encoded.group(6):
                continue
            if marker_name != found_name or source_path != found_path:
                continue
            if oversize or dest is None:
                return text
            marker = _att.format_marker(
                marker_name,
                dest if saved_version else source_path,
                size_bytes,
                mime=mime,
                count=count or "",
                preview_path=dest,
            )
            return text.replace(whole, marker, 1)
    if oversize:
        if pat.search(text):
            return pat.sub(
                lambda m: (f"[attachment: {marker_name} ({m.group(1)}, "
                           f"too large >{MAX_ATTACH_MB}MB, not stored)]"),
                text, count=1,
            )
        return (text + f"\n[attachment: {marker_name} "
                       f"(too large >{MAX_ATTACH_MB}MB, not stored)]").strip()
    if pat.search(text):
        marker = _att.format_marker(
            marker_name, dest, size_bytes, mime=mime, count=count or "",
        )
        return pat.sub(lambda _match: marker, text, count=1)
    marker = _att.format_marker(name, dest, size_bytes, mime=mime,
                                count=count or "")
    return (text + "\n" + marker).strip()


def _attachment_name(d: dict, index: int) -> str:
    """Display/on-disk name for one incoming attachment.

    A pasted screenshot arrives with bytes and a media type but no
    filename. Naming it "file" would cost it its extension, and the
    extension is what tells the chip it's an image and the raw endpoint
    what content type to serve — so synthesise one from the media type.
    """
    import mimetypes
    name = (d.get("filename") or "").strip()
    if name:
        return name
    mime = (d.get("media_type") or "").partition(";")[0].strip()
    ext = mimetypes.guess_extension(mime) or ""
    if mime == "image/jpeg":
        ext = ".jpg"      # guess_extension says .jpe, which nothing shows
    stem = "image" if mime.startswith("image/") else "file"
    return f"{stem}-{index}{ext}"


def _persist_attachments(session_id: str, incoming: list, text: str, *, named_here: bool = True) -> str:
    """Keep base64 attachments in the conversation's ``files/`` and return updated ``text``."""
    updated_text, _audio = persist_attachments_with_audio(
        session_id, incoming, text, named_here=named_here,
    )
    return updated_text


def _voice_ingest_prefs() -> tuple[bool, str]:
    """Return ``(auto_transcribe_voice_messages, audio_attachment_mode)``."""
    try:
        from openprogram.state.user.config import read_config
        voice_cfg = read_config().get("voice") or {}
    except Exception:
        voice_cfg = {}
    auto_voice = voice_cfg.get("auto_transcribe_voice_messages")
    auto_voice_bool = True if auto_voice is None else bool(auto_voice)
    mode = str(voice_cfg.get("audio_attachment_mode") or "auto").strip().lower()
    if mode not in ("auto", "transcribe", "native", "path_only"):
        mode = "auto"
    return auto_voice_bool, mode


def _markers(text: str) -> list[tuple[str, str]]:
    from openprogram.state.messages.attachment_markers import find_markers

    return [(whole, path) for whole, _name, path in find_markers(text)]


def client_surface(cmd: dict) -> str:
    """The kind of client a ``chat`` command says it comes from, in lower case."""
    client = cmd.get("client") if isinstance(cmd.get("client"), dict) else {}
    return str(client.get("platform") or client.get("kind") or client.get("name") or "").strip().lower()


def persist_attachments_with_audio(
    session_id: str,
    incoming: list,
    text: str,
    *,
    named_here: bool = True,
    client_surface: str = "",
    kept: list[dict] | None = None,
) -> tuple[str, list[dict]]:
    """Keep base64 attachments in the conversation's ``files/``, embed path
    markers into ``text``, and build initial structured ``audio_attachments``
    records WITHOUT running speech-to-text synchronously.

    Fast disk I/O + header-only duration probing keeps ``chat_ack`` latency
    bounded regardless of audio length or STT engine readiness.

    ``kept`` is given one record for each file: its ``name``, ``type``,
    ``media_type``, ``size``, the ``path`` it is kept at and the path its marker
    names (``named``), which can be the original's.
    """
    import base64
    import hashlib
    from pathlib import Path

    from openprogram.state import audio_attachments as aa

    new_text = text
    turn_bytes = 0
    audio_entries: list[dict] = []
    auto_voice, audio_mode = _voice_ingest_prefs()

    for idx, d in enumerate(incoming, start=1):
        data = d.get("data")
        name = _attachment_name(d, idx)
        if not isinstance(data, str) or len(data) > 4 * ((MAX_ATTACH_BYTES + 2) // 3):
            raise _unreadable(name)
        try:
            raw = base64.b64decode(data, validate=True)
        except (ValueError, TypeError) as exc:
            raise _unreadable(name) from exc
        if len(raw) > MAX_ATTACH_BYTES or (turn_bytes + len(raw)) > MAX_TURN_ATTACH_BYTES:
            raise MessageRefused("attachment_refused", Both(f"Attachment size limit exceeded: {name}",
                                                            f"附件超出大小限制：{name}"))
        turn_bytes += len(raw)

        mime = d.get("original_media_type") or d.get("media_type") or ""
        dest = _keep(session_id, raw, name, mime)
        kind = _decoded_kind(raw, name)
        # Documents are read by tools on demand, never inserted into the prompt.
        count_str = _count_and_preview(raw, "text")[0] if kind == "text" else None
        if d.get("type") == "image":
            from openprogram.models.providers.shared.image_scaling import scope
            # With the path beside it, ``read(path, region=...)`` shows a part in full size.
            count_str = scope(raw)
        raw_source_path = d.get("source_path")
        source_path = raw_source_path if isinstance(raw_source_path, str) else ""
        # Images always belong to the chat as a saved version. A later read
        # must not switch to a modified or removed desktop original.
        before = _markers(new_text) if kept is not None else ()
        new_text = _inject_mention(new_text, name, dest, count_str,
                                   oversize=False, size_bytes=len(raw),
                                   mime=d.get("media_type") or "",
                                   source_path=source_path,
                                   saved_version=d.get("type") == "image")
        if kept is not None:
            named = next((path for whole, path in _markers(new_text) if (whole, path) not in before), str(dest))
            kept.append({"name": name, "type": d.get("type") or "file", "media_type": d.get("media_type") or mime,
                         "size": len(raw), "path": str(dest), "named": named})

        if aa.is_audio_attachment({**d, "filename": name, "media_type": mime}):
            from openprogram.interfaces.speech.audio import probe_duration_ms

            sha = hashlib.sha256(raw).hexdigest()
            client_dur = d.get("duration_ms")
            duration_ms = (
                int(client_dur)
                if isinstance(client_dur, int) and not isinstance(client_dur, bool) and client_dur >= 0
                else probe_duration_ms(Path(dest))
            )
            voice_note = aa.is_voice_note_attachment({**d, "filename": name, "media_type": mime}, user_text=text)
            if voice_note:
                audio_kind = "voice"
                origin = "ios_voice_note" if client_surface == "ios" else "voice_note"
                trust = aa.TRUST_VOICE_NOTE
                initial_status = "pending" if auto_voice else "skipped"
            else:
                audio_kind = "audio"
                origin = f"{client_surface}_upload" if client_surface else "web_upload"
                trust = aa.TRUST_UPLOADED_FILE
                initial_status = "skipped" if audio_mode == "path_only" else "pending"
            audio_entries.append(
                aa.make_audio_attachment(
                    sha256=sha,
                    stored_path=str(dest),
                    filename=name,
                    mime_type=mime or "application/octet-stream",
                    size_bytes=len(raw),
                    duration_ms=duration_ms,
                    kind=audio_kind,
                    origin=origin,
                    trust_level=trust,
                    status=initial_status,
                )
            )

    final_text = files_of_this_computer(session_id, new_text) if named_here else new_text
    return final_text, audio_entries


def files_of_this_computer(session_id: str, text: str) -> str:
    """``text`` with the files it attaches by their path kept in the conversation, when that works on another machine.

    The desktop App and the terminal attach a file by its place on this
    computer. The tools of a conversation on an SSH host look on that host, and
    find what the conversation keeps (``files._remote.kept_here``). A folder, and
    a file above ``MAX_ATTACH_BYTES``, stays at its place, where those tools read
    it: the conversation notes the place (``attachments.ATTACHED_HERE``). A WSL
    distribution reaches this computer's files itself.

    Only for a message of the owner: a limited caller may name a file here, and
    may not read it.
    """
    import os
    from pathlib import Path

    from openprogram.host._platform.filesystem import filesystem_path
    from openprogram.host.machines import MachineError, resolve_for_session
    from openprogram.runtime.conversation.session_settings.workdir import remote_project_folder
    from openprogram.state.attachments import ATTACHED_HERE, kept_file
    from openprogram.state.messages import attachment_markers

    markers = attachment_markers.find_markers(text) if "@json" in text else []
    if not markers:
        return text
    try:
        machine = resolve_for_session(session_id)
    except MachineError:
        return text
    if not machine.remote_files or machine.method == "wsl":
        return text
    project = remote_project_folder(session_id)
    at_their_place: dict[str, bool] = {}
    for marker, name, path in markers:
        if project and path.startswith(project.rstrip("/") + "/") or kept_file(path, session_id):
            continue
        try:
            native = filesystem_path(path)
            if not os.path.isabs(path):
                continue
            if os.path.isdir(native) or os.path.isfile(native) and os.path.getsize(native) > MAX_ATTACH_BYTES:
                at_their_place[path] = True
                continue
            if not os.path.isfile(native):
                continue
            raw = Path(native).read_bytes()
        except OSError:
            continue
        kept = _keep(session_id, raw, name)
        text = text.replace(marker, attachment_markers.format_marker(name, kept, len(raw)), 1)
    if at_their_place:
        from openprogram.runtime.context.session_database import default_db
        default_db().update_session_dict(session_id, ATTACHED_HERE, lambda known: {**known, **at_their_place})
    return text


async def _run_shielded_attachment_io(fn, *args, **kwargs):
    """Run synchronous attachment IO off the event loop without cancelling mid-write."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        try:
            task.result()
        except BaseException:
            _log.debug(
                "attachment worker ended with an error after cancellation", exc_info=True)
        raise


async def _persist_attachments_async(session_id: str, incoming: list,
                                     text: str, *, named_here: bool = True) -> str:
    """Persist one attachment batch without blocking or cancelling its IO."""
    return await _run_shielded_attachment_io(
        _persist_attachments, session_id, incoming, text, named_here=named_here,
    )


async def _persist_attachments_with_audio_async(
    session_id: str,
    incoming: list,
    text: str,
    *,
    named_here: bool = True,
    client_surface: str = "",
    kept: list[dict] | None = None,
) -> tuple[str, list[dict]]:
    """Persist one attachment batch + initial audio metadata without blocking IO."""
    return await _run_shielded_attachment_io(
        persist_attachments_with_audio,
        session_id,
        incoming,
        text,
        named_here=named_here,
        client_surface=client_surface,
        kept=kept,
    )


def _attachments_for_dispatch(incoming: list, *, include_documents: bool = False) -> list | None:
    """The images (and, when ``include_documents`` is True and native delivery
    is enabled, eligible PDF documents) as the turn sends them and history
    keeps them, each in the size the model sees (``image_scaling`` /
    ``document_delivery``), without the web-only source_path.

    The path remains in the user-message marker and is intentionally visible
    to the model; only the duplicate attachment-object metadata is removed.
    Scaling takes a core for up to a second or two: call it off the event loop.
    """
    from openprogram.models.providers.shared.document_delivery import (
        DELIVERY_PATH_ONLY,
        document_delivery_mode,
        max_inline_document_bytes,
        normalize_document_mime,
        base64_decoded_size,
    )
    from openprogram.models.providers.shared.image_scaling import Unreadable, fit_attachment

    dispatched = []
    doc_mode = document_delivery_mode() if include_documents else DELIVERY_PATH_ONLY
    doc_cap = max_inline_document_bytes() if doc_mode != DELIVERY_PATH_ONLY else 0
    for index, item in enumerate(incoming, start=1):
        kind = item.get("type")
        if kind == "image":
            try:
                fitted, _ = fit_attachment({key: value for key, value in item.items() if key != "source_path"})
            except Unreadable as exc:
                name = _attachment_name(item, index)
                raise MessageRefused("attachment_refused", Both(f"Cannot read image {name}: {exc}",
                                                                f"无法读取图片 {name}：{chinese_of(exc) or exc}")) from exc
            dispatched.append(fitted)
        elif include_documents and kind == "document" and doc_mode != DELIVERY_PATH_ONLY:
            data = item.get("data")
            if not isinstance(data, str) or not data:
                continue
            name = _attachment_name(item, index)
            mime = normalize_document_mime(item.get("media_type"), filename=name)
            if mime != "application/pdf":
                continue
            decoded_size = base64_decoded_size(data)
            if decoded_size is None or decoded_size <= 0 or decoded_size > doc_cap:
                continue
            # Check PDF magic prefix without retaining decoded bytes.
            import base64
            compact = "".join(data.split())
            head = base64.b64decode(compact[:16]) if len(compact) >= 16 else base64.b64decode(compact)
            if not head.startswith(b"%PDF-"):
                continue
            dispatched.append({
                "type": "document",
                "data": compact,
                "media_type": mime,
                "filename": name,
            })
        # Any other file type stays path-only in the message text for tools.
    return dispatched or None


def _save_steer_images(session_id: str, images: list) -> list[dict]:
    """Keep the model copies of a steer's images with the conversation's
    files; the durable command records their paths, never the bytes."""
    import base64

    saved = []
    for index, image in enumerate(images, start=1):
        media_type = image.get("media_type") or "image/png"
        name = _attachment_name({"media_type": media_type, **image}, index)
        try:
            raw = base64.b64decode(image.get("data") or "", validate=True)
        except (ValueError, TypeError) as exc:
            raise _unreadable(name) from exc
        saved.append({"path": str(_keep(session_id, raw, name, media_type)), "media_type": media_type})
    return saved


async def prepare_steer_payload(session_id: str, payload: dict) -> dict:
    """Shape a steer that carries attachments the way a sent message is:
    every file kept with the conversation and named by path in the text,
    images also kept for the model at the next safe point."""
    incoming = payload["attachments"]
    text = await _persist_attachments_async(session_id, incoming, payload.get("message") or "")
    prepared = {"message": text}
    images = await asyncio.to_thread(_attachments_for_dispatch, incoming)
    if images:
        prepared["images"] = await asyncio.to_thread(_save_steer_images, session_id, images)
    return prepared
