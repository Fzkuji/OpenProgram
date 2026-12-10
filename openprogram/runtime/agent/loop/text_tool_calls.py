"""Tool calls a model wrote into its text, made into real ones.

Deep into a long conversation a model may write its tool calls into its
reply's text instead of making them, in the shape its own chat template
uses:

* Hermes / Qwen: ``<tool_call>{"name": …, "arguments": {…}}</tool_call>``
* GLM: ``<tool_call>name<arg_key>k</arg_key><arg_value>v</arg_value></tool_call>``
* Claude / MiniMax: ``<invoke name="…"><parameter name="k">v</parameter></invoke>``,
  bare or inside ``<function_calls>`` / ``<minimax:tool_call>``
* DeepSeek's DSML: the same invoke with ``｜DSML｜`` in each tag
  (``<｜DSML｜invoke name="…">``), one or two pipes of either width.

The agent got text, ran nothing and ended the turn; told to go on, the
model read its own written call back and wrote the next one the same way,
and the session was lost. So a reply that made no call, to a request that
offered tools, is read from the first such tag on: when every block there
is a call of an offered tool with readable arguments, the blocks become
real calls and the reply ends as one that called tools. Text after the
calls (a result the model made up before anything ran) is dropped; the
real result follows. Anything less leaves the reply as it was.

After magpie's text-call recovery (yetone/magpie, MIT).
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from openprogram.models.providers.types import AssistantMessage, TextContent, ToolCall

# <antml:invoke …> → <invoke …>; <｜DSML｜invoke …> → <invoke …>
_ANTML = re.compile(r"<(\s*/)?\s*antml:")
_DSML = re.compile(r"<(\s*/)?\s*[|｜][|｜\s]*DSML[|｜\s]*")
_FIRST_MARK = re.compile(
    r"<(?:tool_call|function_call|function_calls|minimax:tool_call)\s*>"
    r"|<invoke\s+name="
    r"|<function=[A-Za-z0-9_.:\-]+\s*>"
    r"|<\|python_tag\|>"
)
# Wrappers and closes carried around calls; they say nothing themselves.
_WRAPPER = re.compile(
    r"\s*(?:</?function_calls\s*>|</?minimax:tool_call\s*>|</tool_call\s*>"
    r"|</function_call\s*>|</function\s*>|<\|eom_id\|>"
    r"|</invoke\s*>|</parameter\s*>|</arg_value\s*>|</arg_key\s*>)"
)
_INVOKE = re.compile(r"""\s*<invoke\s+name=(?:"([^"]+)"|'([^']+)')\s*>""")
_PARAMETER = re.compile(
    r"""\s*<parameter\s+name=(?:"([^"]+)"|'([^']+)')((?:\s+\w+=(?:"[^"]*"|'[^']*'))*)\s*>"""
)
_STRING_FLAG = re.compile(r"""string=(?:"(true|false)"|'(true|false)')""")
_INVOKE_END = re.compile(r"</invoke\s*>|<invoke\s+name=|</function_calls\s*>|$")
_PARAMETER_END = re.compile(r"</parameter\s*>|<parameter\s+name=|</invoke\s*>|$")
_TOOL_CALL = re.compile(r"\s*<(?:tool_call|function_call)\s*>\s*")
_PYTHON_TAG = re.compile(r"\s*<\|python_tag\|>\s*")
_LLAMA_FUNC = re.compile(r"\s*<function=([A-Za-z0-9_.:\-]+)\s*>\s*")
_LLAMA_FUNC_CLOSE = re.compile(r"\s*</function\s*>")
_GLM_NAME = re.compile(r"([A-Za-z0-9_.:\-]+)\s*(?=<arg_key>|</(?:tool|function)_call>|$)")
_GLM_PAIR = re.compile(
    r"\s*<arg_key>(.*?)</arg_key>\s*<arg_value>(.*?)(?:</arg_value>|(?=<arg_key>|</(?:tool|function)_call>|$))",
    re.S,
)


@dataclass
class WrittenCalls:
    """What a reply's text said: the text before the calls, and the calls."""

    before: str
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


_MAX_RECOVERED_CALLS = 32


