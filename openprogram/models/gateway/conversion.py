"""What the three client protocols share on the way in and out.

* Model lookup: a request names its model as an explicit ``provider/model``
  reference (``catalog.models.split_model_ref``), or by the alias Claude
  Desktop and Claude Code's model discovery are shown a model by
  (``anthropic/openprogram-<n>``, ``desktop.ALIAS``), which every client
  may ask by.
* Reasoning signatures: an upstream's own opaque value (Anthropic's thinking
  signature, a Responses reasoning item) goes to the client wrapped with the
  model that made it, and comes back to that model only. A signature is
  never made up, and a thinking block without one never goes to Anthropic.
* Tool choice and reasoning effort mapped onto ``SimpleStreamOptions``: a
  level is fitted to the model's nearest (after yetone/magpie ``ir.go``
  ``effortOf``, ``fitEffort`` and ``catalog.NearestEffort``, MIT License,
  Copyright (c) yetone), a thinking budget read as magpie's
  ``effortOfBudget`` reads it.
* Sampling a model refuses is left out (:func:`takes_temperature`, after
  magpie ``samplingRefused``, ``kimiLockedSampling`` and
  ``Provider.RejectsTemperature``).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from openprogram.models.providers.settings.thinking_spec import EFFORT_RANK
from openprogram.models.providers.shared.transform_messages import sanitize_tool_call_id
from openprogram.models.providers.streams.tool_arguments import object_arguments, repaired_arguments
from openprogram.models.providers.types import (
    AssistantMessage,
    ImageContent,
    Model,
    TextContent,
    ThinkingContent,
    ToolCall,
    Usage,
)

_log = logging.getLogger(__name__)

#: The prefix an OpenProgram model ref may carry in a harness's model list.
REF_PREFIX = "openprogram:"
_LEVELS = EFFORT_RANK[1:]
_SIGNATURE_PREFIX = "opgw1."
#: APIs that read Anthropic's own thinking signatures.
ANTHROPIC_APIS = frozenset({"anthropic-messages"})


class GatewayError(Exception):
    """A request refused before or while it was answered.

    ``kind`` is one of: invalid_request, authentication, permission,
    not_found, rate_limit, overloaded, context_length, api_error. Each
    protocol writes it in its own error shape.
    """

    def __init__(self, status: int, kind: str, message: str, *, code: str | None = None,
                 param: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message
        #: OpenAI's ``code`` and ``param`` for it, where one is more exact
        #: than the kind's (``previous_response_not_found``)
        self.code = code
        self.param = param


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(12)}"


_RESPONSES_APIS = frozenset({"openai-responses", "openai-codex", "azure-openai-responses"})
_RESPONSES_ITEM_IDS: OrderedDict[tuple[str, str], str] = OrderedDict()
_RESPONSES_ITEM_MAX = 4096
_RESPONSES_ITEM_LOCK = threading.Lock()


def split_tool_call_id(id_: str | None) -> tuple[str, str]:
    """Split a composite ``call_id|item_id`` into ``(call_id, item_id)``."""
    if isinstance(id_, str) and "|" in id_:
        call_part, item_part = id_.split("|", 1)
        return call_part, item_part
    return id_ or "", ""


def client_tool_call_id(model: Model | None, id_: str | None, *, prefix: str = "call_", max_len: int = 64) -> str:
    """Return a protocol-safe wire ID for outbound gateway responses.

    Composite Responses IDs (``call_x|fc_y``) are reduced to their ``call_x``
    half and normalized to ``^[a-zA-Z0-9_-]+$`` within ``max_len``. When an
    ``item_id`` is present for a model, it is remembered briefly so a matching
    same-model Responses follow-up through the gateway can restore it.
    """
    if not id_:
        return new_id(prefix)
    call_part, item_part = split_tool_call_id(id_)
    wire_id = sanitize_tool_call_id(call_part or id_, max_len=max_len, strip_item_id=True)
    if model is not None and item_part:
        key = (model_ref(model), wire_id)
        with _RESPONSES_ITEM_LOCK:
            _RESPONSES_ITEM_IDS[key] = item_part
            _RESPONSES_ITEM_IDS.move_to_end(key)
            while len(_RESPONSES_ITEM_IDS) > _RESPONSES_ITEM_MAX:
                _RESPONSES_ITEM_IDS.popitem(last=False)
    return wire_id


def restore_tool_call_id(model: Model, wire_id: str) -> str:
    """Restore ``call_id|item_id`` for same-model Responses follow-ups."""
    if not wire_id or "|" in wire_id or model.api not in _RESPONSES_APIS:
        return wire_id
    key = (model_ref(model), wire_id)
    with _RESPONSES_ITEM_LOCK:
        item_part = _RESPONSES_ITEM_IDS.get(key)
        if item_part:
            _RESPONSES_ITEM_IDS.move_to_end(key)
            return f"{wire_id}|{item_part}"
    return wire_id


# Model lookup

def model_ref(model: Model) -> str:
    return f"{model.provider}/{model.id}"


#: The levels a model id may carry after its last colon, after magpie
#: ``provider.MemberEfforts``.
MEMBER_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def asked_at(ref: str) -> tuple[str, str]:
    """``ref`` split into the model and the reasoning level asked of it,
    ``"<model>:<level>"``, ``""`` for none. After magpie ``gateway.askedAt``
    and ``provider.MemberEffort`` (MIT License, Copyright (c) yetone): only a
    level's name after the last colon is one (``":free"`` and ``":7b"`` are
    the model's own), ``":off"`` is ``none``, and several levels joined by
    ``+`` are no one level asked. A model that has the whole id is taken
    whole by :func:`resolve_model_at`."""
    i = ref.rfind(":")
    if i <= 0:
        return ref, ""
    level = ref[i + 1:].lower()
    if level == "off":
        level = "none"
    if level not in MEMBER_EFFORTS:
        return ref, ""
    return ref[:i], level


def resolve_model_at(ref: Any) -> tuple[Model, str]:
    """The registered Model ``ref`` names and the level asked in it
    (``"<model>:<level>"``, :func:`asked_at`), ``""`` for none; a model
    registered by the whole id is that model, at no level."""
    try:
        return lookup_model(ref), ""
    except GatewayError:
        bare, level = asked_at(ref.strip()) if isinstance(ref, str) else (ref, "")
        if not level:
            raise
    return lookup_model(bare), level


def level_in(ref: Any) -> bool:
    """Whether ``ref`` asks its model at a level (``<model>:<level>``): the
    pick of the moment, ahead of an effort picked for the agent
    (``agent_effort``)."""
    try:
        return bool(resolve_model_at(ref)[1])
    except GatewayError:
        return False


def resolve_model(ref: Any) -> Model:
    """The registered Model ``ref`` names, a level after it taken off
    (:func:`resolve_model_at`), or ``GatewayError`` 404."""
    return resolve_model_at(ref)[0]


def lookup_model(ref: Any) -> Model:
    """The registered Model ``ref`` names as it is, or ``GatewayError`` 404."""
    if not isinstance(ref, str) or not ref.strip():
        raise GatewayError(400, "invalid_request", "model is required")
    value = ref.strip()
    if value.startswith(REF_PREFIX):
        value = value[len(REF_PREFIX):]
    value = unflat(value) or value
    value = unaliased(value) or value
    value = undashed(value) or value
    from openprogram.models.providers.catalog.models import get_model, split_model_ref
    provider, model_id = split_model_ref(value)
    if not provider or not model_id:
        raise GatewayError(404, "not_found",
                           f"model {ref!r} is not a provider/model reference set up in OpenProgram")
    try:
        from openprogram.models.providers.catalog.register import register_builtins
        register_builtins()
    except Exception:  # noqa: BLE001 - a partial registry still answers lookups
        _log.debug("built-in providers not all registered", exc_info=True)
    model = get_model(provider, model_id)
    if model is None:
        try:
            from openprogram.models.providers.catalog.enabled_models import register_model_from_config
            if register_model_from_config(provider, model_id):
                model = get_model(provider, model_id)
        except Exception:  # noqa: BLE001 - not a configured custom model
            model = None
    if model is None:
        raise GatewayError(404, "not_found", f"model {value!r} is not set up in OpenProgram")
    return model


def searches(model: Model) -> bool:
    """The API ``model`` goes to runs a web search itself when a request asks
    (``supports_web_search``; the request option ``web_search=True``), with
    OpenProgram's own key for it. On ``/v1/messages`` the gateway searches
    for a model that can't, with OpenProgram's own web search (magpie
    ``gateway/search.go``, :mod:`.web_search`)."""
    try:
        from openprogram.models.providers.catalog.api_registry import resolve_api_provider_snapshot
        return bool(getattr(resolve_api_provider_snapshot(model), "supports_web_search", False))
    except Exception:  # noqa: BLE001 - an API not known here searches nothing
        return False


def ref_searches(ref: str) -> bool:
    """:func:`searches` for the model ``ref`` names; False for one not set up."""
    try:
        return searches(resolve_model(ref))
    except GatewayError:
        return False


#: Stands for each slash of a model ref in its flat spelling (magpie
#: ``provider.FlatSep``): MiniMax Code takes a model under a custom provider
#: only with one slash in the whole, so ``deepseek/deepseek-chat`` is written
#: there as ``deepseek~deepseek-chat`` and taken back here.
FLAT_SEP = "~"


def flat_id(ref: str) -> str:
    """``ref`` with no slash in it (magpie ``FlatID``)."""
    return ref.replace("/", FLAT_SEP)


def unflat(value: str) -> str:
    """The enabled model whose flat spelling is ``value``, when exactly one
    has it; ``""`` for any other (magpie ``Unflat``). An id with a slash, or
    with no tilde, is never a flat one."""
    if FLAT_SEP not in value or "/" in value:
        return ""
    try:
        found = {row["id"] for row in enabled_model_refs() if flat_id(row["id"]) == value}
    except Exception:  # noqa: BLE001 - no catalog: read as written
        return ""
    return found.pop() if len(found) == 1 else ""


def unaliased(value: str) -> str:
    """The enabled model an alias Claude Desktop or Claude Code's discovery
    is shown it by stands for (``anthropic/openprogram-<n>``, magpie
    ``unprefixed``: the alias serves as the model for every client); ``""``
    for any other value."""
    from .desktop import ALIAS, aliased
    if not value.startswith(ALIAS):
        return ""
    try:
        return aliased(value.removesuffix("[1m]"), enabled_model_refs(), {})
    except Exception:  # noqa: BLE001 - no catalog: read as written
        return ""


def undashed(value: str) -> str:
    """The enabled model a Claude id spelled with dashes for its dots stands
    for (``anthropic/claude-opus-4-5`` for an enabled
    ``anthropic/claude-opus-4.5``, magpie ``provider.ClaudeRead``): T3 Code
    and others write a Claude's version dashed; ``""`` for any other value,
    and for one enabled as it is spelled."""
    try:
        from .desktop import claude_undashed
        return claude_undashed(value, [row["id"] for row in enabled_model_refs()])
    except Exception:  # noqa: BLE001 - no catalog: read as written
        return ""


def stop_list(value: Any) -> list[str] | None:
    """A client's stop sequences (Chat's ``stop``, Anthropic's
    ``stop_sequences``, Gemini's ``stopSequences``, Ollama's
    ``options.stop``) as a list: one string is one sequence; empty ones and
    other values are dropped (magpie ``cRequest.Stop``)."""
    if isinstance(value, str):
        return [value] if value else None
    if isinstance(value, list):
        found = [item for item in value if isinstance(item, str) and item]
        return found or None
    return None


def label(row: dict[str, Any]) -> str:
    """A model's name with its provider's after it, as the agents' lists
    name it so two providers' models of one name read apart (magpie
    ``Entry.Label``: ``"<name> · <provider>"``)."""
    name = str(row.get("name") or row["id"])
    by = str(row.get("provider_label") or row.get("provider") or row["id"].split("/", 1)[0])
    return f"{name} · {by}"


def _told_window(window: Any) -> Any:
    """A model's window under ``harnesses.context_cap`` (``agents/context_cap.py``);
    one not known (none, 0) as it is."""
    if isinstance(window, (int, float)) and not isinstance(window, bool) and window > 0:
        from .agents.context_cap import capped
        return capped(int(window))
    return window


def enabled_model_refs() -> list[dict[str, Any]]:
    """The user's enabled models as ``{"id": "provider/model", ...}`` rows."""
    from openprogram.models import listing
    from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
    rows = []
    for row in listing.list_enabled_models():
        provider, model_id = row.get("provider") or "", row.get("id") or ""
        if provider and model_id:
            model = ENABLED_MODELS.get(f"{provider}/{model_id}")
            cost = getattr(model, "cost", None)
            price = None
            if cost is not None and cost.input is not None and cost.output is not None:
                # USD per million tokens, as the catalog has it; an agent that
                # counts a session's cost (OpenCode) counted 0 without it
                price = {"input": cost.input, "output": cost.output,
                         "cache_read": cost.cache_read or 0, "cache_write": cost.cache_write or 0}
            rows.append({"id": f"{provider}/{model_id}", "provider": provider,
                         "provider_label": row.get("provider_label") or provider,
                         "price": price, "input": list(getattr(model, "input", None) or []),
                         "name": row.get("name") or model_id,
                         # the window as every agent is told it and the
                         # catalog lists it: held to the longest context set
                         # for every model (magpie ``Provider.WindowOf``)
                         "context_window": _told_window(row.get("context_window")),
                         "max_tokens": row.get("max_tokens"),
                         "vision": bool(row.get("vision")),
                         "reasoning": bool(row.get("reasoning")),
                         "thinking_levels": row.get("thinking_levels") or [],
                         "default_thinking_level": row.get("default_thinking_level"),
                         # the API the provider speaks it on: anthropic-messages,
                         # openai-responses, openai-completions, … (magpie Model.APIs)
                         "api": row.get("api") or ""})
    return rows


