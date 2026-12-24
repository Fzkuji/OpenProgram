"""request_secure_input — the person types a secret into a page or a command, unseen by the agent.

The tool looks at the page's fields or the command itself, so the form names
the website or the command OpenProgram found, not what the model says it is.
What is typed goes from the form into the field or the terminal
(``runtime/permissions/approvals/secure_input.py``); the result says only that
it was filled in.
"""
from __future__ import annotations

import re
from typing import Any

from openprogram.programs._host.runtime import ToolReturn, function

NAME = "request_secure_input"

DESCRIPTION = (
    "Ask the person to type a password, PIN, one-time code or other sign-in "
    "detail themselves, straight into a page of OpenProgram's browser or into a "
    "command that waits for it. OpenProgram shows them a protected form that "
    "names the website or the command; what they type is never shown to you, "
    "and you learn only that it was filled in. Use it at every sign-in instead "
    "of asking for the secret in the conversation, and never type a secret "
    "yourself. Run no script (evaluate) in such a page before. For a page, name its text fields by their refs from get_state "
    "(up to 6, for example the user name and the password); then submit the page "
    "with its own button. For a command started with tty=true, pass the "
    "session_id that bash returned; Enter is pressed after the value. In the "
    "person's own browser (computer_use with app), ask them to type it there."
)

_FIELD = {
    "type": "object",
    "properties": {
        "element": {"type": "string", "description": "The field's ref from get_state, such as e12."},
        "role": {"type": "string", "description": "Without a ref: its role, such as textbox."},
        "name": {"type": "string", "description": "With role: its accessible name."},
        "label": {"type": "string", "description": "What the form calls it if the page itself gives it no label."},
    },
}
_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "fields": {"type": "array", "minItems": 1, "maxItems": 6, "items": _FIELD,
                   "description": "Page: the fields to fill in, in order."},
        "tab": {"type": "string", "description": "Page: its tab id. Omit for the tab you used last."},
        "session_id": {"type": "string", "description": "Command: the session that waits for one line of input."},
        "reason": {"type": "string",
                   "description": "One short sentence, in the person's language, saying what this is for."},
    },
}

_USER_NAME = re.compile(r"\b(user ?name|user|login|account|e-?mail)\b|用户名|账号|帳號", re.IGNORECASE)


def kind_of(prompt: str) -> str:
    """What a command's last line asks for: its input is hidden unless it asks for a name."""
    from openprogram.runtime.permissions.approvals.secure_input import secret_kind

    return secret_kind(prompt) or ("text" if _USER_NAME.search(prompt) else "password")


def _error(text: str) -> ToolReturn:
    return ToolReturn(text=f"Error: {text}", is_error=True)


def _nobody() -> str:
    """Why no person can be asked in this run, or an empty string."""
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.permissions.attended import stepped_away
    from openprogram.runtime.permissions.policy import nobody_answers
    from openprogram.state.facts.execution import current_session_id

    session = current_session_id()
    if not session:
        return "this run has no conversation the form could be shown in"
    request = get_turn_request()
    if request is not None and nobody_answers(request):
        return "nobody is there to fill it in: this run was started without a person"
    if stepped_away(session):
        return "the person turned on Unattended for this conversation"
    return ""


def _asked_by() -> dict[str, str]:
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.permissions.approvals.approval import _asker_metadata

    request = get_turn_request()
    return _asker_metadata(request) if request is not None else {}


def _cancelled() -> bool:
    from openprogram.host.cancellation import Cancelled, check_cancelled

    try:
        check_cancelled()
    except Cancelled:
        return True
    return False


def _recorded() -> bool:
    """Whether a video of the OpenProgram window is being recorded, which could show the form."""
    from openprogram.programs._host import services

    browser = services.lookup("browser")
    return browser is not None and browser.tabs.recording()


class _Page:
    """Fields of a page in the App's browser."""

    def __init__(self, tab: str, fields: list[dict[str, Any]]) -> None:
        from openprogram.programs._host import services
        from openprogram.programs.tools.computer_use.computer_use.context import _session_id, operator

        browser = services.lookup("browser")
        if browser is None:
            raise ValueError("the browser is not enabled")
        rows = [{"key": f"f{number}", **{key: str(row.get(key) or "") for key in ("element", "role", "name", "label")}}
                for number, row in enumerate(fields, 1)]
        self.driver = browser.tabs.driver()
        self.form = browser.open_fields(tab, rows, operator(_session_id()))
        self.shown = {"target": "page", **self.form.shown}

    def look(self) -> str:
        return self.driver.fields_gone(self.form)

    def deliver(self, values: dict[str, str]) -> None:
        self.driver.fill_fields(self.form, values)

    def close(self) -> None:
        self.driver.close_fields(self.form)

    def done(self) -> str:
        labels = ", ".join(row["label"] or "a field without a label" for row in self.shown["fields"])
        return (f"The person filled in {labels} on {self.shown['site']} (tab {self.form.tab.id}). What they typed is "
                "not shown to you. Submit the page with its own button unless it went on by itself; get_state "
                "shows where it is.")


