"""A stand-in for ``wsl.exe``: one distribution, whose programs are this computer's POSIX shell's.

``python fake_wsl.py <home> <running 0|1> <shell folder> <wsl.exe arguments…>``. Every call is appended to
``<home>/../calls.jsonl``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

NAME = "Ubuntu-24.04"


def main() -> int:
    home, running, shell_folder, *args = sys.argv[1:]
    with open(Path(home).parent / "calls.jsonl", "a", encoding="utf-8") as calls:
        calls.write(json.dumps({"args": args, "utf8": os.environ.get("WSL_UTF8")}) + "\n")
    if args[:1] == ["--list"]:
        print(NAME if running == "1" else "There are no running distributions.")
        return 0 if running == "1" else -1
    if args[0] != "--distribution" or args[2] != "--exec":
        print(f"unexpected arguments: {args}", file=sys.stderr)
        return -1
    if args[1] != NAME:
        # As wsl.exe before it had WSL_UTF8 says it.
        sys.stdout.buffer.write("There is no distribution with the supplied name.\r\n".encode("utf-16-le"))
        return -1
    program = str(Path(shell_folder, args[3] + (".exe" if os.name == "nt" else "")))
    env = {**os.environ, "HOME": home, "PATH": shell_folder + os.pathsep + os.environ.get("PATH", "")}
    return subprocess.run([program if Path(program).exists() else args[3], *args[4:]], env=env).returncode


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    # wsl.exe exits with -1; a POSIX exit code has eight bits.
    os._exit(code if os.name == "nt" else code & 0xFF)