# Reasoning signatures

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def wrap_signature(model: Model, signature: str) -> str:
    """``signature`` as the client keeps it: tagged with the model that made it."""
    payload = json.dumps({"m": model_ref(model), "s": signature}, separators=(",", ":"))
    return _SIGNATURE_PREFIX + _b64(payload.encode("utf-8"))


def unwrap_signature(value: str | None) -> tuple[str | None, str | None]:
    """``(model ref, signature)`` of a wrapped value; ``(None, value)`` for a raw one."""
    if not value:
        return None, None
    if not value.startswith(_SIGNATURE_PREFIX):
        return None, value
    try:
        payload = json.loads(_unb64(value[len(_SIGNATURE_PREFIX):]))
        return str(payload["m"]), str(payload["s"])
    except (ValueError, KeyError, TypeError):
        return None, None


def client_signature(model: Model, signature: str | None, *, native_anthropic: bool) -> str | None:
    """The signature written to a client, or ``None`` when the upstream gave none.

    An Anthropic client of an Anthropic model gets the model's own signature,
    which stays valid if the client later talks to Anthropic directly.
    """
    if not signature:
        return None
    if native_anthropic and model.api in ANTHROPIC_APIS:
        return signature
    return wrap_signature(model, signature)


def thinking_for(model: Model, text: str, signature: str | None, *,
                 redacted: bool = False, raw_is_anthropic: bool) -> ThinkingContent | None:
    """A client's thinking block as the upstream may receive it, or ``None``.

    A wrapped signature is kept only for the model that made it. A raw one is
    Anthropic's (``raw_is_anthropic``) and kept only for an Anthropic model.
    An unsigned block never goes to Anthropic, which would refuse it.
    """
    origin, raw = unwrap_signature(signature)
    if signature and raw is None:
        return None
    if origin is not None:
        if origin != model_ref(model):
            return None
    elif raw:
        if not (raw_is_anthropic and model.api in ANTHROPIC_APIS):
            return None
    elif model.api in ANTHROPIC_APIS or redacted:
        return None
    return ThinkingContent(thinking=text or "", thinking_signature=raw or None,
                           redacted=True if redacted else None)


