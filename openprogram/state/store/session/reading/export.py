"""Export one session branch as a shareable Markdown or HTML file.

``transcript.py`` renders a branch for an LLM to read — clipped hard,
budgeted, prompt-shaped. This module renders the same branch for a
*human* to keep: no total budget, timestamps kept, and every string run
through :func:`_redact` so an exported file can be handed
to someone else.

The DAG walk is the one ``transcript`` established: ``get_branch`` gives
the conversational chain, tool/function nodes hang off their turn via
``caller`` (dag/overview.md), so they are grouped in one pass over
``get_messages``, without what ran inside a call.

HTML output is a single self-contained file, drawn by ``export_page.py``. A
PDF is that page printed by a browser (``openprogram/host/resources/page_pdf.py``), so
it is not made here. A conversation shared by a link
(``openprogram/operations/sharing``) is the same page with the reader's choices:
up to which message, and whether tool calls, thinking and files are in it.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Optional

from openprogram.host._platform.filesystem import renamed_by_windows
from openprogram.state.messages.attachment_markers import find_markers, markers_as_names, strip_markers
from openprogram.state.secrets.removal import active_secret_redaction_scope, remove_secret_values, remove_secrets_from_prose
from openprogram.state.secrets.shapes import secret_values
from openprogram.state.store.session.nodes import WITHIN_CALL, is_spawn_branch_root
from openprogram.state.store.session.reading.export_page import FileAddress, no_files, render_page
from openprogram.state.store.session.reading.parts import CallView, call_of, input_text, parts_of
from openprogram.state.store.session.reading.text_clip import clip_with_count

# Tool results are the one field that can run to megabytes. Cap them well
# above transcript's prompt budget: an export is for reading, not for
# fitting in a context window.
MAX_RESULT_CHARS = 4_000
MAX_ARGS_CHARS = 1_000

FORMATS = ("md", "html")


def _redact(text: str) -> str:
    """Scrub secrets from one rendered string."""
    return remove_secrets_from_prose(text)


def _secrets_of(messages: list[dict[str, Any]]) -> set[str]:
    """Every secret a conversation names somewhere: it is left out of the
    export also where nothing around it says what it is."""
    out: set[str] = set()
    for msg in messages:
        for field in ("content", "input"):
            value = msg.get(field)
            if value:
                out.update(secret_values(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)))
        call = call_of(msg) if msg.get("role") == "tool" else None
        seen = getattr(call, "seen_input", None)
        if seen:
            out.update(secret_values(seen if isinstance(seen, str) else json.dumps(seen, ensure_ascii=False, default=str)))
    return out


def _timestamp(value: Any) -> str:
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


# Arguments nested deeper than this are omitted rather than redacted. The cap
# is explicit so the outcome does not depend on the interpreter's recursion
# limit, which libraries may raise.
_MAX_ARGUMENT_DEPTH = 512


def _too_deep(value: Any) -> bool:
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            if depth > _MAX_ARGUMENT_DEPTH:
                return True
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in children)
    return False


def _call_summary(msg: dict[str, Any]) -> dict[str, str]:
    """One tool call's own node flattened to the fields both renderers print."""
    call = call_of(msg)
    return _summary(call, msg.get("function") or call.name, bool(msg.get("is_error")), msg.get("content"))


def _summary(call: CallView, name: Any, failed: bool, content: Any) -> dict[str, str]:
    args = call.seen_input
    try:
        if isinstance(args, str):
            try:
                parsed = json.loads(args)
            except (ValueError, TypeError):
                pass
            else:
                if _too_deep(parsed):
                    raise RecursionError
                if isinstance(parsed, (dict, list)) and remove_secret_values(parsed) != parsed:
                    args = parsed
        if _too_deep(args):
            raise RecursionError
        args = remove_secret_values(args)
    except RecursionError:
        args = "[arguments omitted: nesting too deep]"
    return {
        "name": _redact(str(name or "(unnamed call)")),
        "status": "failed" if failed else "ok",
        "args": clip_with_count(_redact(input_text(args)), MAX_ARGS_CHARS) if args else "",
        "result": clip_with_count(_redact(input_text(content)), MAX_RESULT_CHARS),
    }


def _turn_label(msg: dict[str, Any]) -> str:
    role = str(msg.get("role") or "unknown")
    if (msg.get("function") or "") == "context/summary":
        return "compaction summary"
    if is_spawn_branch_root(msg):
        return f"{role} (spawned sub-branch root)"
    return role