class _Command:
    """The line a running command waits for."""

    def __init__(self, session_id: str, label: str) -> None:
        from openprogram.host.processes import ProcessStore
        from openprogram.host.processes.store import LIVE
        from openprogram.programs.tools.files.bash import session

        self.id = session_id
        with ProcessStore().held() as store:
            record = session.find(store, session_id)
            if record is None:
                raise ValueError(f"no command session {session_id} in this conversation")
            if record["status"] not in LIVE:
                raise ValueError(f"the command of session {session_id} has ended")
            if record.get("tty") and not record.get("private_input"):
                raise ValueError("this command was started by an earlier version of OpenProgram, which cannot type "
                                 "a protected value into it. End it and run it again")
            if not record.get("private_input"):
                raise ValueError("this command takes no input: it was started without tty. Run it again with "
                                 "tty=true and ask once it waits for the value")
            self.asks = self._last_line(store)
        self.shown = {"target": "command", "command": str(record.get("command") or "")[:2000], "asks": self.asks,
                      "fields": [{"name": "f1", "label": label or self.asks.rstrip(" :：>"),
                                  "kind": kind_of(self.asks or label)}]}

    def _last_line(self, store) -> str:
        from openprogram.host.processes.progress import last_line

        return last_line(store.output(self.id, last=4096).encode("utf-8", "replace")) or ""

    def look(self) -> str:
        from openprogram.host.processes import ProcessStore
        from openprogram.host.processes.store import LIVE

        with ProcessStore().held() as store:
            record = store.get(self.id)
            if record is None or record["status"] not in LIVE:
                return "the command has ended"
            return "" if self._last_line(store) == self.asks else "the command went on and asks for something else"

    def deliver(self, values: dict[str, str]) -> None:
        from openprogram.host.processes import ProcessStore, channel
        from openprogram.runtime.permissions.approvals.secure_input import NotFilled

        gone = self.look()
        if gone:
            raise NotFilled("secure_input_moved_on", gone, closes=True)
        if not channel.type_private(ProcessStore().get(self.id), values["f1"]):
            raise NotFilled("secure_input_failed", "the command did not take it", closes=True)

    def close(self) -> None:
        pass

    def done(self) -> str:
        return (f"The person typed it into session {self.id} and Enter was pressed. What they typed is not shown to "
                "you. Call write_stdin with this session_id and empty chars to see what the command does now.")


@function(name=NAME, description=DESCRIPTION, parameters=_PARAMETERS, max_result_weight=2_500, toolset=["core"])
def request_secure_input(fields: list | None = None, tab: str | None = None, session_id: str | None = None,
                         reason: str | None = None) -> str | ToolReturn:
    from openprogram.host.cancellation import check_cancelled
    from openprogram.runtime.permissions.approvals import secure_input

    nobody = _nobody()
    if nobody:
        return _error(f"the form was not shown, because {nobody}. Go on without signing in, or say in your reply "
                      "what the person has to do.")
    rows = fields if isinstance(fields, list) else []
    if any(not isinstance(row, dict) for row in rows):
        return _error("each entry of fields is an object with element, or role and name.")
    if (tab or len(rows) > 1) if session_id else not rows:
        return _error("pass fields for a page, or session_id for a command that waits for one line.")
    if len(rows) > secure_input.MAX_FIELDS:
        return _error(f"a form has at most {secure_input.MAX_FIELDS} fields.")
    if _recorded():
        return _error("a video of the OpenProgram window is being recorded and could show what the person types. "
                      "End it with stop_video_recording, then ask again.")
    try:
        target = (_Command(str(session_id).strip(), str((rows[0] if rows else {}).get("label") or "").strip()[:80])
                  if session_id else _Page(str(tab or "").strip(), rows))
    except PermissionError:
        return _error("this run may not use the browser.")
    except (ValueError, OSError) as exc:
        return _error(str(exc))
    try:
        labels = ", ".join(row["label"] for row in target.shown["fields"] if row["label"])
        why = " ".join(str(reason or "").split())[:300]
        # The form says that ``reason`` is the agent's; the rest was read from the page or the command.
        shown = {**target.shown, **({"reason": why} if why else {})}
        outcome = secure_input.ask(
            {"prompt": why or labels, "secure_form": shown, **_asked_by()},
            tuple(row["name"] for row in shown["fields"]), _as_not_filled(target.deliver),
            look=target.look, cancelled=_cancelled,
        )
    except secure_input.NoForm as exc:
        return _error(f"the form was not shown, because {exc}.")
    finally:
        target.close()
    if outcome.status == "filled":
        return target.done()
    check_cancelled()
    if outcome.status == "declined":
        wrote = f" and wrote: {outcome.note}" if outcome.note else ""
        return (f"The person declined to fill in the form{wrote}. Do not ask for the value in another way. Respond to "
                "what they wrote, or go on without it.")
    if outcome.status == "timeout":
        return ("The person did not fill in the form within 10 minutes, so it was closed. Tell them what is waiting; "
                "ask again when they are back.")
    return _error(f"the form was not filled in: {outcome.note}. Look at it again and ask once more if it is still "
                  "needed.")


def _as_not_filled(deliver):
    """``deliver`` with the browser's refusals as the form's."""
    def fill(values: dict[str, str]) -> None:
        from openprogram.runtime.permissions.approvals.secure_input import NotFilled

        try:
            deliver(values)
        except NotFilled:
            raise
        except Exception as exc:  # noqa: BLE001 - its text may contain the value
            code = getattr(exc, "code", None)
            if not isinstance(code, str) or not hasattr(exc, "closes"):
                raise NotFilled("secure_input_failed", "the value could not be put into its field", closes=True) from None
            raise NotFilled(code, str(exc), closes=exc.closes) from None
    return fill


# A run that the Worker's restart cut off while the form was open asks again: nothing was filled in.
object.__setattr__(request_secure_input, "_resumable", True)

SPEC: dict[str, Any] = {"name": NAME, "description": DESCRIPTION, "parameters": _PARAMETERS}

__all__ = ["DESCRIPTION", "NAME", "SPEC", "kind_of", "request_secure_input"]
