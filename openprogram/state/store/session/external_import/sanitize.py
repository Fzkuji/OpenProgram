"""Separate what the user typed from what the host agent injected.

Both agents store their own scaffolding in user-role records: system
reminders, environment context, AGENTS.md, slash-command stdout, task
notifications. None of it is the user's words, and replaying it would
show up as a wall of tags in the chat and as stale instructions to the
model, so it is removed before a turn is built.

:func:`remove_secrets` then strips credential-shaped values from what is
left — a key pasted into a prompt, a token echoed by ``cat .env`` — so
an import never copies a credential into OpenProgram's own store, where
later turns would replay it to whichever model runs them.
"""
from __future__ import annotations

import re
import threading
from collections import OrderedDict
from typing import Any, Callable

from openprogram.state.secrets.removal import SECRET_FIELD_NAMES, remove_secrets as _remove_secret_text

SECRET_PLACEHOLDER = "[secret removed]"

# Elements that are always host scaffolding, wherever they appear. This first
# list is frozen: a turn written before is known by the text it left
# (:func:`identity_text`), so adding a name here would make every synced turn
# that held one look like a different turn. New names go in ``_HOST_TAGS``.
_IDENTITY_TAGS = (
    "system-reminder", "local-command-stdout", "local-command-stderr",
    "local-command-caveat", "task-notification", "turn_aborted",
    "environment_context", "user_instructions", "app-context",
    "in-app-browser-context", "external_codex_apps_open_page",
    "recommended_plugins", "codex_internal_context", "skill",
    "permissions instructions", "user_action", "subagent_notification",
    "send_user_message_question_response", "command-message",
)
# What the Claude app adds around a message: what the person has open in an
# artifact, where a comment sits, a note that background sessions ended, a pull
# request's checks, the output of a ``!`` command.
_HOST_TAGS = _IDENTITY_TAGS + (
    "artifact-view-context", "comment-anchor-context", "side-sessions-event",
    "ci-monitor-event", "bash-stdout", "bash-stderr", "ide_selection",
    "ide_opened_file", "ide_diagnostics", "user-prompt-submit-hook",
    "recent-project-folders",
)


def _elements(tags: tuple[str, ...]) -> "re.Pattern[str]":
    return re.compile(
        r"<(" + "|".join(re.escape(t) for t in tags) + r")\b[^>]*>.*?</\1\s*>", re.DOTALL)


_IDENTITY_RE = _elements(_IDENTITY_TAGS)
_INJECTED_RE = _elements(_HOST_TAGS)
# A host marker with no body (``<artifact-content-authored-by-others/>``). Like
# the unnamed elements below it is taken only where it opens or closes the
# message, and only from a message that held another element of the host's:
# ``<my-widget/>`` in the person's own sentence, or opening it, is theirs.
_EMPTY_ELEMENT = r"<[a-z][a-z0-9]*(?:[-_][a-z0-9]+)+\s*/>"
_LEADING_EMPTY_RE = re.compile(r"\A\s*" + _EMPTY_ELEMENT)
_TRAILING_EMPTY_RE = re.compile(_EMPTY_ELEMENT + r"\s*\Z")
# A host element this file does not name yet. Hosts name what they add after
# what it is (``…-context``, ``…-event``, ``…_notification``), and put it before
# or after the person's words, never inside them: only an element opening or
# closing the message is taken, so the same markup quoted mid-message stays.
_HOST_NAME = (r"[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*[-_]"
              r"(?:context|event|events|reminder|notification|instructions|metadata|caveat)")
_LEADING_HOST_RE = re.compile(r"\A\s*<(" + _HOST_NAME + r")\b[^>]*>.*?</\1\s*>", re.DOTALL)
_TRAILING_CLOSE_RE = re.compile(r"</(" + _HOST_NAME + r")\s*>\s*\Z")
_OPENING_REST_RE = re.compile(r"\b[^>]*>")
# Wrappers around words that are the message: a paste, a message from another session.
_WRAPPER_RE = re.compile(r"</?(?:pasted_content|pasted-content|cross-session-message)\b[^>]*>")
_BASH_INPUT_RE = re.compile(r"\A\s*<bash-input>(.*?)</bash-input>", re.DOTALL)
_BASH_OUTPUT_RE = re.compile(r"<(bash-stdout|bash-stderr)\b[^>]*>.*?</\1\s*>", re.DOTALL)
#: How the Claude app opens a comment sent from an artifact's thread.
_ARTIFACT_COMMENT = "[Artifact comment sent to Claude]"
_ARTIFACT_COMMENT_RE = re.compile(
    r"^=== BEGIN ARTIFACT COMMENT (\w+) ===\n(.*?)\n=== END ARTIFACT COMMENT \1 ===$",
    re.DOTALL | re.MULTILINE)
