"""A stand-in for ``wsl.exe``: one distribution, whose programs are this computer's POSIX shell's.

``python fake_wsl.py <home> <running 0|1> <shell folder> <wsl.exe arguments…>``. Every call is appended to
``<home>/../calls.jsonl``.

On Windows it reads what follows ``--exec`` as ``wsl.exe`` does: that part of its own command line, as it
was written, is split with ``CommandLineToArgvW`` (``WslClient.cpp``, ``SetExecMode``). No shell expands it.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

NAME = "Ubuntu-24.04"


def program_arguments(args: list[str]) -> list[str]:
    """The arguments after ``--exec`` or ``-e``."""
    option = next(arg for arg in args if arg in ("--exec", "-e"))
    if os.name != "nt":
        return args[args.index(option) + 1:]
    import ctypes
    from ctypes import wintypes
    line = ctypes.windll.kernel32.GetCommandLineW
    line.restype = wintypes.LPWSTR
    split = ctypes.windll.shell32.CommandLineToArgvW
    split.restype = ctypes.POINTER(wintypes.LPWSTR)
    split.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    count = ctypes.c_int()
    found = split(line().split(f" {option} ", 1)[1], ctypes.byref(count))
    return [found[index] for index in range(count.value)]


def main() -> int:
    home, running, shell_folder, *args = sys.argv[1:]
    with open(Path(home).parent / "calls.jsonl", "a", encoding="utf-8") as calls:
        calls.write(json.dumps({"args": args, "utf8": os.environ.get("WSL_UTF8")}) + "\n")
    if args[:1] == ["--list"]:
        print(NAME if running == "1" else "There are no running distributions.")
        return 0 if running == "1" else -1
    if args[0] not in ("--distribution", "-d") or args[2] not in ("--exec", "-e"):
        print(f"unexpected arguments: {args}", file=sys.stderr)
        return -1
    if args[1] != NAME:
        # As wsl.exe before it had WSL_UTF8 says it.
        sys.stdout.buffer.write("There is no distribution with the supplied name.\r\n".encode("utf-16-le"))
        return -1
    name, *rest = program_arguments(args)
    program = str(Path(shell_folder, name + (".exe" if os.name == "nt" else "")))
    env = {**os.environ, "HOME": home, "PATH": os.pathsep.join([str(Path(home, "bin")), shell_folder, os.environ.get("PATH", "")])}
    return subprocess.run([program if Path(program).exists() else name, *rest], env=env).returncode


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    # wsl.exe exits with -1; a POSIX exit code has eight bits.
    os._exit(code if os.name == "nt" else code & 0xFF)