def collect_turns(
    session_id: str,
    head_id: Optional[str] = None,
    include_tool_calls: bool = True,
    store: Any = None,
    include_thinking: bool = False,
    include_notices: bool = True,
    file_address: FileAddress = no_files,
) -> list[dict[str, Any]]:
    """Walk one branch and return its turns, redacted and ready to render.

    Each turn is ``{index, role, timestamp, content, thinking, calls, files,
    parts}``: ``calls`` is the list produced by :func:`_call_summary`,
    ``files`` the attachments as ``{name, address}`` (``address`` is what
    ``file_address`` gives for the path, which itself never appears), and
    ``parts`` text, thinking and calls in the order the reply had them. Shared
    by both renderers so Markdown and HTML can never disagree about what a
    session contained. Without ``include_notices`` the rows OpenProgram wrote
    itself, such as a finished background command, are left out.
    """
    if store is None:
        from openprogram.state.store.current import current_store
        store = current_store()

    branch = store.get_branch(session_id, head_id)
    if not branch:
        return []

    calls_by_caller: dict[str, list[dict[str, Any]]] = {}
    if include_tool_calls:
        for msg in store.get_messages(session_id):
            if msg.get("role") != "tool" or msg.get(WITHIN_CALL):
                continue
            caller = msg.get("caller") or ""
            if caller:
                calls_by_caller.setdefault(caller, []).append(msg)

    turns: list[dict[str, Any]] = []
    for msg in branch:
        if not include_notices and msg.get("display") == "runtime":
            continue
        written = str(msg.get("content") or "")
        parts = _parts(msg, calls_by_caller.get(msg.get("id") or "", []), include_tool_calls, include_thinking)
        turns.append({
            "index": len(turns) + 1,
            "role": _redact(_turn_label(msg)),
            "timestamp": _timestamp(msg.get("timestamp")),
            "content": _redact(markers_as_names(written).strip()),
            "thinking": "\n\n".join(part["text"] for part in parts if part["kind"] == "thinking"),
            "calls": [part["call"] for part in parts if part["kind"] == "call"],
            "files": [{"name": _redact(name), "address": file_address(path, name)} for _, name, path in find_markers(written)],
            "parts": parts,
        })
    return turns


def _parts(msg: dict[str, Any], nodes: list[dict[str, Any]], with_calls: bool, with_thinking: bool) -> list[dict[str, Any]]:
    """What one message shows, in its order. A reply that recorded its parts has
    its calls among them; otherwise they are the calls' own nodes, after the text."""
    reply = msg.get("role") == "assistant"
    text = strip_markers(str(msg.get("content") or "")).strip()
    recorded = parts_of(msg) if reply else []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    has_text = any(part.type == "text" and (part.text or "").strip() for part in recorded)
    if text and not has_text:
        out.append({"kind": "text" if reply else "typed", "text": _redact(text)})
    for part in recorded:
        words = strip_markers(part.text or "").strip()
        if part.type == "text" and words:
            out.append({"kind": "text", "text": _redact(words)})
        elif part.type == "steer" and words:
            out.append({"kind": "steer", "text": _redact(words)})
        elif part.type == "thinking" and words and with_thinking:
            out.append({"kind": "thinking", "text": _redact(words)})
        elif part.call is not None and with_calls:
            seen.add(part.call.id or "")
            out.append({"kind": "call", "call": _summary(part.call, part.call.name, part.call.error, part.call.seen_output)})
    for node in nodes:
        if not seen or call_of(node).id not in seen | {None}:
            out.append({"kind": "call", "call": _call_summary(node)})
    return out


def _session_title(session_id: str, store: Any) -> str:
    try:
        meta = store.get_session(session_id) or {}
    except Exception:  # noqa: BLE001 — a title is cosmetic, never fail an export
        return session_id
    return str(meta.get("title") or session_id)


def export_name(session_id: str, store: Any) -> str:
    """What the file of an exported conversation is called, without its extension: its title, or its id."""
    with _without_secrets(session_id, store):
        title = _redact(_session_title(session_id, store))
    plain = " ".join(re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title).split())[:80].strip(" .")
    return plain if plain and renamed_by_windows(plain) is None else session_id


