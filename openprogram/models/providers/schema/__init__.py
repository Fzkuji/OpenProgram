"""Tool-schema normalization across providers — the unified layer that
translates one canonical tool schema into the dialect each target API
accepts.

Every provider takes a tool's *canonical* JSON Schema
(``Tool.parameters``) and adapts it into its own wire format
(OpenAI ``parameters``+``strict``, Anthropic ``input_schema``, Gemini
``parameters``/``parametersJsonSchema``, Bedrock ``inputSchema.json``).
The *wrapping* lives in each provider; the *schema dialect* — the
subset of JSON Schema each API actually accepts — is owned here, in one
place, so support differences live at a single edit point.

Two facts shape the API of this module:

  1. **Support is per-(api, model), not per-api.** OpenAI's strict
     mode is always available; Anthropic's strict mode exists only on
     recent models (Sonnet 4.5+ / Opus 4.1+) and behind a beta header;
     Gemini has no strict flag at all. So the picker takes ``model_id``.

  2. **Unsupported degrades to passthrough.** A model/API that can't do
     a given constraint gets the ``passthrough`` dialect — canonical
     schema sent unchanged, no flag, no header. We never force a
     constraint an endpoint can't accept.

Public surface:

  * ``dialect_for(api, model_id=None) -> DialectName`` — model-aware
    picker. The one place that knows who supports strict.
  * ``normalize(schema, dialect) -> schema`` — THE transformer.
  * ``normalize_for(api, schema, model_id=None)`` — sugar:
    schema-aware dialect selection retaining dynamic mapping keys.
  * ``wants_strict_flag(api, model_id=None, schema=None) -> bool`` — whether the
    provider should also set ``"strict": true`` on the tool (OpenAI
    family and supported Anthropic models, except mapping tools). Env-gated.
  * ``anthropic_supports_strict(model_id) -> bool`` — exposed so the
    Anthropic provider can decide whether to send the beta header.
  * ``strict_tools_enabled()`` — the ``OPENPROGRAM_STRICT_TOOLS`` toggle.
"""

from __future__ import annotations

import functools
import os
from typing import Any, Literal

from openprogram.host._platform import json_codec

from . import dialects
from .strict import requires_tool_passthrough

DialectName = Literal["openai_strict", "gemini_openapi", "passthrough"]


class SchemaNormalizationError(RuntimeError):
    """A dialect transform failed on a tool schema. Raised (not
    swallowed) so a malformed schema surfaces loudly rather than being
    sent raw — raw-into-strict / raw-into-Gemini 400s anyway, and
    silent raw would drop the constrained-decoding guarantee the user
    opted into. The ``OPENPROGRAM_STRICT_TOOLS=0`` env kill-switch is
    the deliberate safe fallback."""


# name → transform fn
_DIALECTS: dict[str, Any] = {
    "openai_strict": dialects.openai_strict,
    "gemini_openapi": dialects.gemini_openapi,
    "passthrough": dialects.passthrough,
}

# APIs whose tool calls go through OpenAI's strict structured-outputs
# path. Single source feeding both the dialect picker and the
# ``"strict": true`` flag. Anthropic is NOT here — its strict support
# is model-gated, handled separately in ``dialect_for``.
_OPENAI_STRICT_APIS: frozenset[str] = frozenset({
    "openai-completions",
    "openai-responses",
    "azure-openai-responses",
    "openai-codex",
})

# The Anthropic Messages API id (strict support is per-model, below).
_ANTHROPIC_API = "anthropic-messages"


def strict_tools_enabled() -> bool:
    """The ``OPENPROGRAM_STRICT_TOOLS`` default + opt-out, single source.

    Defaults ON — both OpenAI and Anthropic recommend strict mode; the
    grammar-constrained guarantee (the model literally cannot emit a
    value outside an enum, an extra field, or a wrong type) is the
    point. Set ``OPENPROGRAM_STRICT_TOOLS=0`` to fall back to
    passthrough everywhere if a schema ever hits a transform edge case.
    """
    return os.environ.get("OPENPROGRAM_STRICT_TOOLS", "1").strip().lower() not in (
        "0", "false", "no", "off", "",
    )


def strict_tools_explicitly_enabled() -> bool:
    """Whether ``OPENPROGRAM_STRICT_TOOLS`` was explicitly opted into in env."""
    raw = os.environ.get("OPENPROGRAM_STRICT_TOOLS")
    if raw is None:
        return False
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _local_provider_disables_strict(provider_id: str | None) -> bool:
    if not provider_id or strict_tools_explicitly_enabled():
        return False
    from openprogram.models.providers.catalog.local import is_local_provider

    return is_local_provider(provider_id)


