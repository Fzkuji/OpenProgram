"""The instruction of a ``--print`` run, from its argument and standard input.

* ``--print -``, or ``--print`` with no value while standard input is not a
  terminal: the whole of standard input is the instruction.
* ``--print TEXT`` with standard input piped: what is already in the pipe,
  or arrives within :data:`PIPED_INPUT_GRACE_S`, is read whole and appended
  as a block the model can tell apart from the instruction::

      TEXT

      <stdin>
      ...
      </stdin>

  A pipe that stays empty for that long is not read, so a process started
  with an open but unused standard input (a harness, a supervisor) does not
  hang.
* ``--print TEXT`` on a terminal: the text alone.

An empty instruction is a usage error (exit 2).

Piped text is UTF-8 whatever the system's code page (``terminal.decoded``).
"""
from __future__ import annotations

import sys
from typing import IO

from openprogram.host._platform.language import Both
from openprogram.interfaces.cli.terminal import is_tty, read_all

#: How long ``--print TEXT`` waits for piped input to start.
PIPED_INPUT_GRACE_S = 0.2

#: ``--print`` given with no value.
FROM_STDIN = "-"

#: What is missing without an instruction; a command that takes something else names that.
NO_PROMPT = Both("--print needs a prompt", "--print 需要提示词")


class PromptInputError(ValueError):
    """The instruction could not be formed; the command exits 2."""


def _first_within(stream: IO, grace: float) -> str | None:
    """Whatever the pipe holds when data arrives within ``grace``, read to
    its end; ``None`` when nothing came in time."""
    try:
        fileno = stream.fileno()
    except (AttributeError, ValueError, OSError):
        fileno = None  # a stream in memory never waits
    from openprogram.host._platform.environment import input_arrives

    if fileno is not None and not input_arrives(fileno, grace):
        return None
    try:
        return read_all(stream)
    except OSError:  # nothing readable is no input
        return None


def with_piped_input(text: str, piped: str) -> str:
    """``text`` followed by ``piped`` as a ``<stdin>`` block."""
    body = piped if piped.endswith("\n") else piped + "\n"
    return f"{text}\n\n<stdin>\n{body}</stdin>"


#: Fast-path upper bound matching ``turn_input.MAX_USER_INPUT_CHARS`` so ordinary
#: headless ``--print`` invocations skip importing ``openprogram.runtime.conversation``.
_FAST_MAX_USER_INPUT_CHARS = 1 << 20


def resolve_prompt(arg: str | None, stdin: IO | None = None, *,
                   schema_from_stdin: bool = False,
                   grace: float | None = None, missing: Both = NO_PROMPT) -> str:
    """The instruction for ``--print ARG``, refused (:class:`PromptInputError`)
    when it is longer than one message may be
    (``turn_input.MAX_USER_INPUT_CHARS``). ``missing`` says what is missing without one."""
    text = _resolve_prompt(arg, stdin, schema_from_stdin=schema_from_stdin, grace=grace, missing=missing)
    if len(text) > _FAST_MAX_USER_INPUT_CHARS:
        from openprogram.runtime.conversation.turn_admission.turn_input import input_too_large

        too_large = input_too_large(text)
        if too_large:
            raise PromptInputError(too_large)
    return text


def _resolve_prompt(arg: str | None, stdin: IO | None = None, *,
                    schema_from_stdin: bool = False,
                    grace: float | None = None, missing: Both = NO_PROMPT) -> str:
    """The instruction for ``--print ARG`` (``"-"`` when given no value).

    ``schema_from_stdin`` is ``--json-schema -``, which takes standard input
    for itself, so the instruction may not come from there. Raises
    :class:`PromptInputError` for an empty instruction or that conflict.
    """
    stream = sys.stdin if stdin is None else stdin
    wait = PIPED_INPUT_GRACE_S if grace is None else grace
    if arg is None or arg == FROM_STDIN:
        if schema_from_stdin:
            raise PromptInputError(Both("prompt and JSON schema cannot both read from stdin",
                                        "提示词和 JSON schema 不能都从标准输入读取"))
        if stream is None or is_tty(stream):
            raise PromptInputError(Both(f"{missing}: give it as text, or pipe it in", f"{missing.zh}：请直接写出，或通过管道传入"))
        text = read_all(stream)
        if not text.strip():
            raise PromptInputError(Both("the prompt read from stdin is empty", "从标准输入读取的内容为空"))
        return text
    if not arg.strip():
        raise PromptInputError(missing)
    if schema_from_stdin or stream is None or is_tty(stream):
        return arg
    piped = _first_within(stream, wait)
    if not piped or not piped.strip():
        return arg
    return with_piped_input(arg, piped)


__all__ = ["FROM_STDIN", "NO_PROMPT", "PIPED_INPUT_GRACE_S", "PromptInputError", "resolve_prompt",
           "with_piped_input"]
