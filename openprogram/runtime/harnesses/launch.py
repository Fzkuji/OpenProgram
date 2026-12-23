"""How an outside agent's program is started, its message among the arguments.

On macOS and Linux an argv is started as it is. Windows adds two limits. An agent
installed as a batch file (npm's ``claude.cmd``, Cursor's ``cursor-agent.cmd``) goes
through ``cmd.exe``, which reads a command line by its own rules and cannot carry a line
break; and a command line has a longest length. :func:`command` gives the program behind
npm's batch file, so a message never reaches ``cmd.exe`` there; :func:`start_argv` quotes
an argv for any other batch file and refuses one Windows would cut or not start.
"""
from __future__ import annotations

import os
import subprocess
import sys
from typing import Mapping, Optional

#: The longest command line ``CreateProcess`` takes, without the NUL that ends it.
WINDOWS_COMMAND_LINE = 32_766
#: The longest command given to a batch file. ``cmd.exe`` runs at most 8,191 characters, and
#: the batch file repeats its arguments on a line of its own, after the paths of its program
#: and script: 1,000 characters are left for those.
BATCH_COMMAND_LINE = 8_191 - 1_000


class CommandLineError(ValueError):
    """An argv Windows cannot hand to the program as it is; the text is for the person."""


class CommandLineTooLong(CommandLineError):
    pass


def is_batch(program: str) -> bool:
    return sys.platform == "win32" and program.lower().endswith((".cmd", ".bat"))


def command(program: str) -> list[str]:
    """The start of the argv that runs ``program``, which its arguments follow: the program
    npm's batch file runs, else ``program`` itself."""
    if is_batch(program):
        from openprogram.host._platform.terminal import cmd_script_arguments
        argv = cmd_script_arguments(program, [""])
        if argv[-1] == "":  # the argument is still one of its own: no cmd.exe in between
            return argv[:-1]
    return [program]


def start_argv(argv: list[str], env: Optional[Mapping[str, str]] = None) -> list[str]:
    """``argv``, complete, as ``subprocess`` starts it with every argument as given; ``env``
    is the environment it gets. Raises :class:`CommandLineError` where Windows cannot."""
    if sys.platform != "win32":
        return argv
    name, longest = os.path.basename(argv[0]), WINDOWS_COMMAND_LINE
    if is_batch(argv[0]):
        from openprogram.host._platform.terminal import cmd_script_arguments
        try:
            started = cmd_script_arguments(argv[0], argv[1:], env)
        except ValueError as exc:
            raise CommandLineError(
                f"{argv[0]} is a batch file, and Windows cannot pass a message with line breaks to one. "
                "Install the agent's own program, or send the message as one line.") from exc
        if started[1:2] == ["/d"]:
            longest = BATCH_COMMAND_LINE
        argv = started
    length = len(subprocess.list2cmdline(argv).encode("utf-16-le", "surrogatepass")) // 2
    if length > longest:
        raise CommandLineTooLong(
            f"the message is too long: Windows starts {name} with at most {longest:,} characters, and this one "
            f"needs {length:,}. Shorten it, or save the long text in a file and name the file in the message.")
    return argv
