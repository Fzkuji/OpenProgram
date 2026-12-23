"""A process that converts and is killed at a chosen moment: ``python -m tests.support.convert_worker <state> [<n>]``.

It kills itself before the ``n``-th change of a folder, or of a file outside SQLite. Without ``n`` it prints how many there are.
"""
from __future__ import annotations

import os
import signal
import sys

#: What Python tells before it makes one of these.
CHANGES = frozenset({"os.rename", "os.mkdir", "os.link", "os.remove", "os.rmdir", "os.replace", "shutil.copytree"})


def main() -> None:
    from openprogram.operations.convert_records import convert_some

    state, at = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 0
    seen = 0

    def hook(event: str, _args: tuple[object, ...]) -> None:
        nonlocal seen
        if event in CHANGES:
            seen += 1
            if seen == at:
                os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))
    sys.addaudithook(hook)
    convert_some(state)
    print(seen)


if __name__ == "__main__":
    main()