def _reject_json_constant(val: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {val}")


def _fence_spans(text: str) -> list[tuple[int, int]]:
    """Return character ranges ``(start, end)`` of CommonMark backtick/tilde fenced blocks (including unclosed)."""
    spans: list[tuple[int, int]] = []
    pos = 0
    n = len(text)
    in_fence_char = ""
    in_fence_len = 0
    fence_start = 0

    while pos < n:
        nl = text.find("\n", pos)
        line_end = n if nl == -1 else nl
        next_pos = n if nl == -1 else nl + 1
        line = text[pos:line_end].rstrip("\r")

        lead_spaces = 0
        while lead_spaces < len(line) and lead_spaces < 4 and line[lead_spaces] == " ":
            lead_spaces += 1

        if lead_spaces <= 3 and lead_spaces < len(line):
            ch = line[lead_spaces]
            if not in_fence_char:
                if ch in ("`", "~"):
                    run_end = lead_spaces
                    while run_end < len(line) and line[run_end] == ch:
                        run_end += 1
                    run_len = run_end - lead_spaces
                    info = line[run_end:]
                    if run_len >= 3 and (ch == "~" or "`" not in info):
                        in_fence_char = ch
                        in_fence_len = run_len
                        fence_start = pos
            elif ch == in_fence_char:
                run_end = lead_spaces
                while run_end < len(line) and line[run_end] == ch:
                    run_end += 1
                run_len = run_end - lead_spaces
                if run_len >= in_fence_len and not line[run_end:].strip(" \t"):
                    spans.append((fence_start, next_pos))
                    in_fence_char = ""
                    in_fence_len = 0

        pos = next_pos

    if in_fence_char:
        spans.append((fence_start, n))
    return spans


def _inside_code_context(text: str, pos: int) -> bool:
    """Return True if *pos* falls inside a fenced code block (closed or unclosed) or inline backtick span."""
    fences = _fence_spans(text)
    for start, end in fences:
        if start <= pos < end:
            return True

    n = len(text)
    f_idx = 0
    num_fences = len(fences)
    i = 0
    while i < n and i <= pos:
        while f_idx < num_fences and fences[f_idx][1] <= i:
            f_idx += 1
        if f_idx < num_fences and fences[f_idx][0] <= i < fences[f_idx][1]:
            i = fences[f_idx][1]
            continue
        if text[i] != "`":
            i += 1
            continue
        open_len = 0
        while i + open_len < n and text[i + open_len] == "`":
            open_len += 1
        j = i + open_len
        matched_end: int | None = None
        while j < n:
            if f_idx < num_fences and fences[f_idx][0] <= j:
                break
            if text[j] == "\n" and j + 1 < n and text[j + 1] == "\n":
                break
            if text[j] == "`":
                close_len = 0
                while j + close_len < n and text[j + close_len] == "`":
                    close_len += 1
                if close_len == open_len:
                    matched_end = j + close_len
                    break
                j += close_len
            else:
                j += 1
        if matched_end is not None:
            if i <= pos < matched_end:
                return True
            i = matched_end
        else:
            i += open_len
    return False


def read_written_calls(text: str, offered: Iterable[str]) -> WrittenCalls | None:
    """The calls ``text`` wrote of ``offered`` tools, or ``None`` when it wrote none cleanly."""
    names = set(offered)
    normalized = _ANTML.sub(lambda m: "</" if m.group(1) else "<", text)
    normalized = _DSML.sub(lambda m: "</" if m.group(1) else "<", normalized)
    first = _FIRST_MARK.search(normalized)
    if not names or first is None or _inside_code_context(normalized, first.start()):
        return None
    rest = normalized[first.start():]
    calls: list[tuple[str, dict[str, Any]]] = []
    while True:
        rest = _skip_wrappers(rest)
        if not rest.strip():
            break
        parsed, rest_after = _one_call(rest, names)
        if parsed is None:
            if not calls:
                return None
            # Trailing prose with no further tool-call tag is allowed,
            # whereas another tag that is malformed or names an unoffered
            # tool invalidates the whole written call block.
            if _FIRST_MARK.search(rest) is not None:
                return None
            break  # the model went on as if its call had run
        calls.extend(parsed)
        if len(calls) > _MAX_RECOVERED_CALLS:
            return None
        rest = rest_after
    if not calls:
        return None
    return WrittenCalls(before=normalized[: first.start()].rstrip(), calls=calls)


def recover_text_tool_calls(message: AssistantMessage, tools: Iterable[Any] | None) -> bool:
    """Turn ``message``'s written calls into real ones, in place; whether it did."""
    if not tools or message.stop_reason not in ("stop", "length"):
        return False
    if any(isinstance(block, ToolCall) for block in message.content):
        return False
    texts = [block for block in message.content if isinstance(block, TextContent)]
    if not texts:
        return False
    written = read_written_calls(
        "".join(block.text for block in texts),
        (getattr(tool, "name", "") for tool in tools),
    )
    if written is None:
        return False
    content: list[Any] = [block for block in message.content if not isinstance(block, TextContent)]
    if written.before:
        content.append(TextContent(text=written.before))
    content.extend(
        ToolCall(id=f"call_text_{uuid.uuid4().hex[:16]}", name=name, arguments=arguments)
        for name, arguments in written.calls
    )
    message.content = content
    message.stop_reason = "toolUse"
    return True


def _skip_wrappers(text: str) -> str:
    while True:
        match = _WRAPPER.match(text)
        if match is None or match.end() == 0:
            return text
        text = text[match.end():]


def _one_call(text: str, names: set[str]) -> tuple[list[tuple[str, dict[str, Any]]] | None, str]:
    invoke = _INVOKE.match(text)
    if invoke:
        name = invoke.group(1) or invoke.group(2)
        return _invoke_call(name, text[invoke.end():], names)
    llama = _LLAMA_FUNC.match(text)
    if llama:
        return _llama_func_call(llama.group(1), text[llama.end():], names)
    py_tag = _PYTHON_TAG.match(text)
    if py_tag:
        body = text[py_tag.end():]
        if body.startswith(("{", "[")):
            return _hermes_calls(body, names)
        return None, text
    opened = _TOOL_CALL.match(text)
    if not opened:
        return None, text
    body = text[opened.end():]
    if _INVOKE.match(body) or _LLAMA_FUNC.match(body):  # <tool_call> wrapped around an invoke/function tag
        return _one_call(body, names)
    if body.startswith(("{", "[")):
        return _hermes_calls(body, names)
    return _glm_call(body, names)


def _invoke_call(
    name: str, text: str, names: set[str]
) -> tuple[list[tuple[str, dict[str, Any]]] | None, str]:
    if name not in names:
        return None, text
    arguments: dict[str, Any] = {}
    end = _INVOKE_END.search(text)
    body, rest = text[: end.start()], text[end.start():]
    if end.group(0).startswith("</invoke"):
        rest = text[end.end():]
    while body.strip():
        parameter = _PARAMETER.match(body)
        if parameter is None:
            return None, text
        value_text = body[parameter.end():]
        close = _PARAMETER_END.search(value_text)
        flag = _STRING_FLAG.search(parameter.group(3) or "")
        flag_val = (flag.group(1) or flag.group(2)) if flag else None
        param_name = parameter.group(1) or parameter.group(2)
        arguments[param_name] = _value(
            value_text[: close.start()], as_string=flag_val == "true" if flag_val is not None else None
        )
        body = value_text[close.end() if close.group(0).startswith("</parameter") else close.start():]
    return [(name, arguments)], rest


def _extract_balanced_json_span(text: str) -> int | None:
    """Return exclusive end index of a top-level ``{...}`` or ``[...]`` span, or ``None``."""
    if not text or text[0] not in "{[":
        return None
    stack: list[str] = []
    in_str = False
    escape = False
    for idx, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack or stack[-1] != ch:
                return None
            stack.pop()
            if not stack:
                return idx + 1
    return None


def _strip_trailing_json_commas(blob: str) -> str:
    """Remove trailing commas before ``}`` or ``]`` outside JSON string literals."""
    out: list[str] = []
    n = len(blob)
    in_str = False
    escape = False
    i = 0
    while i < n:
        ch = blob[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and blob[j] in " \t\r\n":
                j += 1
            if j < n and blob[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _raw_decode_json_relaxed(text: str) -> tuple[Any, int] | None:
    try:
        return json.JSONDecoder(parse_constant=_reject_json_constant).raw_decode(text)
    except (ValueError, RecursionError):
        span_end = _extract_balanced_json_span(text)
        if span_end is None:
            return None
        cleaned = _strip_trailing_json_commas(text[:span_end])
        try:
            return json.loads(cleaned, parse_constant=_reject_json_constant), span_end
        except (ValueError, RecursionError):
            return None


def _hermes_calls(
    text: str, names: set[str]
) -> tuple[list[tuple[str, dict[str, Any]]] | None, str]:
    decoded = _raw_decode_json_relaxed(text)
    if decoded is None:
        return None, text
    document, end = decoded
    items = document if isinstance(document, list) else [document]
    if not items or len(items) > _MAX_RECOVERED_CALLS:
        return None, text
    parsed: list[tuple[str, dict[str, Any]]] = []
    for item in items:
        if not isinstance(item, dict):
            return None, text
        name = item.get("name")
        arguments = item.get("arguments", item.get("parameters", {}))
        if isinstance(arguments, str):
            stripped = arguments.strip()
            if not stripped:
                arguments = {}
            else:
                arg_decoded = _raw_decode_json_relaxed(stripped)
                arguments = arg_decoded[0] if arg_decoded is not None and arg_decoded[1] == len(stripped) else None
        if not isinstance(name, str) or name not in names or not isinstance(arguments, dict):
            return None, text
        parsed.append((name, arguments))
    return parsed, text[end:]


def _llama_func_call(
    name: str, text: str, names: set[str]
) -> tuple[list[tuple[str, dict[str, Any]]] | None, str]:
    if name not in names:
        return None, text
    decoded = _raw_decode_json_relaxed(text)
    if decoded is None:
        return None, text
    arguments, end = decoded
    if not isinstance(arguments, dict):
        return None, text
    rest = text[end:]
    close = _LLAMA_FUNC_CLOSE.match(rest)
    if close:
        rest = rest[close.end():]
    return [(name, arguments)], rest


def _glm_call(
    text: str, names: set[str]
) -> tuple[list[tuple[str, dict[str, Any]]] | None, str]:
    named = _GLM_NAME.match(text)
    if named is None or named.group(1) not in names:
        return None, text
    arguments: dict[str, Any] = {}
    rest = text[named.end():]
    while True:
        pair = _GLM_PAIR.match(rest)
        if pair is None:
            break
        arguments[pair.group(1).strip()] = _value(pair.group(2), as_string=None)
        rest = rest[pair.end():]
    return [(named.group(1), arguments)], rest


def _value(raw: str, *, as_string: bool | None) -> Any:
    """A written argument: JSON when it is JSON (unless marked a string), else its text."""
    text = raw.strip("\n")
    if as_string is True:
        return text
    try:
        return json.loads(text, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return text