# Markdown preambles Codex prepends as their own content blocks.
_INJECTED_HEADERS = (
    "# AGENTS.md instructions", "# Files mentioned by the user:",
    "# Files pasted by the user:", "# Response annotations:",
)
_COMMAND_NAME_RE = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.DOTALL)
_COMMAND_ARGS_RE = re.compile(r"<command-args>\s*(.*?)\s*</command-args>", re.DOTALL)
_WHOLE_ELEMENT_RE = re.compile(r"^\s*<([A-Za-z][\w-]*)\b[^>]*>.*</\1\s*>\s*$", re.DOTALL)
_IMAGE_OPEN_RE = re.compile(r'^\s*<image name=\[?([^\]\s>]+(?: #\d+)?)\]?[^>]*>\s*$')
_FIRST_ELEMENT_RE = re.compile(r"<([A-Za-z][\w-]*)\b")
#: What stands for a message that was the host's alone, by its element.
_HOST_NOTES = {
    "side-sessions-event": "[Background sessions finished]",
    "ci-monitor-event": "[Pull request checks updated]",
}


def _command(text: str) -> str:
    """A slash-command record in its visible form (``/review focus``), else ``""``."""
    command = _COMMAND_NAME_RE.search(text)
    if not command:
        return ""
    args = _COMMAND_ARGS_RE.search(text)
    shown = command.group(1).strip()
    if args and args.group(1).strip():
        shown = f"{shown} {args.group(1).strip()}"
    return shown


def identity_text(text: str) -> str:
    """``text`` as the first cleaner left it: what a turn is known by.

    A synced turn is found again by a fingerprint of its time and this text,
    so it must never change; what a message *shows* is :func:`clean_user_text`.
    """
    if not text:
        return ""
    if _COMMAND_NAME_RE.search(text):
        return _command(text)
    stripped = _IDENTITY_RE.sub("", text).strip()
    if any(stripped.startswith(h) for h in _INJECTED_HEADERS):
        return ""
    return stripped


def _artifact_comment(text: str) -> str:
    """The comment out of the Claude app's envelope around one sent from an artifact."""
    quoted = _ARTIFACT_COMMENT_RE.search(text)
    if not quoted:
        return ""
    lines = [line[2:] if line.startswith("> ") else line.removeprefix(">")
             for line in quoted.group(2).split("\n")]
    return "\n".join(lines).strip()


def _without_trailing_host(text: str) -> str:
    """``text`` without the unnamed host element that closes it, if one does.

    Found from the closing tag back to the nearest opening one, so a long
    message is read once however many openings it holds.
    """
    close = _TRAILING_CLOSE_RE.search(text)
    if not close:
        return text
    opening = "<" + close.group(1)
    end = close.start()
    while True:
        start = text.rfind(opening, 0, end)
        if start < 0:
            return text
        rest = _OPENING_REST_RE.match(text, start + len(opening))
        if rest:  # the nearest opening of that name: the element is from here, or there is none
            return text[:start] if rest.end() <= close.start() else text
        end = start  # a longer name that only begins the same way


def clean_user_text(text: str) -> str:
    """The user's own words in ``text``, or ``""`` when there are none.

    A slash-command record keeps its visible form (``/review focus``):
    the command is what the user typed, and the reply that follows
    answers it. A ``!`` command shows as typed (``! ls``), without its
    output, and keeps any words that came with it; a comment sent from an
    artifact shows as the comment.
    """
    if not text:
        return ""
    if _COMMAND_NAME_RE.search(text):
        return _command(text)
    bash = _BASH_INPUT_RE.match(text)
    if bash and bash.group(1).strip():
        text = f"! {bash.group(1).strip()}\n\n{_BASH_OUTPUT_RE.sub('', text[bash.end():]).strip()}"
    if text.lstrip().startswith(_ARTIFACT_COMMENT):
        comment = _artifact_comment(text)
        if comment:
            return comment
    # A marker with no body is the host's only beside something else of the host's: alone,
    # ``<date-picker/> does not render`` is the person's own markup.
    text, hosted = _INJECTED_RE.subn("", text)
    while True:
        cut = _without_trailing_host(_LEADING_HOST_RE.sub("", text, count=1))
        hosted = hosted or cut != text
        if hosted:
            cut = _LEADING_EMPTY_RE.sub("", cut, count=1)
            cut = _TRAILING_EMPTY_RE.sub("", cut, count=1)
        if cut == text:
            break
        text = cut
    stripped = _WRAPPER_RE.sub("", text).strip()
    if any(stripped.startswith(h) for h in _INJECTED_HEADERS):
        return ""
    return stripped


def shown_user_text(text: str) -> str:
    """What a message shows: its words (:func:`clean_user_text`), else a short
    note naming what the host sent (``[Background sessions finished]``).

    For a message that already stands as a turn: one the host sent alone still
    began the reply after it, so it keeps its place and loses only its bulk.
    """
    cleaned = clean_user_text(text)
    if cleaned or not (text or "").strip():
        return cleaned
    element = _FIRST_ELEMENT_RE.search(text)
    if not element:
        return ""
    return _HOST_NOTES.get(element.group(1), f"[{element.group(1)}]")