def assistant_message(model: Model, content: list[Any]) -> AssistantMessage:
    """A client's earlier assistant turn, stamped as the upstream model's."""
    return AssistantMessage(content=content, api=model.api, provider=model.provider,
                            model=model.id, usage=Usage(), stop_reason="stop", timestamp=now_ms())


# Content helpers

def image_from_data_url(url: str) -> ImageContent | None:
    """An ``data:<mime>;base64,<data>`` URL as an image block; ``None`` otherwise."""
    if not isinstance(url, str) or not url.startswith("data:"):
        return None
    head, _, data = url.partition(",")
    if ";base64" not in head or not data:
        return None
    return ImageContent(data=data, mime_type=head[5:].split(";", 1)[0] or "image/png")


def text_block(text: str, cache_control: Any = None) -> TextContent:
    return TextContent(text=text, cache_control=cache_control if isinstance(cache_control, dict) else None)


def json_arguments(value: Any) -> dict[str, Any]:
    """Tool-call arguments sent as a JSON string or an object."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        read = repaired_arguments(value)
        if read is not None:
            return read
        try:
            return {"_value": json.loads(value)}
        except ValueError:
            return {"_raw": value}
    return {}


def arguments_json(call: ToolCall) -> str:
    """The arguments for a protocol that sends them as text. Unreadable ones go
    out as the model wrote them: the agent reads them itself and answers the model."""
    if call.unreadable is not None:
        return call.unreadable.text
    return json.dumps(call.arguments or {}, ensure_ascii=False, separators=(",", ":"))


def object_arguments_json(call: ToolCall) -> str:
    """The text of :func:`object_arguments`, for Anthropic's Messages: its SDKs
    end the whole reply with an error when a call's arguments are no JSON."""
    return json.dumps(object_arguments(call), ensure_ascii=False, separators=(",", ":"))


