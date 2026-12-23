"""A finished request body, sent through a provider's SDK without the SDK rebuilding it.

The adapters build every request in its wire form. The official SDKs walk
each typed argument once more in pure Python, by its type annotations, to
rename aliases and encode dates and files that such a body never holds. The
walk reads the whole conversation, so its cost grows with every message:
three seconds of CPU before a request of 4,800 messages, paid again on every
tool step.

:func:`prebuilt` hands an SDK the same body through ``extra_body``, which it
merges into the request as it is. Each container keeps an empty placeholder
under its own argument, so the merge replaces it in place and the bytes on
the wire, their order included, are those of the typed call
(``tests/contracts/providers/test_request_wire.py``). The SDK still does what
it is kept for: headers, the event stream, errors and timeouts.

An SDK without such a merge has its own form of the same rule beside its
adapter: Gemini's in ``adapters/google/google.py``, botocore's in
``adapters/amazon_bedrock/managed_client.py``.
"""
from __future__ import annotations

from typing import Any

#: Arguments of an SDK call that are not body fields.
_CALL_OPTIONS = frozenset({"extra_headers", "extra_query", "extra_body", "timeout"})


def prebuilt(params: dict[str, Any]) -> dict[str, Any]:
    """The arguments for an SDK's ``create`` / ``stream`` that send ``params`` unchanged.

    For the SDKs built on the shared client of Anthropic and OpenAI. ``params``
    is not modified; a field of its own ``extra_body`` still replaces the
    typed one, as in a direct call.
    """
    arguments: dict[str, Any] = {}
    body: dict[str, Any] = {}
    for name, value in params.items():
        if name not in _CALL_OPTIONS and isinstance(value, (dict, list)):
            body[name] = value
            value = type(value)()
        arguments[name] = value
    if body:
        arguments["extra_body"] = {**body, **(params.get("extra_body") or {})}
    return arguments


__all__ = ["prebuilt"]
