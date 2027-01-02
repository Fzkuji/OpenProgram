"""One upstream call for a gateway request.

The request goes through ``stream_simple``, the same provider path the agent
loop uses, so credential rotation, retries and the model's own fault
tolerance (docs/reference/design/providers/reliability/) apply unchanged and
no second retry layer is added here. The call runs in a task of its own,
started inside the request's usage scope, so the usage ledger attributes it
to the harness wherever the response body is written from.

:meth:`UpstreamCall.open` reads up to the first event that writes anything to
the client. A failure before it is a :class:`GatewayError` the route answers
with a plain error response; after it, the protocol's in-stream error event
is written instead and nothing is sent again (a reply that would restart
after content streamed ends with an error rather than repeating itself).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, AsyncIterator

from openprogram.models.providers.types import AssistantMessage, Context, Model, SimpleStreamOptions

from .conversion import GatewayError

_log = logging.getLogger(__name__)
_END = object()
#: Events that write zero bytes to any gateway client by themselves.
_SILENT = frozenset({
    "start",
    "retry",
    "structured_output_retry",
    "text_start",
    "thinking_start",
    "toolcall_start",
    "toolcall_delta",
    "servertool_start",
})


def _item_attr(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _is_silent_event(item: Any) -> bool:
    kind = _item_attr(item, "type")
    if kind in _SILENT:
        return True
    if kind in ("text_delta", "thinking_delta") and not _item_attr(item, "delta"):
        return True
    return False


def error_of_message(message: AssistantMessage | None, provider: str = "") -> GatewayError:
    """The gateway error for a provider reply that ended in error."""
    reason = (getattr(message, "error_reason", None) or "unknown") if message else "unknown"
    text = (getattr(message, "error_message", None) or "the model returned an error") if message else "the model returned an error"
    if getattr(message, "stop_reason", None) == "aborted":
        return GatewayError(499, "api_error", "the request was cancelled")
    return _error_for(str(reason), text, provider)


def error_of_exception(exc: BaseException, provider: str = "") -> GatewayError:
    if isinstance(exc, GatewayError):
        return exc
    from openprogram.models.providers.failures.errors import taxonomy_fields

    reason, _, _ = taxonomy_fields(exc)
    message = str(exc) or type(exc).__name__
    body = getattr(exc, "error_text", None)
    if reason == "invalid" and isinstance(body, str) and body:
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            detail = payload.get("error", payload)
            if isinstance(detail, dict) and isinstance(detail.get("message"), str):
                message = detail["message"] or message
    return _error_for(reason or "unknown", message, provider)


def _error_for(reason: str, text: str, provider: str) -> GatewayError:
    if reason == "rate_limit":
        return GatewayError(429, "rate_limit", text)
    if reason == "context":
        return GatewayError(400, "context_length", text)
    if reason in {"invalid", "policy"}:
        return GatewayError(400, "invalid_request", text)
    if reason in {"auth", "authz"}:
        # The upstream credential is OpenProgram's, not the harness's: a 401
        # would send the harness to its own sign-in.
        name = provider or "the provider"
        return GatewayError(502, "api_error", f"OpenProgram's credential for {name} was refused: {text}")
    return GatewayError(502, "api_error", text)


def _with(options: SimpleStreamOptions, **changes: Any) -> SimpleStreamOptions:
    """``options`` with ``changes``, the caller's copy left as it was."""
    if hasattr(options, "model_copy"):
        return options.model_copy(update=changes)
    for key, value in changes.items():
        setattr(options, key, value)
    return options


