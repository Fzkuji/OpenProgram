"""Token estimation for context budgeting.

Three-tier strategy:

1. Provider-reported usage (when available) — the truth. Recorded on
   each assistant message via ``messages.input_tokens`` /
   ``output_tokens``. Used to seed estimates for the current branch
   when we have a turn or two of history.

2. Tiktoken (when installed and the model's tokenizer family is
   covered) — close to truth, sub-millisecond per call.

3. Character heuristic — last-resort. Different ratio for CJK vs ASCII
   so a 60K-char Chinese conversation doesn't look the same size as a
   60K-char English one (it's roughly 4x more tokens).

The estimator is intentionally pluggable: every function takes a
``model`` so callers can route to provider-specific paths if needed
(e.g. Anthropic's ``count_tokens`` endpoint when we want the
authoritative figure for a cache decision).
"""
from __future__ import annotations

import threading
import time
from typing import Any


# Per-message overhead — every LLM API charges a few tokens for
# role markers / message-boundary tokens. Conservative.
_PER_MESSAGE_OVERHEAD = 4

# An image counts as ~1568 tokens for OpenAI vision at 1024x1024, ~1600
# for Anthropic. Pick a single conservative figure rather than a
# per-resolution formula because we'd need to actually decode the
# base64 to know dimensions, which is expensive on the hot path.
_PER_IMAGE_TOKENS = 1600

# Conservative byte-to-token estimate for PDF documents so large PDFs trigger
# compaction instead of appearing as 0 tokens.
_PDF_BYTES_PER_TOKEN = 16
_PDF_MIN_TOKENS = _PER_IMAGE_TOKENS
_PDF_MAX_TOKENS = 200_000