# Options

#: Levels some vendors name in words of their own (magpie
#: ``catalog.EffortAliases``: Trae's light and extra_high).
EFFORT_ALIASES = {"light": "low", "extra_high": "xhigh"}


def effort_word(requested: Any) -> str:
    """A client's word for a level as a level of :data:`EFFORT_RANK`: a
    vendor's own word read as the level it is, Codex's ``ultra`` and
    ``persistent`` (above max, with agents/persistence of its own) as ``max``,
    ``minimal`` as ``low``; ``""`` for no level."""
    if not isinstance(requested, str):
        return ""
    word = requested.strip().lower()
    word = EFFORT_ALIASES.get(word, word)
    if word in ("ultra", "persistent"):
        return "max"
    if word == "minimal":
        # magpie ``effortOf``: minimal is read as low
        return "low"
    return word if word in EFFORT_RANK or word == "off" else ""


def nearest_effort(want: str, levels: list[str]) -> str:
    """The level of ``levels`` nearest ``want`` by :data:`EFFORT_RANK`, a tie
    going up, never ``none`` (magpie ``catalog.NearestEffort``)."""
    if want not in EFFORT_RANK or not levels or want in levels:
        return want
    at = EFFORT_RANK.index(want)
    best, dist = want, len(EFFORT_RANK)
    for level in levels:
        if level not in EFFORT_RANK or level == "none":
            continue
        i = EFFORT_RANK.index(level)
        d = abs(i - at)
        if d < dist or d == dist and i > at:
            best, dist = level, d
    return best