class UpstreamCall:
    """A running ``stream_simple`` call read event by event."""

    def __init__(self, model: Model, queue: asyncio.Queue, task: asyncio.Task) -> None:
        self.model = model
        self._queue = queue
        self._task = task
        self._head: list[Any] = []
        self.wrote = False

    @classmethod
    async def open(cls, model: Model, context: Context, options: SimpleStreamOptions,
                   *, harness: str, level_asked: bool = False, vault: Any = None,
                   pin_credential: str = "") -> "UpstreamCall":
        """The call, read to its first event; ``vault``: ``context`` was masked
        into it before routing (``masking.py``), the reply's values restored."""
        from .agent_effort import applied

        # the effort picked in OpenProgram for an agent whose config can't carry one
        effort = applied(harness, model, options.reasoning, level_asked=level_asked)
        if effort != options.reasoning:
            options = _with(options, reasoning=effort)
        from .openrouter_upstream import on_payload, upstreams
        if upstreams(model.provider):
            # the one provider OpenRouter serves the model from, as picked
            # (openrouter_upstream.py)
            options = _with(options, on_payload=on_payload(options.on_payload))
        async def _call(opts: SimpleStreamOptions) -> "UpstreamCall":
            if pin_credential:
                return await cls._open(model, context, opts, harness, vault, pin_credential=pin_credential)
            return await cls._open(model, context, opts, harness, vault)

        try:
            return await _call(options)
        except GatewayError as error:
            # a model refusing the client's temperature by name ("`temperature`
            # is deprecated for this model"), one the sampling rules don't
            # know yet, is asked once more without it (magpie
            # ``samplingDeprecated``, #1454)
            from .conversion import SAMPLING_DEPRECATED
            if options.temperature is None or error.status != 400 or not SAMPLING_DEPRECATED.search(error.message):
                raise
        return await _call(_with(options, temperature=None))

    @classmethod
    async def _open(cls, model: Model, context: Context, options: SimpleStreamOptions,
                    harness: str, vault: Any = None, *, pin_credential: str = "") -> "UpstreamCall":
        from openprogram.models.providers import stream_simple
        from openprogram.models.providers.failures.failover import failover_stream_fn
        from openprogram.models.usage import usage_scope

        from .masking import restored
        queue: asyncio.Queue = asyncio.Queue()
        fallback_models = list(
            getattr(options, "fallback_models", None)
            or getattr(model, "fallback_models", None)
            or ()
        )
        active_stream_fn = (
            failover_stream_fn(stream_simple, fallback_models)
            if fallback_models
            else stream_simple
        )

        async def produce() -> None:
            try:
                upstream_iter = restored(active_stream_fn(model, context, options), vault)
                cm = contextlib.aclosing(upstream_iter) if hasattr(upstream_iter, "aclose") else contextlib.nullcontext(upstream_iter)
                async with cm as events_iter:
                    async for event in events_iter:
                        await queue.put(event)
                await queue.put(_END)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001 - handed to the reader
                await queue.put(exc)

        from .agent_accounts import hold
        # the agent's own credential of a provider it is set to use, and no
        # other of that provider's (agent_accounts.py); a trusted paired
        # OpenProgram may also pin a specific credential for one turn.
        with usage_scope(call_kind="harness", call_label=harness), hold(
            harness, pin_provider=model.provider, pin_credential=pin_credential
        ):
            task = asyncio.get_running_loop().create_task(produce())
        call = cls(model, queue, task)
        try:
            while True:
                item = await queue.get()
                if item is _END:
                    call._head.append(item)
                    break
                if isinstance(item, BaseException):
                    raise error_of_exception(item, model.provider)
                kind = _item_attr(item, "type")
                if kind == "error":
                    raise error_of_message(_item_attr(item, "error"), model.provider)
                call._head.append(item)
                if not _is_silent_event(item):
                    break
        except BaseException:
            await call.close()
            raise
        return call

    async def events(self, *, streaming: bool = True) -> AsyncIterator[Any]:
        """The provider's events; raises :class:`GatewayError` on failure."""
        try:
            while True:
                item = self._head.pop(0) if self._head else await self._queue.get()
                if item is _END:
                    return
                if isinstance(item, BaseException):
                    raise error_of_exception(item, self.model.provider)
                kind = _item_attr(item, "type")
                if kind == "error":
                    raise error_of_message(_item_attr(item, "error"), self.model.provider)
                if kind == "retry" and _item_attr(item, "restart") and self.wrote:
                    raise GatewayError(502, "api_error",
                                       "the model's reply was interrupted after it started")
                if streaming and not _is_silent_event(item):
                    self.wrote = True
                yield item
        finally:
            await self.close()

    async def final(self) -> AssistantMessage:
        """The whole reply, for a request that did not ask for a stream."""
        final = None
        async with contextlib.aclosing(self.events(streaming=False)) as evs:
            async for event in evs:
                if _item_attr(event, "type") == "done":
                    final = _item_attr(event, "message")
        if final is None:
            raise GatewayError(502, "api_error", "the model ended without a reply")
        return final

    async def close(self) -> None:
        if not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except BaseException:  # noqa: BLE001 - cancelled on purpose
                _log.debug("gateway stream task ended on close", exc_info=True)