def _document_tokens(data_b64: Any, size_bytes: Any = None) -> int:
    """Estimate tokens for an inline PDF document without decoding multi-MB base64."""
    raw_bytes = 0
    if isinstance(size_bytes, (int, float)) and not isinstance(size_bytes, bool) and size_bytes > 0:
        raw_bytes = int(size_bytes)
    elif isinstance(data_b64, str) and data_b64:
        ws = data_b64.count("\n") + data_b64.count("\r") + data_b64.count(" ") + data_b64.count("\t")
        compact_len = max(0, len(data_b64) - ws)
        tail = data_b64.rstrip()
        pad = 2 if tail.endswith("==") else (1 if tail.endswith("=") else 0)
        raw_bytes = max(0, (compact_len * 3) // 4 - pad)
    if raw_bytes <= 0:
        return _PDF_MIN_TOKENS
    return min(_PDF_MAX_TOKENS, max(_PDF_MIN_TOKENS, raw_bytes // _PDF_BYTES_PER_TOKEN))


def _is_cjk(ch: str) -> bool:
    """Cheap heuristic: is this character in a CJK range?"""
    if not ch:
        return False
    o = ord(ch)
    # CJK Unified Ideographs (basic + ext A) + Hiragana + Katakana +
    # Hangul. Covers the vast majority of Chinese / Japanese / Korean
    # without dragging in every minority script.
    return (
        0x3040 <= o <= 0x30FF or   # Hiragana / Katakana
        0x3400 <= o <= 0x4DBF or   # CJK Ext-A
        0x4E00 <= o <= 0x9FFF or   # CJK Unified
        0xAC00 <= o <= 0xD7AF      # Hangul syllables
    )


def _char_estimate(text: str) -> int:
    """Char-based fallback. CJK ≈ 1 char/token, ASCII ≈ 4 chars/token.

    We classify the WHOLE STRING at once (sampling a few chars) rather
    than per-char to keep this cheap. Mixed prose (Chinese with code
    blocks) lands somewhere in between, which is fine — we conservatively
    bias toward CJK when ANY of the sample is CJK.
    """
    if not text:
        return 0
    n = len(text)
    # Sample 16 evenly-spaced chars; if any are CJK, treat as CJK-heavy.
    sample_step = max(1, n // 16)
    cjk_hits = sum(1 for ch in text[::sample_step] if _is_cjk(ch))
    if cjk_hits >= 4:
        # CJK-heavy: ~1.3 char/token (a tad less than 1:1 because
        # punctuation + spaces still tokenize cheaply)
        return int(n / 1.3)
    return int(n / 3.8)  # ASCII: ~3.8 chars/token typical English prose


try:
    import tiktoken  # type: ignore[import-not-found]  # noqa: F401
    _HAS_TIKTOKEN = True
except ImportError:
    _HAS_TIKTOKEN = False


_ENCODING_LOCK = threading.Lock()
_ENCODING: Any = None


def _get_encoding():
    global _ENCODING
    if _ENCODING is None and _HAS_TIKTOKEN:
        with _ENCODING_LOCK:
            if _ENCODING is None:
                from openprogram.state.tokenizer import o200k

                _ENCODING = o200k()
    return _ENCODING


def _tiktoken_count(text: str, model_family: str | None = None) -> int | None:
    """Try tiktoken first. Returns None if unavailable."""
    if not _HAS_TIKTOKEN or not text:
        return None
    try:
        # cl100k_base is GPT-4 / GPT-3.5; o200k_base is GPT-4o / GPT-5.
        # We don't have model.tokenizer_family in the registry — pick
        # the GPT-5-era one because that's what most modern API models
        # share, and the count is within ~10% of any other modern BPE.
        enc = _get_encoding()
        if enc is None:
            return None
        return len(enc.encode(text, disallowed_special=()))
    except Exception:
        return None


#: Counts already made, by a text's length and hash. A conversation's
#: messages are counted again on every open, every turn and every compaction
#: check, and encoding them is nearly all of that work (0.3 s of 0.5 s to
#: open a long conversation). The texts themselves are not kept.
_COUNTED_LOCK = threading.Lock()
_counted: dict[tuple[Any, ...], int] = {}
_COUNTED_LIMIT = 50_000
#: Cache all non-empty strings so repeated short tool names/args skip enc.encode.
_COUNTED_FROM_CHARS = 1


def load_encoding() -> None:
    """Read the tokenizer's vocabulary in, so the first count does not.

    Building it takes 0.3 s; a Worker does that beside its start instead of
    inside the first conversation someone opens.
    """
    _tiktoken_count("warm")


def _text_tokens(text: str) -> int:
    if not text:
        return 0
    if len(text) < _COUNTED_FROM_CHARS:
        n = _tiktoken_count(text)
        return n if n is not None else _char_estimate(text)
    key = (len(text), hash(text))
    with _COUNTED_LOCK:
        known = _counted.get(key)
    if known is not None:
        return known
    n = _tiktoken_count(text)
    if n is None:
        n = _char_estimate(text)
    _keep_count(key, n)
    return n


def _keep_count(key: tuple[Any, ...], n: int) -> None:
    with _COUNTED_LOCK:
        if len(_counted) >= _COUNTED_LIMIT:
            _counted.clear()
        _counted[key] = n


def _content_key(value: Any) -> Any:
    """``value`` as something to hash; ``TypeError`` for a type that is not plain data."""
    if value is None or isinstance(value, (str, int, float)):
        return type(value), value
    if isinstance(value, dict):
        return type(value), tuple((_content_key(k), _content_key(v)) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return type(value), tuple(map(_content_key, value))
    raise TypeError(type(value).__name__)


def _arguments_tokens(arguments: Any) -> int:
    """Tokens of a call's arguments written out. Writing them out makes a new
    text to hash at every count; the strings inside keep their hash."""
    if isinstance(arguments, str):
        return _text_tokens(arguments)
    try:
        key = ("arguments", hash(_content_key(arguments)))
    except (TypeError, RecursionError):
        return _text_tokens(str(arguments))
    with _COUNTED_LOCK:
        known = _counted.get(key)
    if known is None:
        known = _text_tokens(str(arguments))
        _keep_count(key, known)
    return known


def _reasoning_payload_tokens(signature: str) -> int:
    """What a reasoning block's payload adds to a request. A Responses
    reasoning item is stored as its JSON, whose summary is the block's text
    (already counted): only its ``encrypted_content`` is added. Any other
    signature is an opaque string."""
    if not signature:
        return 0
    if signature.startswith("{"):
        key = ("reasoning", len(signature), hash(signature))
        with _COUNTED_LOCK:
            known = _counted.get(key)
        if known is not None:
            return known
        try:
            import json
            item = json.loads(signature)
            if isinstance(item, dict):
                n = len(item.get("encrypted_content") or "") // 4
                _keep_count(key, n)
                return n
        except ValueError:
            pass
    return len(signature) // 4


def _block_attr(blk: Any, key: str, default: Any = None) -> Any:
    if isinstance(blk, dict):
        return blk.get(key, default)
    return getattr(blk, key, default)


def _block_tokens(blk: Any) -> int:
    total = 0
    kind = _block_attr(blk, "type", None)
    # A model's call and reasoning blocks have no text, and asking a pydantic
    # object for a field it lacks costs more than the rest of the count.
    txt = None if kind in ("toolCall", "thinking") and not isinstance(blk, dict) else _block_attr(blk, "text", None)
    if txt:
        total += _text_tokens(str(txt))
    # ThinkingContent: the reasoning goes back to the model that wrote it,
    # the summary as text and the payload as the opaque string.
    if kind == "thinking":
        total += _text_tokens(_block_attr(blk, "thinking", "") or "")
        total += _reasoning_payload_tokens(_block_attr(blk, "thinking_signature", "") or "")
    elif kind == "compaction":
        total += _text_tokens(str(_block_attr(blk, "content", "") or ""))
    elif kind in ("image", "video", "audio"):
        total += _PER_IMAGE_TOKENS
    elif kind == "document":
        total += _document_tokens(_block_attr(blk, "data", None), _block_attr(blk, "size_bytes", None))
    elif kind in ("tool_use", "toolCall", "serverToolUse"):
        name = _block_attr(blk, "name", "") or ""
        input_data = _block_attr(blk, "arguments", None)
        if input_data is None:
            input_data = _block_attr(blk, "input", None)
        if input_data is not None:
            total += _text_tokens(str(name)) + _arguments_tokens(input_data)
    elif kind in ("tool_result", "serverToolResult"):
        sub_content = _block_attr(blk, "content", "") or ""
        if isinstance(sub_content, list):
            for sub in sub_content:
                total += _block_tokens(sub)
        else:
            total += _text_tokens(str(sub_content))
    return total


def estimate_message_tokens(msg: dict[str, Any] | Any) -> int:
    """Estimate tokens for one message (dict-shape or AgentMessage)."""
    # Pydantic / dataclass shapes
    if not isinstance(msg, dict):
        content = getattr(msg, "content", None)
        if isinstance(content, list):
            return _PER_MESSAGE_OVERHEAD + sum(_block_tokens(blk) for blk in content)
        # Fallback: stringify
        return _PER_MESSAGE_OVERHEAD + _text_tokens(str(content or ""))

    # Dict shape (raw SessionDB row or in-memory chat msg)
    total = _PER_MESSAGE_OVERHEAD
    content = msg.get("content")
    if isinstance(content, list):
        total += sum(_block_tokens(blk) for blk in content)
    else:
        total += _text_tokens(content or "")

    from openprogram.state.store.session.reading.parts import calls_of, fact_of

    for att in fact_of(msg, "attachments") or []:
        if not isinstance(att, dict):
            continue
        att_type = att.get("type")
        att_mime = str(att.get("media_type") or att.get("mime") or "").partition(";")[0].strip().lower()
        if att_type == "image":
            total += _PER_IMAGE_TOKENS
        elif att_type == "document" or att_mime == "application/pdf":
            total += _document_tokens(att.get("data"), att.get("size_bytes") or att.get("size"))
    if msg.get("role") != "tool":
        # What a call sent; what it returned is the text of its own row.
        total += sum(_arguments_tokens(call.seen_input or {}) for call in calls_of(msg))

    return total


class HistoryCosts:
    """Two views of one rendered history, advanced in message order."""

    def __init__(self) -> None:
        self.by_role = {"user": 0, "assistant": 0, "tool_result": 0, "other": 0}
        self.by_turn = {"previous": 0, **self.by_role}

    def add(self, message: Any, cost: int) -> None:
        role = message.get("role") if isinstance(message, dict) else getattr(message, "role", None)
        if role in ("tool", "toolResult", "tool_result"):
            role = "tool_result"
        elif role not in ("user", "assistant"):
            role = "other"
        self.by_role[role] += cost
        if role == "user":
            self.by_turn = {"previous": sum(self.by_turn.values()), "user": cost,
                            "assistant": 0, "tool_result": 0, "other": 0}
        elif self.by_turn["user"]:
            self.by_turn[role] += cost
        else:
            self.by_turn["previous"] += cost


def estimate_history_tokens(messages: list[Any], *, costs: HistoryCosts | None = None) -> int:
    """Sum the history and optionally advance the breakdown in the same pass."""
    total = 0
    for idx, m in enumerate(messages):
        if idx and (idx & 31) == 0:
            time.sleep(0)
        cost = estimate_message_tokens(m)
        total += cost
        if costs is not None:
            costs.add(m, cost)
    return total


# ---------------------------------------------------------------------------
# Context-window resolution — the right field, not ``max_tokens``
# ---------------------------------------------------------------------------

# Conservative fallback when a model entry lacks any window info.
# Smaller than the smallest modern window so compaction kicks in early
# rather than late.
_DEFAULT_WINDOW = 128_000


def real_context_window(model: Any) -> int:
    """Return the model's actual context window in tokens.

    The dispatcher previously read ``model.max_tokens`` (output cap) by
    mistake — that's ~10-30% of the real window for most modern models,
    so compaction fired at ~10-30% of true utilization. The correct
    field on our :class:`Model` registry is ``context_window``.

    A model with no window falls back to the conservative default, which
    is right for compaction (it fires early) and wrong for display; the
    occupancy display reads :func:`known_context_window` instead.
    """
    return known_context_window(model) or _DEFAULT_WINDOW


def known_context_window(model: Any) -> int | None:
    """The model's context window, or ``None`` when it is not known.

    Consults explicit fields on objects or dicts first, then checks the model
    catalog before falling back to legacy high ``max_tokens`` entries.
    """
    if model is None:
        return None
    if isinstance(model, dict):
        win = model.get("context_window")
        cap = model.get("max_tokens")
        provider = model.get("provider")
        model_id = model.get("id") or model.get("model")
    else:
        win = getattr(model, "context_window", None)
        cap = getattr(model, "max_tokens", None)
        provider = getattr(model, "provider", None)
        model_id = getattr(model, "id", None) or getattr(model, "model", None)
    if win and int(win) > 0:
        return int(win)
    if model_id:
        try:
            from openprogram.models.providers.catalog.models import find_model_ref, get_model

            ref = get_model(str(provider), str(model_id)) if provider else find_model_ref(str(model_id))
            if ref is not None and getattr(ref, "context_window", None) and int(ref.context_window) > 0:
                return int(ref.context_window)
        except (ImportError, LookupError, TypeError, ValueError):
            win = None
    # Some hand-curated entries (older Codex registry) only have
    # ``max_tokens`` filled in. If it is at least 32K, the entry
    # plausibly conflated the two fields; trust it.
    if cap and int(cap) >= 32_000:
        return int(cap)
    return None
