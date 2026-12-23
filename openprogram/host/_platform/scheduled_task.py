"""What a Windows scheduled task runs, with a console that has no window.

A task starts in the user's own session, and a console program started there
gets a console window for as long as it runs; closing that window ends the
program. ``conhost.exe --headless`` gives the program a console without one.
It exits zero whatever the program returned, so the task's own retry policy
never sees a failure: the batch file that :func:`batch_file` writes repeats
the command instead.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence

#: The program of the task's action. Task Scheduler expands the variable.
CONSOLE_HOST = r"%SystemRoot%\System32\conhost.exe"

#: Without a priority a task gets 7, which is BELOW_NORMAL for its process and
#: for every process that one starts. 4 to 6 are the normal priority class.
PRIORITY = 4

RETRY_SECONDS = 60


def console_arguments(script) -> str:
    """The arguments :data:`CONSOLE_HOST` runs one batch file with.

    The console host splits them and quotes again only what holds a space, so
    the path ends in one, which Windows drops when it opens the file. cmd
    takes the quotes off a command that starts with one; it starts with ``if``.
    """
    return f'--headless cmd.exe /d /c if 1==1 "{script} "'


def _writable(name: str, value: str) -> str:
    """``value`` as a batch file spells it between quotes.

    Inside the quotes cmd reads ``&``, ``|``, ``^`` and spaces as text, and
    ``%`` is doubled. A double quote or a line break has no spelling there,
    so such a value is refused instead of being written wrong.
    """
    if any(character in value for character in '"\r\n\0'):
        raise ValueError(f"{name} cannot be written to a batch file: {value!r}")
    return value.replace("%", "%%")


def batch_set(name: str, value: str) -> str:
    """One ``set "NAME=value"`` line."""
    return f'set "{name}={_writable(name, value)}"'


def batch_argument(value: str) -> str:
    """One argument or path of a command line in a batch file."""
    if value and not any(character in value for character in " \t&|<>^()@!,;=%\"'`"):
        return value
    written = _writable("an argument", value)
    # Backslashes in front of the closing quote are doubled, or the last one escapes it.
    return f'"{written}{written[len(written.rstrip(chr(92))):]}"'


def batch_file(command: Sequence[str], log, *, environment: Mapping[str, str], directory=None,
               retries: int, retry_seconds: int = RETRY_SECONDS, retry_now=None,
               log_limit_bytes: int | None = None, log_generations: int = 3) -> str:
    """A batch file that runs ``command``, again after a failure, and appends its output to ``log``.

    With ``log_limit_bytes`` a larger log moves into numbered generations
    before each run: cmd opens the file for the whole run without write
    sharing, so the command itself cannot shorten it. ``retry_now`` is a file
    that ends the wait before a retry when another program creates it: Task
    Scheduler does not start a task whose batch file is still waiting.
    """
    output = f'"{_writable("the log path", str(log))}'  # The closing quote follows the suffix.

    def move(source: str, target: str) -> str:
        return f'move /y {output}{source}" {output}{target}" >nul 2>&1'

    lines = ["@echo off", *(batch_set(name, value) for name, value in environment.items())]
    if directory is not None:
        lines.append(f"cd /d {batch_argument(str(directory))}")
    # ping waits without a console input, which timeout refuses to do.
    wait = f'"%SystemRoot%\\System32\\ping.exe" -n {retry_seconds + 1} 127.0.0.1 >nul'
    if retry_now is not None:
        wait = (f"for /l %%? in (1,1,{retry_seconds}) do if not exist {batch_argument(str(retry_now))} "
                '"%SystemRoot%\\System32\\ping.exe" -n 2 127.0.0.1 >nul')
    # One block, which cmd reads whole before it runs any of it: this file may
    # be written again while the command runs. cmd replaces a loop variable in
    # every path of the loop's body, so its name is a character no path holds.
    lines += [
        "(",
        f"for /l %%? in (0,1,{retries}) do (",
        "  if not %%?==0 (",
        f"    {wait}",
        '    if not exist "%~f0" exit /b 0',  # The task was removed meanwhile.
        "  )",
    ]
    if retry_now is not None:
        lines.append(f"  del /f /q {batch_argument(str(retry_now))} >nul 2>&1")
    if log_limit_bytes is not None:
        lines += [
            f'  for %%? in ({output}") do if %%~z? geq {log_limit_bytes} {move("", ".0")} && (',
            *(f'    {move(f".{index}", f".{index + 1}")}' for index in range(log_generations - 1, -1, -1)),
            "  )",
        ]
    lines += [
        f'  {" ".join(batch_argument(part) for part in command)} >> {output}" 2>&1 && exit /b 0',
        ")",
        "exit /b 1",
        ")",
        "",
    ]
    if not "\r\n".join(lines).isascii():
        # cmd reads a batch file in the console code page; the file is UTF-8.
        lines.insert(1, "chcp 65001 >nul")
    return "\r\n".join(lines)


__all__ = ["CONSOLE_HOST", "PRIORITY", "RETRY_SECONDS", "batch_argument", "batch_file", "batch_set",
           "console_arguments"]