def is_command(text: str) -> bool:
    return bool(_COMMAND_NAME_RE.search(text or ""))


def clean_block_text(text: str) -> str:
    """One Codex content block's own words.

    Codex gives each injected piece a block of its own, so any block that
    is a single unknown element is scaffolding too. Codex's blocks hold none
    of what the Claude app adds, so they are read as they always were.
    """
    cleaned = identity_text(text)
    if cleaned and not is_command(text) and _WHOLE_ELEMENT_RE.match(cleaned):
        return ""
    return cleaned


def image_label(text: str) -> str | None:
    """``[Image #1]`` for a Codex ``<image name=[Image #1] …>`` opener."""
    m = _IMAGE_OPEN_RE.match(text or "")
    return f"[{m.group(1)}]" if m else None



def _without_secrets(text: str) -> str:
    return _remove_secret_text(text, SECRET_PLACEHOLDER)


def remove_secret_values(value: Any, clean: Callable[[str], str] = _without_secrets) -> Any:
    """``value`` with credentials replaced; dicts and lists are walked.

    Strings lose the high-precision secret shapes requests are redacted
    for (provider keys, GitHub / Slack / AWS / Google tokens, JWTs,
    private keys, ``Bearer …``, ``password=…``); a dict entry named like a
    credential (``api_key``, ``token``, ``authorization`` …) loses its
    whole value. Ordinary prose that only mentions a key or a token is
    left alone, so the conversation still reads as it did. ``clean`` is what
    cleans one string.
    """
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, dict):
        return {
            k: SECRET_PLACEHOLDER if (str(k).lower() in SECRET_FIELD_NAMES
                                      and isinstance(v, str) and v)
            else remove_secret_values(v, clean)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [remove_secret_values(v, clean) for v in value]
    return value


class _LastCleaned:
    """Each string of a followed conversation's last turns, with what cleaning it left.

    A turn is cleaned again each time its app adds to it, and a long one holds
    thousands of calls that stand as they were: only the strings that are new are
    searched. What the last cleaning met is all that is kept, and of the
    conversations cleaned lately only."""

    def __init__(self, conversations: int = 8) -> None:
        self._kept: OrderedDict[tuple[str, str], dict[str, str]] = OrderedDict()
        self._limit = conversations
        self._lock = threading.Lock()

    def cleaner(self, key: tuple[str, str]) -> Callable[[str], str]:
        met: dict[str, str] = {}
        with self._lock:
            before = self._kept.pop(key, {})
            self._kept[key] = met
            while len(self._kept) > self._limit:
                self._kept.popitem(last=False)

        def clean(text: str) -> str:
            cleaned = met.get(text)
            if cleaned is None:
                cleaned = before.get(text)
                if cleaned is None:
                    cleaned = _without_secrets(text)
                met[text] = cleaned
            return cleaned
        return clean


_last_cleaned = _LastCleaned()


def remove_secrets(session: Any, *, start: int = 0) -> Any:
    """Redact credentials in a parsed session, in place.

    Covers the title, every user message, reply and thinking text, and
    each tool call's arguments and result. When ``start`` is non-zero,
    earlier turns are skipped so live appends avoid re-scanning unchanged
    history, and of the rest only what the last such cleaning did not meet is
    searched (:class:`_LastCleaned`). A turn keeps the fingerprint of its text as read, so whether
    a source grew or was rewound is judged on the transcript itself; the
    reply digest is taken after redaction, so a turn written with a secret
    in it is rewritten clean.
    """
    from openprogram.state.authority import unwrap_owner_input
    from .model import ToolBlock
    from .timeparse import fallback_title

    offset = max(0, start)
    clean = _last_cleaned.cleaner((session.agent, session.source_id)) if offset else _without_secrets
    for turn in session.turns[offset:]:
        turn.source_fingerprint = turn.fingerprint()
        # A message OpenProgram once sent in its speaker envelope shows as typed.
        turn.user_text = remove_secret_values(unwrap_owner_input(turn.user_text), clean)
        for block in turn.blocks:
            if isinstance(block, ToolBlock):
                block.arguments = remove_secret_values(block.arguments, clean)
                if block.result is not None:
                    block.result = remove_secret_values(block.result, clean)
            elif isinstance(block.get("text"), str):
                block["text"] = remove_secret_values(block["text"], clean)
        turn.redacted = True
    title = session.title or ""
    if title.lstrip().startswith(ENVELOPE_TITLE) and session.turns:
        first_text = session.turns[0].user_text
        if offset > 0:
            first_text = remove_secret_values(unwrap_owner_input(first_text))
        title = fallback_title(first_text)  # named after an envelope
    session.title = remove_secret_values(title)
    return session


#: How a title taken from a message sent in OpenProgram's speaker envelope begins.
ENVELOPE_TITLE = '{"speaker_kind"'
