"""Isolated runtime and evaluator entry points. Called only by the CLI."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys


def _offline(event, args):
    # An event loop on Windows wakes itself through a pair of sockets the
    # standard library connects over loopback.
    if (sys.platform == "win32" and event == "socket.connect"
            and sys._getframe(1).f_code is socket.socketpair.__code__):
        return
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        raise PermissionError("offline evaluation")


def main():
    mode, checkout, task, index, disabled = sys.argv[1:]
    if (not sys.flags.isolated or Path.home() != Path.cwd()
            or Path(os.environ["OPENPROGRAM_DATA_DIR"]) != Path.cwd() / "state"):
        raise RuntimeError("isolated worker required")
    sys.addaudithook(_offline)
    # Pin the production package before exposing the evaluator's scripts
    # and stream encoder. An installed editable package is not a fallback.
    sys.path.insert(0, checkout)
    import openprogram

    if Path(openprogram.__file__).resolve().parent != Path(checkout) / "openprogram":
        raise ImportError("unexpected OpenProgram checkout")
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    observed = Path("observed.json")
    if mode == "run":
        from scripts.testing.harness_scenarios.trial import run

        observed.write_text(json.dumps(run(task, int(index), disabled)), encoding="utf-8")
    elif mode == "score":
        from scripts.testing.harness_scenarios.score import evaluate

        result = evaluate(task, int(index), disabled, json.loads(observed.read_text(encoding="utf-8")))
        Path("result.json").write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
    else:
        raise ValueError("unknown mode")


if __name__ == "__main__":
    main()
