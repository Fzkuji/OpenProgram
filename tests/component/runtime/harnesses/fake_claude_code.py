"""A stand-in for ``claude -p`` in stream-JSON mode.

``FAKE_CLAUDE_SCENARIO`` names a JSON file: a list with one entry per user
message, each a list of steps:

* ``{"send": {...}}`` writes that message (``$SESSION`` is filled in);
* ``{"ask": {...}}`` sends a ``can_use_tool`` control request and waits for the answer;
* ``{"wait_interrupt": true}`` reads until an ``interrupt`` control request, then ends the turn;
* ``{"fail": "<text>"}`` ends the turn with an error result;
* ``{"sleep": 0.5}`` waits;
* ``{"run": [...]}`` runs a program to its end, as a tool of the agent does;
* ``{"background": {...}}`` starts a process of its own, as a background task is one, and sends
  that message; ``{"background_ends": true}`` ends the last one started.

At the end of input it waits for its background processes, as ``claude -p`` does.

A turn whose last step sends a ``result`` ends with it. Otherwise the turn ends with a successful ``result``. The session id is
the one given by ``--session-id`` or ``--resume``, or a new one for
``--fork-session``. Every line read and the arguments are appended to
``FAKE_CLAUDE_LOG``.

``FAKE_CLAUDE_ACCOUNT`` names a JSON file with the ``account`` it reports, by config folder
(``""`` for the one a plain ``claude`` uses); a folder not in it reports none signed in.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid

LOG = os.environ.get("FAKE_CLAUDE_LOG")
SCENARIO = os.environ.get("FAKE_CLAUDE_SCENARIO")
STATE = os.environ.get("FAKE_CLAUDE_STATE")


def log(entry: dict) -> None:
    if LOG:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"pid": os.getpid(), **entry}) + "\n")


def account() -> dict:
    path = os.environ.get("FAKE_CLAUDE_ACCOUNT")
    said = json.load(open(path)) if path and os.path.exists(path) else {}
    return said.get(os.environ.get("CLAUDE_CONFIG_DIR") or "", {"tokenSource": "none", "apiProvider": "firstParty"})


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


background: list[subprocess.Popen] = []


def read() -> dict:
    line = sys.stdin.readline()
    if not line:
        for process in background:
            process.wait()
        log({"exit": "end of input"})
        sys.exit(0)
    message = json.loads(line)
    log({"in": message})
    return message


def next_turn() -> int:
    count = int(open(STATE).read() or 0) if STATE and os.path.exists(STATE) else 0
    if STATE:
        with open(STATE, "w") as handle:
            handle.write(str(count + 1))
    return count


def arg(name: str):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None


def main() -> None:
    log({"argv": sys.argv[1:], "cwd": os.getcwd(), "config": os.environ.get("CLAUDE_CONFIG_DIR"),
         "key": "ANTHROPIC_API_KEY" in os.environ})
    session = arg("--session-id") or arg("--resume")
    if "--fork-session" in sys.argv:
        session = str(uuid.uuid4())
    if session == "gone":
        sys.stderr.write("No conversation found with session ID: gone\n")
        sys.exit(1)
    started = False
    while True:
        message = read()
        if message.get("type") == "control_request":
            request = message.get("request") or {}
            asked = request.get("subtype") == "initialize"
            answer = {"models": [{"value": "default"}], "account": account()} if asked else {}
            send({"type": "control_response", "response": {"subtype": "success",
                                                           "request_id": message["request_id"], "response": answer}})
            continue
        if message.get("type") != "user":
            continue
        if not started:
            send({"type": "system", "subtype": "init", "session_id": session})
            started = True
        steps = json.loads(open(SCENARIO).read())
        index = next_turn()
        turn = steps[index] if index < len(steps) else []
        ended = False
        for step in turn:
            if "send" in step:
                send(json.loads(json.dumps(step["send"]).replace("$SESSION", session or "")))
            elif "sleep" in step:
                time.sleep(step["sleep"])
            elif "run" in step:
                subprocess.run(step["run"], check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            elif "background" in step:
                background.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                log({"background": background[-1].pid})
                send({"type": "system", "session_id": session, **step["background"]})
            elif "background_ends" in step:
                background.pop().kill()
            elif "ask" in step:
                send({"type": "control_request", "request_id": f"perm-{index}", "request": step["ask"]})
                while True:
                    answer = read()
                    if answer.get("type") == "control_response":
                        break
            elif step.get("wait_interrupt"):
                while True:
                    request = read()
                    if request.get("type") == "control_request" and request["request"].get("subtype") == "interrupt":
                        send({"type": "control_response", "response": {
                            "subtype": "success", "request_id": request["request_id"], "response": {}}})
                        break
                send({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": session})
                ended = True
                break
            elif "result" in step:
                send({"type": "result", "subtype": "success", "session_id": session, **step["result"]})
                ended = True
                break
            elif "fail" in step:
                send({"type": "result", "subtype": "success", "is_error": True, "result": step["fail"],
                      "session_id": session})
                ended = True
                break
        if not ended and not (turn and (turn[-1].get("send") or {}).get("type") == "result"):
            send({"type": "result", "subtype": "success", "is_error": False, "result": "", "session_id": session,
                  "modelUsage": {"claude-test": {"contextWindow": 200000}}})


if __name__ == "__main__":
    main()
