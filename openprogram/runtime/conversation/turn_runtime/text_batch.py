"""The text of a streaming reply goes on in one piece per interval, not per provider delta.

Each piece costs one line in the conversation's log, written before its frame
is sent (``stream_tap``), and one frame to every reader. A provider sends up to
a few hundred deltas a second, of a few characters each.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional

#: The least time between two pieces of text, in seconds. A Worker that is
#: killed loses at most the text received in it, which nobody was shown yet.
TEXT_BATCH_SECONDS = 0.03


class TextBatch:
    """Passes a turn's frames on, joining text or reasoning that arrives within ``TEXT_BATCH_SECONDS``.

    The first piece goes at once, and so does everything after a quiet
    interval. Any other frame sends the text before it first, so the order
    stays. It belongs to the event loop the turn runs on: a timer there sends
    what no later frame has.
    """

    def __init__(self, send: Callable[[dict], Any]) -> None:
        self._send = send
        self._loop = asyncio.get_running_loop()
        self._held: Optional[dict] = None
        self._texts: list[str] = []
        self._timer: Optional[asyncio.TimerHandle] = None
        self._next_at = 0.0
        self._failure: Optional[BaseException] = None

    def __call__(self, env: dict) -> None:
        text = _text_of(env)
        if text is None:
            self.flush()
            self._send(env)
            return
        if self._held is not None and _without_text(self._held) == _without_text(env):
            self._texts.append(text)
            return
        self.flush()
        wait = self._next_at - self._loop.time()
        if wait <= 0:
            self._pass_on(env)
        else:
            self._held, self._texts = env, [text]
            self._timer = self._loop.call_later(wait, self._interval_over)

    def flush(self) -> None:
        """Send the text held back; raises what sending it from the timer raised."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        failure, self._failure = self._failure, None
        if failure is not None:
            raise failure
        held, self._held = self._held, None
        if held is not None:
            data = held["data"]
            self._pass_on({**held, "data": {**data, "event": {**data["event"], "text": "".join(self._texts)}}})

    def _pass_on(self, env: dict) -> None:
        try:
            self._send(env)
        finally:
            # From the end: a slow disk must not make every delta its own write again.
            self._next_at = self._loop.time() + TEXT_BATCH_SECONDS

    def _interval_over(self) -> None:
        self._timer = None
        try:
            self.flush()
        except BaseException as error:  # noqa: BLE001 - raised where the turn sends its next frame
            self._failure = error


def _text_of(env: dict) -> Optional[str]:
    """The text a frame adds to the reply, None for any other frame."""
    data = env.get("data") if env.get("type") == "chat_response" else None
    if not isinstance(data, dict) or data.get("type") != "stream_event":
        return None
    event = data.get("event")
    if not isinstance(event, dict) or event.get("type") not in ("text", "thinking"):
        return None
    text = event.get("text")
    return text if isinstance(text, str) else None


def _without_text(env: dict) -> dict:
    data = env["data"]
    return {**data, "event": {key: value for key, value in data["event"].items() if key != "text"}}