def anthropic_supports_strict(model_id: str | None) -> bool:
    """Whether an Anthropic model supports strict tool use.

    Anthropic shipped strict tool use (the ``structured-outputs-2025-11-13``
    beta) for Claude Sonnet 4.5+ / Opus 4.1+ / Haiku 4.5+. Older models
    (claude-3-x, sonnet-4-0) don't support it — sending the beta header
    to them errors, so we must version-gate. Conservative: anything we
    can't confidently parse as new enough returns False (→ passthrough).
    """
    if not model_id:
        return False
    mid = model_id.lower()
    # Match ``claude-<family>-<major>-<minor>`` (the post-4 naming).
    # Old ids like ``claude-3-5-sonnet-20241022`` put the version
    # *before* the family and won't match this — correctly rejected.
    import re
    m = re.search(r"(sonnet|opus|haiku)-(\d+)-(\d+)", mid)
    if not m:
        return False
    family, major_s, minor_s = m.group(1), m.group(2), m.group(3)
    major, minor = int(major_s), int(minor_s)
    if major > 4:
        return True
    if major < 4:
        return False
    # major == 4: per-family minimum minor
    floor = {"sonnet": 5, "opus": 1, "haiku": 5}.get(family, 99)
    return minor >= floor


def dialect_for(
    api: str | None,
    model_id: str | None = None,
    *,
    provider_id: str | None = None,
) -> DialectName:
    """Pick the schema dialect for ``(api, model_id)``.

    Returns ``"openai_strict"`` for the OpenAI family and for
    strict-capable Anthropic models (when the env toggle is on),
    otherwise ``"passthrough"``. Local OpenAI-compatible servers
    default to ``"passthrough"`` unless ``OPENPROGRAM_STRICT_TOOLS=1``
    is set explicitly. Gemini's two modes
    (``gemini_openapi`` vs ``passthrough``) are chosen at the call site
    via an explicit ``normalize(schema, "gemini_openapi")`` because the
    choice is request-time (``use_parameters``), not derivable from the
    api id alone.
    """
    if not api:
        return "passthrough"
    if _local_provider_disables_strict(provider_id):
        return "passthrough"
    if strict_tools_enabled():
        if api in _OPENAI_STRICT_APIS:
            return "openai_strict"
        if api == _ANTHROPIC_API and anthropic_supports_strict(model_id):
            return "openai_strict"
    return "passthrough"


@functools.lru_cache(maxsize=512)
def _cached_requires_passthrough(raw: bytes) -> bool:
    return requires_tool_passthrough(json_codec.loads(raw))


@functools.lru_cache(maxsize=512)
def _cached_normalize_bytes(dialect: DialectName, raw: bytes) -> bytes:
    fn = _DIALECTS.get(dialect)
    if fn is None:
        raise SchemaNormalizationError(f"unknown dialect {dialect!r}")
    return json_codec.dumps(fn(json_codec.loads(raw)))


def _schema_cache_key(schema: Any) -> bytes | None:
    if not isinstance(schema, dict):
        return None
    try:
        return json_codec.dumps(schema)
    except (TypeError, ValueError):
        return None


def _requires_passthrough_cached(schema: Any) -> bool:
    raw = _schema_cache_key(schema)
    if raw is not None:
        return _cached_requires_passthrough(raw)
    return requires_tool_passthrough(schema)


def wants_strict_flag(
    api: str | None,
    model_id: str | None = None,
    schema: Any = None,
    *,
    provider_id: str | None = None,
) -> bool:
    """Use strict when the API/model supports it and all tool values can be constrained.

    Omitting schema retains the existing API/model capability query used by
    structured response negotiation.
    """
    return (
        dialect_for(api, model_id, provider_id=provider_id) == "openai_strict"
        and not _requires_passthrough_cached(schema)
    )


def normalize(schema: Any, dialect: DialectName) -> Any:
    """Apply a named dialect transform to a canonical tool schema.

    Non-dict schemas pass through untouched. A transform that raises is
    re-raised as ``SchemaNormalizationError`` (never swallowed →
    never silently sent raw)."""
    if not isinstance(schema, dict):
        return schema
    fn = _DIALECTS.get(dialect)
    if fn is None:
        raise SchemaNormalizationError(f"unknown dialect {dialect!r}")
    try:
        raw = _schema_cache_key(schema)
        if raw is not None:
            return json_codec.loads(_cached_normalize_bytes(dialect, raw))
        return fn(schema)
    except SchemaNormalizationError:
        raise
    except Exception as e:  # pragma: no cover — defensive
        raise SchemaNormalizationError(
            f"dialect {dialect!r} failed: {type(e).__name__}: {e}"
        ) from e


def normalize_for(
    api: str | None,
    schema: Any,
    model_id: str | None = None,
    *,
    provider_id: str | None = None,
) -> Any:
    """Normalize a tool schema without narrowing dynamic keys or arbitrary JSON values."""
    dialect = dialect_for(api, model_id, provider_id=provider_id)
    if dialect == "openai_strict" and _requires_passthrough_cached(schema):
        dialect = "passthrough"
    return normalize(schema, dialect)


__all__ = [
    "DialectName",
    "SchemaNormalizationError",
    "dialect_for",
    "normalize",
    "normalize_for",
    "wants_strict_flag",
    "anthropic_supports_strict",
    "strict_tools_enabled",
]
