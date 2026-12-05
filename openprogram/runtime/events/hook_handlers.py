"""Hooks that are not shell commands: an HTTP endpoint or a model judgment.

A hook entry, in ``config.json``'s ``hooks`` or a plugin's hooks, names its
``type`` as Claude Code's do (``command`` is the default and runs through
``shell_hooks.py``):

* ``{"type": "http", "url": "...", "headers": {...}, "timeout": 30}`` posts
  the event as JSON to ``url``. On a gate event the reply decides: a JSON
  body with ``"decision": "block"`` (Claude Code's ``hookSpecificOutput.
  permissionDecision: "deny"`` too) or the status 403 denies, with
  ``reason`` (or the body's text) as the reason; anything else allows. On a
  notify event the request runs in the background and the reply is ignored.
  A header value may name an environment variable as ``$NAME`` or
  ``${NAME}``, so a token stays out of the file.
* ``{"type": "prompt", "prompt": "...", "timeout": 30}`` asks the background
  model (the last one used) to judge a gate event: ``$ARGUMENTS`` in the
  prompt stands for the event as JSON, which is appended when the prompt
  does not name it. The model answers ``{"ok": true}`` or ``{"ok": false,
  "reason": "..."}``; ``ok: false`` denies. A prompt hook on a notify event
  is skipped, as a shell hook on a transform event is.

Every hook fails open: a hook that cannot run, times out or answers
something unreadable allows the action, with a warning in the log.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import urllib.error
import urllib.request
from typing import Any, Callable

_log = logging.getLogger(__name__)

TYPES = ("command", "http", "prompt")
DEFAULT_TIMEOUT_S = 30.0

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def event_json(ev) -> str:
    from openprogram.runtime.events.shell_hooks import _event_json
    return _event_json(ev)


def _headers(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    expand = lambda value: _ENV.sub(lambda m: os.environ.get(m.group(1) or m.group(2), ""), value)
    return {str(k): expand(str(v)) for k, v in raw.items() if isinstance(v, (str, int, float))}


def _post(url: str, body: str, headers: dict[str, str], timeout_s: float) -> tuple[int, str]:
    request = urllib.request.Request(
        url, data=body.encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310 - the user's own hook URL
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def denial(status: int, text: str) -> str | None:
    """The reason an HTTP gate reply denies with, ``None`` when it allows."""
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        data = None
    if isinstance(data, dict):
        specific = data.get("hookSpecificOutput")
        specific = specific if isinstance(specific, dict) else {}
        if data.get("decision") == "block" or specific.get("permissionDecision") == "deny" \
                or data.get("ok") is False:
            return str(data.get("reason") or specific.get("permissionDecisionReason")
                       or "denied by hook")
    if status == 403:
        return text.strip()[:2000] or "denied by hook"
    return None


def make_http_gate(url: str, timeout_s: float = DEFAULT_TIMEOUT_S, *,
                   headers: Any = None) -> Callable:
    """A gate that posts the event to ``url`` and reads the decision."""
    def gate(ev):
        try:
            status, text = _post(url, event_json(ev), _headers(headers), timeout_s)
        except Exception as exc:  # noqa: BLE001 - a broken hook must not brick the action
            _log.warning("http gate failed (fail-open): %s: %s", url, exc)
            return None
        return denial(status, text)
    return gate


def make_http_notifier(url: str, timeout_s: float = DEFAULT_TIMEOUT_S, *,
                       headers: Any = None) -> Callable:
    """A notify subscriber that posts the event to ``url`` in the background."""
    from openprogram.runtime.events.shell_hooks import clamp_hook_timeout, submit_hook_notify
    bounded_timeout = clamp_hook_timeout(timeout_s, DEFAULT_TIMEOUT_S)

    def notify(ev):
        body = event_json(ev)

        def run() -> None:
            try:
                status, _ = _post(url, body, _headers(headers), bounded_timeout)
                if status >= 400:
                    _log.info("http notifier answered %s: %s", status, url)
            except Exception as exc:  # noqa: BLE001
                _log.warning("http notifier failed: %s: %s", url, exc)

        submit_hook_notify(run, url)
    return notify


JUDGE_SYSTEM = (
    "You decide whether an action an AI agent is about to take may go ahead, "
    "following the user's rule below. Answer with one JSON object and nothing else: "
    '{"ok": true} to allow, or {"ok": false, "reason": "<one sentence for the agent>"} to block.'
)


def verdict(text: str) -> str | None:
    """The reason a model's answer denies with, ``None`` when it allows."""
    match = re.search(r"\{.*\}", text or "", re.S)
    try:
        data = json.loads(match.group(0)) if match else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or data.get("ok") is not False:
        if not isinstance(data, dict):
            _log.warning("prompt gate answer unreadable (fail-open): %r", (text or "")[:200])
        return None
    return str(data.get("reason") or "denied by hook")


def make_prompt_gate(prompt: str, timeout_s: float = DEFAULT_TIMEOUT_S) -> Callable:
    """A gate the background model decides by ``prompt``."""
    def gate(ev):
        from openprogram.models.providers.streaming.background_llm import build_background_llm
        llm = build_background_llm(call_kind="hook", max_tokens=300)
        if llm is None:
            _log.warning("prompt gate has no model yet (fail-open)")
            return None
        payload = event_json(ev)
        user = prompt.replace("$ARGUMENTS", payload) if "$ARGUMENTS" in prompt \
            else f"{prompt}\n\nThe action:\n{payload}"
        answer: list[str] = []

        def ask() -> None:
            try:
                answer.append(str(llm(JUDGE_SYSTEM, user) or ""))
            except Exception as exc:  # noqa: BLE001
                _log.warning("prompt gate failed (fail-open): %s", exc)

        worker = threading.Thread(target=ask, daemon=True)
        worker.start()
        worker.join(timeout_s)
        if not answer:
            if worker.is_alive():
                _log.warning("prompt gate timed out after %ss (fail-open)", timeout_s)
            return None
        return verdict(answer[0])
    return gate


def subscriber(entry: dict, kind: str, label: str = "hooks") -> tuple[str, Callable] | None:
    """``("gate" | "notify", function)`` for an ``http`` or ``prompt`` entry,
    ``None`` when the entry cannot subscribe to an event of ``kind``."""
    from openprogram.runtime.events.shell_hooks import clamp_hook_timeout
    hook_type = entry.get("type")
    timeout = clamp_hook_timeout(entry.get("timeout"), DEFAULT_TIMEOUT_S)
    if kind == "transform":
        _log.warning("%s: a %s hook cannot rewrite a value, entry skipped", label, hook_type)
        return None
    if hook_type == "http":
        url = entry.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            _log.warning("%s: http hook without an http(s) url skipped", label)
            return None
        headers = entry.get("headers")
        if kind == "gate":
            return "gate", make_http_gate(url, timeout, headers=headers)
        return "notify", make_http_notifier(url, timeout, headers=headers)
    if hook_type == "prompt":
        prompt = entry.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            _log.warning("%s: prompt hook without a prompt skipped", label)
            return None
        if kind != "gate":
            _log.warning("%s: a prompt hook only decides gate events, entry skipped", label)
            return None
        return "gate", make_prompt_gate(prompt, timeout)
    return None


__all__ = ["TYPES", "denial", "make_http_gate", "make_http_notifier",
           "make_prompt_gate", "subscriber", "verdict"]
