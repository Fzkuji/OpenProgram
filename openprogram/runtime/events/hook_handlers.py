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

A hook that cannot run, times out or answers something unreadable allows the
action, with a warning in the log. With ``"fail_closed": true`` it refuses the
action, except on an event of ``registry.CONTINUES``.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import atexit
import contextvars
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


_MAX_HOOK_RESPONSE_BYTES = 256 * 1024
_BLOCKED_HOOK_METADATA_HOSTS = frozenset({
    "169.254.169.254",
    "169.254.170.2",
    "metadata.google.internal",
    "fd00:ec2::254",
})


def _validate_hook_url(url: str) -> None:
    """The owner wrote this URL, in config.json or an enabled plugin's hooks,
    so it may name a service on this computer or the LAN, as Claude Code's
    http hooks may; only cloud metadata addresses are refused."""
    from urllib.parse import urlparse

    parsed = urlparse(str(url or "").strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"unsupported hook URL scheme or host: {url!r}")
    host = parsed.hostname.strip().lower().rstrip(".")
    if host in _BLOCKED_HOOK_METADATA_HOSTS:
        raise PermissionError(f"hook URL host {host!r} is blocked (SSRF guard)")


def _headers(raw: Any, *, allow_env_expansion: bool = True) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    if not allow_env_expansion:
        return {str(k): str(v) for k, v in raw.items() if isinstance(v, (str, int, float))}
    expand = lambda value: _ENV.sub(lambda m: os.environ.get(m.group(1) or m.group(2), ""), value)
    return {str(k): expand(str(v)) for k, v in raw.items() if isinstance(v, (str, int, float))}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        raise urllib.error.HTTPError(req.full_url, code, f"hook redirect rejected: {newurl}", headers, fp)


_HOOK_URL_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def _not_checked(ev, fail_closed: bool, why: str) -> str | None:
    """What a gate says when its hook gave no answer: the reason to refuse, or None to allow."""
    from openprogram.runtime.events.registry import CONTINUES

    closed = fail_closed and getattr(ev, "type", "") not in CONTINUES
    _log.warning("%s (%s)", why, "fail-closed" if closed else "fail-open")
    return why if closed else None


