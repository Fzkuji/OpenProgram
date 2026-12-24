"""A stand-in for ``ssh``: one host, whose login shell is this computer's POSIX shell.

``python fake_ssh.py <home> <reachable 0|1> <shell folder> <ssh arguments…>``. As ``sshd`` does, it hands
the command to the account's shell as one string. Every call is appended to ``<home>/../calls.jsonl``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

#: The options of ``ssh`` used here that take a value.
_WITH_VALUE = ("-o", "-S", "-p", "-i")


def main() -> int:
    home, reachable, shell_folder, *args = sys.argv[1:]
    with open(Path(home).parent / "calls.jsonl", "a", encoding="utf-8") as calls:
        calls.write(json.dumps({"args": args}) + "\n")
    while args and args[0].startswith("-"):
        del args[:2 if args[0] in _WITH_VALUE else 1]
    target, *command = args
    if reachable != "1":
        print(f"ssh: connect to host {target} port 22: Connection refused", file=sys.stderr)
        return 255
    shell = str(Path(shell_folder, "sh" + (".exe" if os.name == "nt" else "")))
    env = {**os.environ, "HOME": home, "PATH": os.pathsep.join([str(Path(home, "bin")), shell_folder, os.environ.get("PATH", "")])}
    return subprocess.run([shell, "-c", " ".join(command)], env=env, cwd=home).returncode


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
