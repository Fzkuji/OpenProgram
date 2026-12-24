"""A process that converts and is killed at a chosen moment: ``python -m tests.support.convert_worker <state> [<n>]``.

It kills itself before the ``n``-th change: of a folder, of a file outside SQLite, or a write of a database, so also between two
of them. Without ``n`` it prints how many there are.

``python -m tests.support.convert_worker --serve`` loads the conversion once, and for each line ``["<state>", <n>]`` runs that
in a process forked from it, whose exit code it answers with.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import traceback
from typing import Any

#: What Python tells before it makes one of these.
CHANGES = frozenset({"os.rename", "os.mkdir", "os.link", "os.remove", "os.rmdir", "os.replace", "shutil.copytree"})


def main() -> None:
    if sys.argv[1] == "--serve":
        serve()
    else:
        convert(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 0)


def serve() -> None:
    import openprogram.operations.convert_records  # noqa: F401  # what the forked ones would each load

    for line in sys.stdin:
        child = os.fork()
        if child == 0:
            try:
                convert(*json.loads(line))
            except BaseException:
                traceback.print_exc()
                os._exit(1)
            sys.stdout.flush()
            os._exit(0)
        print(json.dumps({"exit": os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])}), flush=True)


def convert(state: str, at: int) -> None:
    from openprogram.operations.convert_records import convert_some
    from openprogram.state.store.record.database import Database

    seen, transaction = 0, Database._transaction

    def changes() -> None:
        nonlocal seen
        seen += 1
        if seen == at:
            os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))

    def counted(self: Database, begin: Any) -> Any:
        changes()
        return transaction(self, begin)
    Database._transaction = counted     # type: ignore[method-assign]
    sys.addaudithook(lambda event, _args: changes() if event in CHANGES else None)
    convert_some(state)
    if not at:
        print(seen)


if __name__ == "__main__":
    main()