def _post(url: str, body: str, headers: dict[str, str], timeout_s: float) -> tuple[int, str]:
    _validate_hook_url(url)
    request = urllib.request.Request(
        url, data=body.encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    try:
        with _HOOK_URL_OPENER.open(request, timeout=timeout_s) as response:
            return response.status, response.read(_MAX_HOOK_RESPONSE_BYTES + 1)[:_MAX_HOOK_RESPONSE_BYTES].decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(_MAX_HOOK_RESPONSE_BYTES + 1)[:_MAX_HOOK_RESPONSE_BYTES].decode("utf-8", "replace")


def denial(status: int, text: str) -> str | None:
    """The reason an HTTP gate reply denies with, ``None`` when it allows."""
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        data = None
    if isinstance(data, dict):
        specific = data.get("hookSpecificOutput")
        specific = specific if isinstance(specific, dict) else {}
        dec_low = str(data.get("decision") or "").strip().lower()
        perm_low = str(specific.get("permissionDecision") or "").strip().lower()
        if dec_low in {"block", "deny"} or perm_low == "deny" or data.get("ok") is False:
            return str(data.get("reason") or specific.get("permissionDecisionReason")
                       or "denied by hook")
    if status == 403:
        return text.strip()[:2000] or "denied by hook"
    return None


def make_http_gate(url: str, timeout_s: float = DEFAULT_TIMEOUT_S, *,
                   headers: Any = None, allow_env_expansion: bool = True, fail_closed: bool = False) -> Callable:
    """A gate that posts the event to ``url`` and reads the decision.

    ``fail_closed`` refuses the action when no usable answer comes."""
    def gate(ev):
        from openprogram.runtime.events.hook_protocol import (
            parse_hook_json_output,
            record_hook_directive,
        )

        try:
            status, text = _post(
                url,
                event_json(ev),
                _headers(headers, allow_env_expansion=allow_env_expansion),
                timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 - a broken hook must not brick the action
            return _not_checked(ev, fail_closed, f"hook {url} did not answer: {exc}")
        directive = parse_hook_json_output(text, hook_name=url)
        if directive is not None:
            record_hook_directive(ev, directive)
            if directive.decision == "deny":
                return directive.reason or "denied by hook"
        refused = denial(status, text)
        if refused is None and not 200 <= status < 300:
            return _not_checked(ev, fail_closed, f"hook {url} answered {status}")
        return refused
    return gate


def make_http_notifier(url: str, timeout_s: float = DEFAULT_TIMEOUT_S, *,
                       headers: Any = None, allow_env_expansion: bool = True) -> Callable:
    """A notify subscriber that posts the event to ``url`` in the background."""
    from openprogram.runtime.events.shell_hooks import clamp_hook_timeout, submit_hook_notify
    bounded_timeout = clamp_hook_timeout(timeout_s, DEFAULT_TIMEOUT_S)

    def notify(ev):
        body = event_json(ev)

        def run() -> None:
            try:
                status, _ = _post(
                    url,
                    body,
                    _headers(headers, allow_env_expansion=allow_env_expansion),
                    bounded_timeout,
                )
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


def _judged(text: str) -> dict | None:
    """The JSON object a model's answer holds, None when it says neither yes nor no."""
    match = re.search(r"\{.*\}", text or "", re.S)
    try:
        data = json.loads(match.group(0)) if match else None
    except ValueError:
        return None
    return data if isinstance(data, dict) and isinstance(data.get("ok"), bool) else None


def verdict(text: str) -> str | None:
    """The reason a model's answer denies with, ``None`` when it allows."""
    data = _judged(text)
    return str(data.get("reason") or "denied by hook") if data is not None and not data["ok"] else None


_PROMPT_GATE_EXECUTOR_LOCK = threading.Lock()
_PROMPT_GATE_EXECUTOR: ThreadPoolExecutor | None = None
_PROMPT_GATE_ATEXIT_REGISTERED = False


def _shutdown_prompt_gate_executor() -> None:
    global _PROMPT_GATE_EXECUTOR
    with _PROMPT_GATE_EXECUTOR_LOCK:
        ex = _PROMPT_GATE_EXECUTOR
        _PROMPT_GATE_EXECUTOR = None
    if ex is not None:
        ex.shutdown(wait=False, cancel_futures=True)


def _get_prompt_gate_executor() -> ThreadPoolExecutor:
    global _PROMPT_GATE_EXECUTOR, _PROMPT_GATE_ATEXIT_REGISTERED
    if _PROMPT_GATE_EXECUTOR is None or getattr(_PROMPT_GATE_EXECUTOR, "_shutdown", False):
        with _PROMPT_GATE_EXECUTOR_LOCK:
            if _PROMPT_GATE_EXECUTOR is None or getattr(_PROMPT_GATE_EXECUTOR, "_shutdown", False):
                _PROMPT_GATE_EXECUTOR = ThreadPoolExecutor(
                    max_workers=4, thread_name_prefix="openprogram-prompt-gate",
                )
                if not _PROMPT_GATE_ATEXIT_REGISTERED:
                    atexit.register(_shutdown_prompt_gate_executor)
                    _PROMPT_GATE_ATEXIT_REGISTERED = True
    return _PROMPT_GATE_EXECUTOR


def make_prompt_gate(prompt: str, timeout_s: float = DEFAULT_TIMEOUT_S, *, fail_closed: bool = False) -> Callable:
    """A gate the background model decides by ``prompt``.

    ``fail_closed`` refuses the action when the model gives no usable answer."""
    def gate(ev):
        from openprogram.models.providers.streaming.background_llm import build_background_llm

        def not_checked(why: str) -> str | None:
            return _not_checked(ev, fail_closed, f"a rule that a model decides by was not checked: {why}")

        llm = build_background_llm(call_kind="hook", max_tokens=300)
        if llm is None:
            return not_checked("no model was used yet")
        payload = event_json(ev)
        user = prompt.replace("$ARGUMENTS", payload) if "$ARGUMENTS" in prompt \
            else f"{prompt}\n\nThe action:\n{payload}"

        ctx = contextvars.copy_context()
        fut = _get_prompt_gate_executor().submit(ctx.run, llm, JUDGE_SYSTEM, user)
        try:
            raw = str(fut.result(timeout=timeout_s) or "")
        except FuturesTimeoutError:
            fut.cancel()
            return not_checked(f"no answer within {timeout_s:g} seconds")
        except Exception as exc:  # noqa: BLE001 - whatever the model request ended with, the rule was not checked
            return not_checked(f"the request failed: {exc}")
        if _judged(raw) is None:
            return not_checked(f"the answer is unreadable: {raw[:200]!r}")
        return verdict(raw)
    return gate


def subscriber(
    entry: dict,
    kind: str,
    label: str = "hooks",
    *,
    allow_env_expansion: bool = True,
) -> tuple[str, Callable] | None:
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
            return "gate", make_http_gate(url, timeout, headers=headers, allow_env_expansion=allow_env_expansion,
                                          fail_closed=entry.get("fail_closed") is True)
        return "notify", make_http_notifier(url, timeout, headers=headers, allow_env_expansion=allow_env_expansion)
    if hook_type == "prompt":
        prompt = entry.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            _log.warning("%s: prompt hook without a prompt skipped", label)
            return None
        if kind != "gate":
            _log.warning("%s: a prompt hook only decides gate events, entry skipped", label)
            return None
        return "gate", make_prompt_gate(prompt, timeout, fail_closed=entry.get("fail_closed") is True)
    return None


__all__ = ["TYPES", "denial", "make_http_gate", "make_http_notifier",
           "make_prompt_gate", "subscriber", "verdict"]
