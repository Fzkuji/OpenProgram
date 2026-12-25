"""A stand-in ``agy`` for the Antigravity engine's tests.

``agy -p <prompt> --output-format json [-r <id>] [--model <m>] [--mode plan]`` writes the
conversation's transcript in ``FAKE_AGY_HOME/brain/<id>/`` step by step, as agy does, then
prints the envelope and exits. Each run takes the next turn of ``FAKE_AGY_SCENARIO`` (a JSON
list): ``steps`` to write after the person's message (``{"run": [...]}`` runs a program instead), ``envelope`` fields (``null`` prints
none), ``exit``, ``sleep`` before ending, ``stderr``, ``unread`` (ends without writing the
message). Every run is logged to ``FAKE_AGY_LOG``.
``agy models`` lists two models.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

TRANSCRIPT = Path(".system_generated") / "logs" / "transcript_full.jsonl"


def main(argv: list[str]) -> int:
    home = Path(os.environ["FAKE_AGY_HOME"])
    log = Path(os.environ["FAKE_AGY_LOG"])
    with open(log, "a") as fh:
        fh.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "pid": os.getpid(),
                             "path": os.environ.get("PATH", "")}) + "\n")
    if argv[:1] == ["models"]:
        print("Available models:\n* gemini-3-flash  Gemini 3 Flash (default)\n  gemini-3-flash-lite\n  gemini-3-pro")
        return 0
    prompt, cid = None, None
    k = 0
    while k < len(argv):
        arg = argv[k]
        if arg in ("-p", "--print", "--prompt"):
            prompt, k = argv[k + 1], k + 2
            continue
        if arg.startswith("--prompt="):
            prompt = arg.split("=", 1)[1]
        elif arg in ("-r", "--conversation"):
            cid, k = argv[k + 1], k + 2
            continue
        k += 1
    state = Path(os.environ["FAKE_AGY_STATE"])
    turn = int(state.read_text()) if state.exists() else 0
    state.write_text(str(turn + 1))
    turns = json.loads(Path(os.environ["FAKE_AGY_SCENARIO"]).read_text())
    script = turns[turn] if turn < len(turns) else {}
    cid = cid or f"conv-{turn + 1}"
    path = home / "brain" / cid / TRANSCRIPT
    path.parent.mkdir(parents=True, exist_ok=True)
    index = len(path.read_text().splitlines()) if path.exists() else 0

    def write(step: dict) -> None:
        nonlocal index
        step = {"step_index": index, "status": "DONE", "created_at": "2026-12-01T05:06:46Z", **step}
        index += 1
        with open(path, "a") as fh:
            fh.write(json.dumps(step) + "\n")

    if not script.get("unread"):
        write({"source": "USER_EXPLICIT", "type": "USER_INPUT",
               "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>"})
    for step in script.get("steps") or []:
        time.sleep(0.05)
        if "run" in step:
            subprocess.run(step["run"], check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        else:
            write(step)
    if script.get("stderr"):
        print(script["stderr"], file=sys.stderr, flush=True)
    time.sleep(float(script.get("sleep") or 0))
    envelope = script.get("envelope", {})
    if envelope is not None:
        print(json.dumps({"conversation_id": cid, "status": "SUCCESS", "response": "", "duration_seconds": 1.0,
                          "usage": {}, "denied_actions": [], "num_turns": 1, **envelope}, indent=2))
    return int(script.get("exit") or 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
