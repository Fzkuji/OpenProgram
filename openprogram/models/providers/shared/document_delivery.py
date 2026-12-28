"""Native document modality policy, validation, and fallback helpers.

A model declares native document support with ``"document"`` in ``Model.input``
(normalized from ``models.dev``'s ``"pdf"`` modality). Each provider adapter
declares the wire MIME types and inline byte cap it accepts under the
``"documents"`` block of its ``provider.json``, keyed by wire API::

    "documents": {
        "anthropic-messages": {
            "mime_types": ["application/pdf"],
            "max_bytes": 33554432
        }
    }

The user-facing capability switch ``models.document_delivery`` controls whether
eligible PDFs are delivered natively as ``DocumentContent`` blocks (``"auto"``,
the default) or kept strictly as path references read by tools on demand
(``"path_only"``). Whenever a model lacks ``"document"`` input, the API has no
native document wire format, the switch is ``"path_only"``, the MIME type is not
accepted, the file exceeds the provider byte cap, or a sandbox/root read check
fails, callers fall back cleanly to path-only delivery instead of raising.
"""
from __future__ import annotations

import base64
import binascii
import logging
import mimetypes
import os
import re
from pathlib import Path
from typing import Any, Iterable

from openprogram.models.providers.types import DocumentContent, TextContent

_log = logging.getLogger(__name__)

DOCUMENT_MODALITY = "document"
ALLOWED_INPUT_MODALITIES = frozenset({"text", "image", "video", "audio", "document"})
_MODALITY_ALIASES = {"pdf": DOCUMENT_MODALITY}

DEFAULT_DOCUMENT_MIME_TYPES = frozenset({"application/pdf"})
SETTING_KEY = "models.document_delivery"
DELIVERY_AUTO = "auto"
DELIVERY_PATH_ONLY = "path_only"
DELIVERY_MODES = frozenset({DELIVERY_AUTO, DELIVERY_PATH_ONLY})

DOCUMENT_OMITTED = "[document omitted: model does not accept native document input]"
DOCUMENT_PATH_ONLY_NOTE = "[document delivered as path only; read the file with tools]"

#: Per-API fallback limits when a custom/proxy provider speaks one of the
#: known native document wire formats without its own ``provider.json`` entry.
#: A model still must explicitly declare ``"document"`` in ``model.input`` for
#: native delivery to activate.
_API_DOCUMENT_DEFAULTS: dict[str, dict[str, Any]] = {
    "anthropic-messages": {
        "mime_types": ("application/pdf",),
        "max_bytes": 32 * 1024 * 1024,
    },
    "bedrock-converse-stream": {
        "mime_types": ("application/pdf",),
        "max_bytes": 4_718_592,  # 4.5 MiB inline Converse limit
    },
    "google-generative-ai": {
        "mime_types": ("application/pdf",),
        "max_bytes": 20 * 1024 * 1024,
    },
    "gemini-subscription": {
        "mime_types": ("application/pdf",),
        "max_bytes": 20 * 1024 * 1024,
    },
    "openai-responses": {
        "mime_types": ("application/pdf",),
        "max_bytes": 32 * 1024 * 1024,
    },
    "azure-openai-responses": {
        "mime_types": ("application/pdf",),
        "max_bytes": 32 * 1024 * 1024,
    },
}

_BEDROCK_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9\s\-()\[\]]+")
_MULTI_SPACE = re.compile(r"\s{2,}")
_B64_BODY_RE = re.compile(r"^[A-Za-z0-9+/]+$")


def normalize_input_modalities(raw: Iterable[Any] | None) -> list[str]:
    """Normalize a model's input modalities onto ``Model.input`` literals.

    Maps upstream ``"pdf"`` to ``"document"``, filters out unsupported labels,
    preserves order, deduplicates, and defaults to ``["text"]``.
    """
    out: list[str] = []
    seen: set[str] = set()
    for item in raw or ():
        if not isinstance(item, str):
            continue
        mod = item.strip().lower()
        mod = _MODALITY_ALIASES.get(mod, mod)
        if mod in ALLOWED_INPUT_MODALITIES and mod not in seen:
            seen.add(mod)
            out.append(mod)
    return out or ["text"]


def normalize_document_mime(mime_type: str | None, *, filename: str | None = None,
                            raw_head: bytes = b"") -> str:
    """Resolve a clean lowercase MIME type for a document attachment."""
    clean = (mime_type or "").partition(";")[0].strip().lower()
    if clean and clean != "application/octet-stream":
        return clean
    if raw_head.startswith(b"%PDF-"):
        return "application/pdf"
    if filename:
        ext = os.path.splitext(filename)[1].lower()
        if ext == ".pdf":
            return "application/pdf"
        guessed = mimetypes.guess_type(filename)[0]
        if guessed:
            return guessed.partition(";")[0].strip().lower()
    return clean or "application/octet-stream"