def render_markdown(session_id: str, turns: list[dict[str, Any]],
                    title: str = "") -> str:
    """Render collected turns as Markdown."""
    out = [f"# {title or session_id}", "", f"- Session: `{session_id}`",
           f"- Turns: {len(turns)}",
           f"- Exported: {time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
    for turn in turns:
        stamp = f" · {turn['timestamp']}" if turn["timestamp"] else ""
        out.append(f"## [{turn['index']}] {turn['role']}{stamp}")
        out.append("")
        if turn["content"]:
            out.append(turn["content"])
            out.append("")
        if turn["thinking"]:
            out.extend(["**Thinking**", "", *(f"> {line}".rstrip() for line in turn["thinking"].splitlines()), ""])
        for call in turn["calls"]:
            out.append(f"**Tool call: `{call['name']}` → {call['status']}**")
            out.append("")
            if call["args"]:
                out.append("Arguments:")
                out.append("")
                out.append("```")
                out.append(call["args"])
                out.append("```")
                out.append("")
            if call["result"]:
                out.append("Result:")
                out.append("")
                out.append("```")
                out.append(call["result"])
                out.append("```")
                out.append("")
    return "\n".join(out).rstrip() + "\n"


def render_html(session_id: str, turns: list[dict[str, Any]], title: str = "", *, language: str = "en",
                opened: bool = False, file_address: FileAddress = no_files) -> str:
    """Render collected turns as one self-contained HTML document."""
    return render_page(title or session_id, turns, session_id=session_id, language=language, opened=opened, file_address=file_address)


@contextmanager
def _without_secrets(session_id: str, store: Any) -> Iterator[None]:
    """While it runs, what the conversation names as a secret anywhere is removed everywhere."""
    with active_secret_redaction_scope(_secrets_of(store.get_messages(session_id))):
        yield


def export_session(
    session_id: str,
    export_format: str = "md",
    head_id: Optional[str] = None,
    include_tool_calls: bool = True,
    store: Any = None,
    language: str = "en",
    opened: bool = False,
    file_address: FileAddress = no_files,
) -> str:
    """Render one session branch as a shareable document.

    Args:
        session_id: session to export.
        export_format: ``"md"`` or ``"html"``.
        head_id: branch tip to export. Defaults to the active head.
        include_tool_calls: include the tool / function calls each turn made.
        store: SessionStore override, for tests.
        language: ``"en"`` or ``"zh"``, for the words of the HTML page itself.
        opened: show the insides of tool calls in the HTML page, for a PDF.
        file_address: the pictures of the HTML page, as ``data:`` addresses
            (``openprogram/operations/sharing/conversation_files.py``).

    Returns:
        The document text. Secrets are scrubbed with
        ``remove_secret_values`` before rendering.

    Raises:
        ValueError: unknown ``export_format``.
    """
    if export_format not in FORMATS:
        raise ValueError(
            f"unknown export format {export_format!r} (expected one of "
            f"{', '.join(FORMATS)})"
        )
    if store is None:
        from openprogram.state.store.current import current_store
        store = current_store()

    with _without_secrets(session_id, store):
        turns = collect_turns(session_id, head_id=head_id,
                              include_tool_calls=include_tool_calls, store=store,
                              file_address=file_address if export_format == "html" else no_files)
        title = _redact(_session_title(session_id, store))
        session_id = _redact(session_id)
    if export_format == "html":
        return render_html(session_id, turns, title, language=language, opened=opened, file_address=file_address)
    return render_markdown(session_id, turns, title)


def shared_page(
    session_id: str,
    *,
    head_id: Optional[str] = None,
    tools: bool = False,
    thinking: bool = False,
    file_address: Optional[FileAddress] = None,
    language: str = "en",
    store: Any,
) -> tuple[str, str, list[dict[str, Any]]]:
    """A conversation as the page a link serves, with its title and turns.

    It names neither the session nor a path of this computer.
    """
    address = file_address or no_files
    with _without_secrets(session_id, store):
        turns = collect_turns(session_id, head_id=head_id, include_tool_calls=tools, include_thinking=thinking,
                              include_notices=False, file_address=address, store=store)
        title = _redact(_session_title(session_id, store))
    if title == session_id:
        title = ""
    return title, render_page(title or "OpenProgram", turns, language=language, file_address=address), turns


__all__ = [
    "FORMATS",
    "collect_turns",
    "export_name",
    "export_session",
    "render_html",
    "render_markdown",
    "shared_page",
]