def reasoning_level(model: Model, requested: str | None) -> str | None:
    """``requested`` fitted to the nearest level ``model`` offers (magpie
    ``fitEffort``); ``None`` for its default."""
    if not requested or not getattr(model, "reasoning", False):
        return None
    raw = requested.strip().lower() if isinstance(requested, str) else ""
    raw = EFFORT_ALIASES.get(raw, raw)
    offered = [level for level in _LEVELS if level in (model.thinking_levels or [])] or list(_LEVELS[1:4])
    if raw in ("ultra", "persistent") and raw in offered:
        return raw
    word = effort_word(requested)
    if word in ("none", "off"):
        # Thinking off reaches only a provider with a wire value for it, as in the agent loop.
        from openprogram.models.providers.settings.thinking_spec import off_wire_value
        return "off" if off_wire_value(model.provider, model.id, getattr(model, "api", None)) is not None else None
    if not word:
        return None
    found = nearest_effort(word, offered)
    return found if found in offered else None


def budget_level(budget: Any) -> str:
    """Anthropic's ``budget_tokens`` as a reasoning level (magpie
    ``effortOfBudget``); ``medium`` for a budget that isn't a number."""
    try:
        tokens = int(budget)
    except (TypeError, ValueError):
        return "medium"
    if tokens <= 0:
        return "medium"
    if tokens <= 4096:
        return "low"
    if tokens <= 12000:
        return "medium"
    if tokens <= 24000:
        return "high"
    return "xhigh"


# Sampling

