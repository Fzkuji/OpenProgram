"""``openprogram execution wait-fill``: a protected form, filled in on the terminal."""
from __future__ import annotations

import sys
import urllib.parse
import uuid
from typing import Any

from openprogram.interfaces.cli import terminal, worker_client

_REFUSED = {
    "secure_input_incomplete": "Every field needs a value.",
    "secure_input_too_long": "One of the entries is longer than its field takes.",
    "secure_input_not_text": "An entry is one line of text.",
    "secure_input_busy": "The agent is using this page right now. Try again in a moment.",
    "secure_input_moved_on": "The page or the command has changed since the question, so nothing was filled in.",
    "secure_input_failed": "The page or the command did not take it.",
    "secure_input_unavailable": "The run that asked has ended. Nothing was filled in.",
}
_KINDS = {"password": "Password", "pin": "PIN", "code": "One-time code"}


def _line(value: Any) -> str:
    """One line of what a page or a command says, without what a terminal would act on."""
    return terminal.clip(" ".join(str(value or "").split()), 600)


def _open_form(answer: Any, wait_id: str | None) -> dict[str, Any] | None:
    asked = answer.get("questions") if isinstance(answer, dict) else None
    forms = [one for one in asked or [] if isinstance(one, dict) and one.get("kind") == "secure_input"]
    return next((one for one in forms if wait_id in (None, one.get("id"))), None)


def fill(session_id: str, *, wait_id: str | None = None) -> int:
    endpoint = worker_client.require_backend_endpoint()
    _, answer = worker_client.request(
        endpoint, "GET", f"/api/questions?session_id={urllib.parse.quote(session_id, safe='')}")
    wait = _open_form(answer, wait_id)
    form = (wait or {}).get("secure_form")
    if wait is None or not isinstance(form, dict):
        print("No protected form is open in this conversation.", file=sys.stderr)
        return 1

    if form.get("target") == "command":
        print(f"Protected form for a command: {_line(form.get('command'))}")
        if form.get("asks"):
            print(_line(form["asks"]))
        print("Goes only into this command, followed by Enter. The agent does not get it, and it is not saved.")
    else:
        print(f"Protected form for {_line(form.get('site'))}: {_line(form.get('address'))}")
        if form.get("embedded_in"):
            print(f"In a frame of: {_line(form['embedded_in'])}")
        if form.get("local"):
            print("A program on this computer serves this page, not a website. "
                  "It gets what you enter, also if the agent started it.")
        if form.get("insecure"):
            print("This page is not encrypted (http). Others on the network can read what you enter.")
        print("Goes only into this page's fields. The agent does not get it, and it is not saved.")
    if form.get("reason"):
        print(f"The agent's reason: {_line(form['reason'])}")

    values = {}
    try:
        for field in form.get("fields") or []:
            label = _line(field.get("label")) or _KINDS.get(field.get("kind"), "Value")
            values[field["name"]] = terminal.read_secret(f"{label} (not shown): ")
    except (EOFError, KeyboardInterrupt):
        print("\nNothing was filled in. The form is still open.", file=sys.stderr)
        return 130
    status, answer = worker_client.request(endpoint, "POST", "/api/execution/wait/secure-input", {
        "type": "execution.command", "action": "execution.wait.answer",
        "command_id": f"cli-form-{uuid.uuid4().hex}",
        "execution_id": wait["execution_id"], "expected_version": wait["expected_version"],
        "payload": {"wait_id": wait["id"], "generation": wait["wait_generation"]}, "values": values,
    })
    command = answer.get("command") if isinstance(answer, dict) else None
    if isinstance(command, dict) and command.get("status") == "applied":
        print("Filled in.")
        return 0
    code = (command or {}).get("rejection_code") or (answer.get("error") if isinstance(answer, dict) else None)
    print(_REFUSED.get(str(code), f"Not accepted ({code or f'worker returned {status}'})."), file=sys.stderr)
    return 1
