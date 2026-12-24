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
import threading
import time
from typing import Callable, Mapping, Optional

from openprogram.runtime.harnesses import kept

#: The longest command line ``CreateProcess`` takes, without the NUL that ends it.
WINDOWS_COMMAND_LINE = 32_766
#: The longest command given to a batch file. ``cmd.exe`` runs at most 8,191 characters, and
#: the batch file repeats its arguments on a line of its own, after the paths of its program
#: and script: 1,000 characters are left for those.
BATCH_COMMAND_LINE = 8_191 - 1_000


class CommandLineError(ValueError):
    """An argv Windows cannot hand to the program as it is; the text is for the person."""

    def __init__(self, message: str, *, zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh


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


#: What each program said its version is: its file (``kept.stamp_of``), the version, when asked.
_versions: dict[str, tuple[list, str, float]] = {}
_versions_lock = threading.Lock()
#: A program that did not say its version is asked again after this long.
UNKNOWN_VERSION_SECONDS = 60.0
#: An answer this new stands for one asked for again.
_REPEATED_SECONDS = 1.0


def _said_version(program: str, stamp: list) -> Optional[tuple[str, float]]:
    """What the program at ``stamp`` said last and when, None for nothing. What it said to the
    Worker before this one is as old as an answer can be."""
    with _versions_lock:
        known = _versions.get(program)
        if known is None and kept.in_worker():
            version = kept.get(f"version of {program}", stamp)
            if version:
                known = _versions[program] = (stamp, version, float("-inf"))
    return known[1:] if known and known[0] == stamp else None


def version_of(program: str, ask: Callable[[str], str]) -> str:
    """The version ``program`` said last, by ``ask(program)``, while its file is the same one: for
    who must not wait for a process. The file can be a version manager's launcher, which an update
    of the program behind it leaves as it is, so each reading of a harness asks again
    (:func:`ask_version`). "" for a program that is gone or does not say."""
    stamp = kept.stamp_of(program)
    if not stamp or len(stamp) == 1:
        return ""
    said = _said_version(program, stamp)
    if said and (said[0] or time.monotonic() - said[1] < UNKNOWN_VERSION_SECONDS):
        return said[0]
    return ask_version(program, ask)


def ask_version(program: str, ask: Callable[[str], str]) -> str:
    """The version ``ask(program)`` gives now, kept for :func:`version_of`, in the next Worker too.
    One that does not say it this time has the version it said last, while its file is the same."""
    stamp = kept.stamp_of(program)
    if not stamp or len(stamp) == 1:
        return ""
    said = _said_version(program, stamp)
    if said and time.monotonic() - said[1] < _REPEATED_SECONDS:
        return said[0]
    version = ask(program) or (said[0] if said else "")
    with _versions_lock:
        _versions[program] = (stamp, version, time.monotonic())
    if version and kept.in_worker():
        kept.put(f"version of {program}", stamp, version)
    return version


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
                "Install the agent's own program, or send the message as one line.",
                zh=f"{argv[0]} 是批处理文件，Windows 不能把带换行的消息传给它。请安装这个 Agent 自己的程序，或把消息写成一行。") from exc
        if started[1:2] == ["/d"]:
            longest = BATCH_COMMAND_LINE
        argv = started
    length = len(subprocess.list2cmdline(argv).encode("utf-16-le", "surrogatepass")) // 2
    if length > longest:
        raise CommandLineTooLong(
            f"the message is too long: Windows starts {name} with at most {longest:,} characters, and this one "
            f"needs {length:,}. Shorten it, or save the long text in a file and name the file in the message.",
            zh=f"消息太长：Windows 启动 {name} 时最多接受 {longest:,} 个字符，这条消息需要 {length:,} 个。"
               "请缩短它，或把长文本存成文件，在消息里写出文件名。")
    return argv