#: A Claude line and version in a model id (magpie ``claudeLine``).
_CLAUDE_LINE = re.compile(r"(?:^|[^a-z0-9])(?:claude-)?(opus|sonnet|haiku|fable|mythos)-(\d{1,2})(?:[-.](\d{1,2}))?(?:[^0-9]|$)")
#: A Claude refusing a sampling parameter (magpie ``samplingDeprecated``).
SAMPLING_DEPRECATED = re.compile(r"(?i)\b(?:temperature|top_p|top_k)`?\W+is (?:deprecated|not supported) for this model")
_KIMI_HOSTS = ("api.moonshot.ai", "api.moonshot.cn", "api.kimi.com", "api.kimi.ai")


def sampling_refused(model_id: str) -> bool:
    """A Claude that answers temperature, top_p or top_k with a 400 (magpie
    ``samplingRefused``): Opus 4.7, 4.8, 5 and 5.5, Fable 5 and Mythos 5 at
    any value, Sonnet 5 and 5.5 and Haiku 5.5 at any but their default.
    Older Claudes take all three."""
    found = _CLAUDE_LINE.search((model_id or "").lower())
    if found is None:
        return False
    line, major, minor = found.group(1), int(found.group(2)), int(found.group(3) or 0)
    if line in ("fable", "mythos"):
        return major == 5
    if line == "opus":
        return major == 4 and minor >= 7 or major == 5 and minor in (0, 5)
    if line == "sonnet":
        return major == 5 and minor in (0, 5)
    if line == "haiku":
        return major == 5 and minor == 5
    return False


def _leading_int(text: str) -> tuple[int, str]:
    digits = len(text) - len(text.lstrip("0123456789"))
    return (int(text[:digits]), text[digits:]) if digits else (-1, text)


def kimi_locked(model_id: str) -> bool:
    """A Kimi model whose server locks temperature and top_p to one value
    (magpie ``kimiLockedSamplingModel``): ``kimi-for-coding*``, ``k3*`` and
    ``kimi-k2.5`` on (``k2d8`` is K2.8)."""
    name = (model_id or "").lower().rsplit("/", 1)[-1]
    if name.startswith("kimi-for-coding"):
        return True
    if name.startswith("kimi-k"):
        rest = name[len("kimi-k"):]
    elif name.startswith("k"):
        rest = name[1:]
    else:
        return False
    major, rest = _leading_int(rest)
    if major < 0:
        return False
    if major != 2:
        return major >= 3
    if not rest.startswith((".", "d")):
        return False
    minor, _ = _leading_int(rest[1:])
    return minor >= 5


def _kimi_served(model: Model) -> bool:
    from urllib.parse import urlparse
    host = (urlparse(str(getattr(model, "base_url", "") or "")).hostname or "").lower()
    return (host in _KIMI_HOSTS or host.endswith("volces.com")
            or str(model.provider).startswith(("moonshot", "kimi")))


def takes_temperature(model: Model) -> bool:
    """Whether ``model`` may be sent a client's temperature: not a Claude
    that refuses it (:func:`sampling_refused`), a Kimi its server locks
    (:func:`kimi_locked`, on Moonshot's, Kimi's or Volcengine Ark's hosts),
    or a model whose catalog row says it takes none (magpie
    ``RejectsTemperature``). Left out, the model samples at its default."""
    if sampling_refused(model.id):
        return False
    if kimi_locked(model.id) and _kimi_served(model):
        return False
    try:
        from openprogram.models.providers.catalog.sources import models_dev
        meta = models_dev.lookup(model.provider, model.id) or {}
    except Exception:  # noqa: BLE001 - no catalogue: as sent
        meta = {}
    return meta.get("temperature_param") is not False


def temperature(model: Model, value: Any) -> float | None:
    """A client's temperature as ``model`` may be sent it (:func:`takes_temperature`)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return float(value) if takes_temperature(model) else None


def session_key(value: Any) -> str | None:
    """A short stable cache key from a client's conversation identifier."""
    if not value:
        return None
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return "gw-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


@dataclass
class UsageCounts:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    @classmethod
    def of(cls, usage: Usage | None) -> "UsageCounts":
        if usage is None:
            return cls()
        return cls(int(usage.input or 0), int(usage.output or 0),
                   int(usage.cache_read or 0), int(usage.cache_write or 0))


def estimate_tokens(texts: list[str], images: int = 0) -> int:
    """A local token estimate: a CJK character counts 1, anything else 1/4."""
    from openprogram.state.store.session.weight import weight
    return int(sum(weight(text) for text in texts)) + 1600 * images + 4 * len(texts)