def document_delivery_mode() -> str:
    """Read ``models.document_delivery`` (``"auto"`` or ``"path_only"``)."""
    try:
        from openprogram.state.settings import setting_value

        value = str(setting_value(SETTING_KEY) or DELIVERY_AUTO).strip().lower()
        return DELIVERY_PATH_ONLY if value == DELIVERY_PATH_ONLY else DELIVERY_AUTO
    except Exception:
        return DELIVERY_AUTO


def _normalize_spec(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    raw_mimes = raw.get("mime_types")
    if isinstance(raw_mimes, (list, tuple, set, frozenset)):
        mimes = frozenset(
            str(m).partition(";")[0].strip().lower()
            for m in raw_mimes
            if isinstance(m, str) and m.strip()
        )
    else:
        mimes = DEFAULT_DOCUMENT_MIME_TYPES
    try:
        max_bytes = int(raw.get("max_bytes") or 0)
    except (TypeError, ValueError):
        max_bytes = 0
    if max_bytes <= 0 or not mimes:
        return None
    return {"mime_types": mimes, "max_bytes": max_bytes}


def document_delivery_spec(provider: str | None, api: str | None) -> dict[str, Any] | None:
    """Return ``{"mime_types": frozenset[str], "max_bytes": int}`` for ``(provider, api)``.

    Checks the provider's ``provider.json`` ``"documents"`` block first, falling
    back to :data:`_API_DOCUMENT_DEFAULTS` for custom/proxy endpoints speaking
    a known native document API.
    """
    if not api:
        return None
    api_key = str(api).strip().lower()
    if provider:
        from openprogram.models.providers.settings.thinking_spec import provider_json_block

        for dir_name in (str(provider), str(provider).replace("-", "_")):
            block = provider_json_block(dir_name, "documents")
            if isinstance(block, dict):
                if api_key in block:
                    return _normalize_spec(block[api_key])
                return None
    default = _API_DOCUMENT_DEFAULTS.get(api_key)
    return _normalize_spec(default) if default is not None else None


def model_supports_document(model: Any) -> bool:
    """Whether ``model`` declares ``"document"`` input and its API supports it."""
    if model is None:
        return False
    inputs = getattr(model, "input", None) or ()
    if DOCUMENT_MODALITY not in inputs:
        return False
    return document_delivery_spec(
        getattr(model, "provider", None),
        getattr(model, "api", None),
    ) is not None


def max_inline_document_bytes(model: Any | None = None) -> int:
    """Maximum raw byte size allowed for inline document delivery."""
    if model is not None:
        spec = document_delivery_spec(
            getattr(model, "provider", None),
            getattr(model, "api", None),
        )
        if spec is not None:
            return spec["max_bytes"]
    return max(spec["max_bytes"] for spec in _API_DOCUMENT_DEFAULTS.values())


def document_block_reason(
    model: Any,
    *,
    mime_type: str,
    size_bytes: int,
    mode: str | None = None,
) -> str | None:
    """Return ``None`` if a document may be sent natively, else a fallback reason.

    Reasons: ``"disabled"``, ``"unsupported_model"``, ``"unsupported_api"``,
    ``"unsupported_mime"``, ``"invalid_size"``, ``"too_large"``.
    """
    effective_mode = document_delivery_mode() if mode is None else mode
    if effective_mode == DELIVERY_PATH_ONLY:
        return "disabled"
    if size_bytes <= 0:
        return "invalid_size"
    if model is None:
        return "unsupported_model"
    inputs = getattr(model, "input", None) or ()
    if DOCUMENT_MODALITY not in inputs:
        return "unsupported_model"
    spec = document_delivery_spec(
        getattr(model, "provider", None),
        getattr(model, "api", None),
    )
    if spec is None:
        return "unsupported_api"
    norm_mime = (mime_type or "").partition(";")[0].strip().lower()
    if norm_mime not in spec["mime_types"]:
        return "unsupported_mime"
    if size_bytes > spec["max_bytes"]:
        return "too_large"
    return None


def base64_decoded_size(data: str) -> int | None:
    """Validate strict base64 string and return exact decoded byte length without decoding."""
    if not isinstance(data, str) or not data:
        return None
    stripped = data.strip()
    if not stripped:
        return None
    if (
        stripped.isascii()
        and len(stripped) % 4 == 0
        and " " not in stripped
        and "\n" not in stripped
        and "\r" not in stripped
        and "\t" not in stripped
    ):
        pad = 2 if stripped.endswith("==") else (1 if stripped.endswith("=") else 0)
        body = stripped[:-pad] if pad else stripped
        if _B64_BODY_RE.fullmatch(body) is not None:
            return (len(stripped) // 4) * 3 - pad
        return None
    compact = "".join(data.split())
    if not compact or len(compact) % 4 != 0:
        return None
    pad = 2 if compact.endswith("==") else (1 if compact.endswith("=") else 0)
    body = compact[:-pad] if pad else compact
    if _B64_BODY_RE.fullmatch(body) is None:
        return None
    return (len(compact) // 4) * 3 - pad


def _decode_and_sniff(data: str) -> tuple[str, int, bytes] | None:
    if not isinstance(data, str) or not data:
        return None
    compact = "".join(data.split())
    try:
        raw = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw:
        return None
    return compact, len(raw), raw[:16]


def bedrock_document_name(name: str | None) -> str:
    """Sanitize a filename to meet AWS Bedrock Converse document name rules.

    Allows alphanumeric characters, single spaces, hyphens, parentheses, and
    square brackets, capped at 200 characters.
    """
    raw = os.path.basename(name or "")
    stem = os.path.splitext(raw)[0] if raw else ""
    if raw and not os.path.splitext(raw)[1] and "." in raw:
        stem = raw.rsplit(".", 1)[0]
    cleaned = _BEDROCK_NAME_UNSAFE.sub(" ", stem)
    cleaned = _MULTI_SPACE.sub(" ", cleaned).strip()
    return (cleaned[:200].strip() or "document")


def build_document_block(
    *,
    data: str | None = None,
    path: str | os.PathLike | None = None,
    mime_type: str = "",
    filename: str | None = None,
    title: str | None = None,
    cache_control: dict | None = None,
    model: Any = None,
    require_model: bool = True,
    readable_roots: Iterable[Path] | None = None,
    sandbox_check: bool = True,
    mode: str | None = None,
) -> tuple[DocumentContent | None, str | None]:
    """Build a validated :class:`DocumentContent` block, or ``(None, reason)``.

    Never raises for unsupported models, disabled delivery, disallowed MIME
    types, oversized files, invalid base64, or sandbox/root rejections — callers
    fall back cleanly to path-only delivery.
    """
    effective_mode = document_delivery_mode() if mode is None else mode
    if effective_mode == DELIVERY_PATH_ONLY:
        return None, "disabled"

    display_name = (filename or title or "").strip() or None
    if path is not None and not data:
        path_str = str(path)
        if sandbox_check:
            from openprogram.host.sandbox import validate_read_path

            violation = validate_read_path(path_str)
            if violation:
                _log.warning("skipping native document block (%s): %s", path_str, violation)
                return None, "sandbox_denied"
        resolved = Path(os.path.expanduser(path_str))
        if readable_roots is not None:
            from openprogram.state.attachments import resolve_within

            allowed = resolve_within(resolved, readable_roots)
            if allowed is None:
                _log.warning("skipping native document block outside readable roots: %s", path_str)
                return None, "outside_roots"
            resolved = allowed
        if not display_name:
            display_name = resolved.name or None
        try:
            st = resolved.stat()
        except OSError:
            return None, "unreadable"
        if not resolved.is_file():
            return None, "not_a_file"
        size_bytes = st.st_size
        # Check size against provider/global limit BEFORE reading bytes into memory.
        cap = max_inline_document_bytes(model)
        if size_bytes <= 0:
            return None, "invalid_size"
        if size_bytes > cap:
            return None, "too_large"
        try:
            raw = resolved.read_bytes()
        except OSError:
            return None, "unreadable"
        resolved_mime = normalize_document_mime(
            mime_type, filename=display_name, raw_head=raw[:16]
        )
        if model is None and not require_model:
            if resolved_mime not in DEFAULT_DOCUMENT_MIME_TYPES:
                return None, "unsupported_mime"
            if len(raw) > cap:
                return None, "too_large"
        else:
            reason = document_block_reason(
                model, mime_type=resolved_mime, size_bytes=len(raw), mode=effective_mode
            )
            if reason is not None:
                return None, reason
        if resolved_mime == "application/pdf" and not raw.startswith(b"%PDF-"):
            return None, "invalid_pdf"
        encoded = base64.b64encode(raw).decode("ascii")
        return (
            DocumentContent(
                type="document",
                data=encoded,
                mime_type=resolved_mime,
                title=title or display_name,
                filename=display_name,
                cache_control=cache_control,
            ),
            None,
        )

    if not isinstance(data, str) or not data:
        return None, "missing_data"
    # Fast upper-bound pre-check before decoding large strings.
    cap = max_inline_document_bytes(model)
    max_b64_len = 4 * ((cap + 2) // 3)
    if len("".join(data.split())) > max_b64_len:
        return None, "too_large"
    decoded = _decode_and_sniff(data)
    if decoded is None:
        return None, "invalid_base64"
    compact, size_bytes, raw_head = decoded
    resolved_mime = normalize_document_mime(
        mime_type, filename=display_name, raw_head=raw_head
    )
    if model is None and not require_model:
        if resolved_mime not in DEFAULT_DOCUMENT_MIME_TYPES:
            return None, "unsupported_mime"
        if size_bytes > cap:
            return None, "too_large"
    else:
        reason = document_block_reason(
            model, mime_type=resolved_mime, size_bytes=size_bytes, mode=effective_mode
        )
        if reason is not None:
            return None, reason
    if resolved_mime == "application/pdf" and not raw_head.startswith(b"%PDF-"):
        return None, "invalid_pdf"
    return (
        DocumentContent(
            type="document",
            data=compact,
            mime_type=resolved_mime,
            title=title or display_name,
            filename=display_name,
            cache_control=cache_control,
        ),
        None,
    )


def document_allowed_for_model(block: Any, model: Any, *, mode: str | None = None) -> bool:
    """Whether an already-constructed ``DocumentContent`` block can be sent to ``model``."""
    effective_mode = document_delivery_mode() if mode is None else mode
    if effective_mode == DELIVERY_PATH_ONLY:
        return False
    if model is None or DOCUMENT_MODALITY not in (getattr(model, "input", None) or ()):
        return False
    data = getattr(block, "data", None)
    mime = getattr(block, "mime_type", None) or ""
    if not isinstance(data, str) or not data:
        return False
    size = base64_decoded_size(data)
    if size is None:
        return False
    return document_block_reason(model, mime_type=mime, size_bytes=size, mode=effective_mode) is None


def without_unsupported_documents(messages: list[Any], model: Any) -> list[Any]:
    """Replace user ``DocumentContent`` blocks with a short note when ``model``
    cannot accept them, ``models.document_delivery`` is ``"path_only"``, or a
    message's aggregate inline document bytes exceed the provider's cap."""
    mode = document_delivery_mode()
    supports_doc = (
        mode != DELIVERY_PATH_ONLY
        and model is not None
        and DOCUMENT_MODALITY in (getattr(model, "input", None) or ())
    )
    cap = max_inline_document_bytes(model) if supports_doc else 0
    out: list[Any] = []
    for message in messages:
        if getattr(message, "role", None) != "user":
            out.append(message)
            continue
        content = getattr(message, "content", None)
        if not isinstance(content, list):
            out.append(message)
            continue
        changed = False
        used_bytes = 0
        new_blocks: list[Any] = []
        for block in content:
            if not isinstance(block, DocumentContent):
                new_blocks.append(block)
                continue
            reason: str | None = None
            size: int | None = None
            if not supports_doc:
                reason = "disabled" if mode == DELIVERY_PATH_ONLY else "unsupported_model"
            else:
                data = getattr(block, "data", None)
                size = base64_decoded_size(data) if isinstance(data, str) and data else None
                if size is None:
                    reason = "invalid_base64"
                else:
                    reason = document_block_reason(
                        model, mime_type=getattr(block, "mime_type", None) or "",
                        size_bytes=size, mode=mode,
                    )
                    if reason is None and used_bytes + size > cap:
                        reason = "aggregate_too_large"
            if reason is not None:
                label = block.filename or block.title or "document"
                if mode == DELIVERY_PATH_ONLY:
                    note = DOCUMENT_PATH_ONLY_NOTE
                elif reason == "aggregate_too_large":
                    note = (
                        f"[document omitted ({label}): combined document size exceeds "
                        "message limit; read the file with tools]"
                    )
                else:
                    note = f"[document omitted ({label}): model does not accept native document input]"
                new_blocks.append(TextContent(text=note))
                changed = True
            else:
                used_bytes += size or 0
                new_blocks.append(block)
        out.append(message.model_copy(update={"content": new_blocks}) if changed else message)
    return out


__all__ = [
    "ALLOWED_INPUT_MODALITIES",
    "DEFAULT_DOCUMENT_MIME_TYPES",
    "DELIVERY_AUTO",
    "DELIVERY_MODES",
    "DELIVERY_PATH_ONLY",
    "DOCUMENT_MODALITY",
    "DOCUMENT_OMITTED",
    "DOCUMENT_PATH_ONLY_NOTE",
    "SETTING_KEY",
    "base64_decoded_size",
    "bedrock_document_name",
    "build_document_block",
    "document_allowed_for_model",
    "document_block_reason",
    "document_delivery_mode",
    "document_delivery_spec",
    "max_inline_document_bytes",
    "model_supports_document",
    "normalize_document_mime",
    "normalize_input_modalities",
    "without_unsupported_documents",
]
