"""
pi_ai — Unified LLM API
Python mirror of @mariozechner/pi-ai.

Provider detection is :func:`detect_provider`. Building a Runtime is the
runtime layer's (``openprogram.runtime.agent.runtime.factory.create_runtime``,
with the provider-specific classes in
``openprogram.runtime.agent.provider_runtimes``); the provider packages
here hold only model, auth and wire code.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .types import (
        Api,
        AssistantMessage,
        AssistantMessageEvent,
        AssistantMessageEventStream,
        CacheRetention,
        Citation,
        Context,
        DocumentContent,
        EventDone,
        EventError,
        EventServerToolEnd,
        EventServerToolStart,
        EventStart,
        EventStructuredOutputEnd,
        EventStructuredOutputRetry,
        EventTextDelta,
        EventTextEnd,
        EventTextStart,
        EventThinkingDelta,
        EventThinkingEnd,
        EventThinkingStart,
        EventToolCallDelta,
        EventToolCallEnd,
        EventToolCallStart,
        ImageContent,
        KnownApi,
        KnownProvider,
        Message,
        Model,
        ModelCost,
        OpenAICompletionsCompat,
        OpenAIResponsesCompat,
        OpenRouterRouting,
        Provider,
        ServerToolUse,
        SimpleStreamOptions,
        StopReason,
        StreamOptions,
        TextContent,
        ThinkingBudgets,
        ThinkingContent,
        ThinkingLevel,
        Tool,
        ToolCall,
        ToolResultMessage,
        Transport,
        Usage,
        UsageCost,
        UserMessage,
        VercelGatewayRouting,
    )
    from .structured_output import (
        JsonSchemaOutput,
        StructuredOutputCapabilities,
        StructuredOutputPlan,
    )
    from .catalog.models import (
        calculate_cost,
        get_model,
        get_models,
        get_providers,
        models_are_equal,
        supports_xhigh,
    )
    from .catalog.api_registry import (
        ApiProviderSnapshot,
        configure_provider_transform,
        get_api_provider,
        get_api_provider_snapshot,
        get_structured_output_capabilities,
        register_api_provider,
        resolve_api_provider_snapshot,
        resolve_structured_output_capabilities,
    )
    from .catalog.registry import PROVIDERS, check_providers, detect_provider
    from .streaming.stream import complete, complete_simple, stream, stream_simple
    from .streams.event_stream import (
        AssistantMessageEventStream as AssistantMessageEventStreamClass,
        EventStream,
        create_assistant_message_event_stream,
    )
    from .streams.json_parse import parse_partial_json, parse_streaming_json
    from .failures.overflow import get_overflow_patterns, is_context_overflow
    from .schema.validation import validate_tool_arguments, validate_tool_call
    from .request_hygiene.sanitize_unicode import sanitize_surrogates

# Exports are resolved lazily via PEP 562 __getattr__ so importing a
# lightweight submodule (e.g. types, streams.json_parse) does not eagerly
# hydrate enabled_models, the API registry, or streaming stacks.
_TYPE_EXPORTS = (
    "Api", "KnownApi", "KnownProvider", "Provider",
    "ThinkingLevel", "ThinkingBudgets", "CacheRetention", "Transport", "StopReason",
    "StreamOptions", "SimpleStreamOptions",
    "TextContent", "ThinkingContent", "ImageContent", "DocumentContent", "ToolCall",
    "Citation", "ServerToolUse",
    "Usage", "UsageCost",
    "UserMessage", "AssistantMessage", "ToolResultMessage", "Message",
    "Tool", "Context", "Model", "ModelCost",
    "OpenAICompletionsCompat", "OpenAIResponsesCompat", "OpenRouterRouting", "VercelGatewayRouting",
    "AssistantMessageEvent", "AssistantMessageEventStream",
    "EventStart", "EventTextStart", "EventTextDelta", "EventTextEnd",
    "EventStructuredOutputRetry", "EventStructuredOutputEnd",
    "EventThinkingStart", "EventThinkingDelta", "EventThinkingEnd",
    "EventToolCallStart", "EventToolCallDelta", "EventToolCallEnd",
    "EventServerToolStart", "EventServerToolEnd",
    "EventDone", "EventError",
)

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    **{name: (".types", name) for name in _TYPE_EXPORTS},
    # Structured output
    "JsonSchemaOutput": (".structured_output", "JsonSchemaOutput"),
    "StructuredOutputCapabilities": (".structured_output", "StructuredOutputCapabilities"),
    "StructuredOutputPlan": (".structured_output", "StructuredOutputPlan"),
    # Models
    "get_model": (".catalog.models", "get_model"),
    "get_providers": (".catalog.models", "get_providers"),
    "get_models": (".catalog.models", "get_models"),
    "calculate_cost": (".catalog.models", "calculate_cost"),
    "supports_xhigh": (".catalog.models", "supports_xhigh"),
    "models_are_equal": (".catalog.models", "models_are_equal"),
    # API registry
    "ApiProviderSnapshot": (".catalog.api_registry", "ApiProviderSnapshot"),
    "configure_provider_transform": (".catalog.api_registry", "configure_provider_transform"),
    "get_api_provider": (".catalog.api_registry", "get_api_provider"),
    "get_api_provider_snapshot": (".catalog.api_registry", "get_api_provider_snapshot"),
    "get_structured_output_capabilities": (".catalog.api_registry", "get_structured_output_capabilities"),
    "resolve_api_provider_snapshot": (".catalog.api_registry", "resolve_api_provider_snapshot"),
    "resolve_structured_output_capabilities": (".catalog.api_registry", "resolve_structured_output_capabilities"),
    "register_api_provider": (".catalog.api_registry", "register_api_provider"),
    # Detection
    "PROVIDERS": (".catalog.registry", "PROVIDERS"),
    "detect_provider": (".catalog.registry", "detect_provider"),
    "check_providers": (".catalog.registry", "check_providers"),
    # Streaming
    "stream": (".streaming.stream", "stream"),
    "complete": (".streaming.stream", "complete"),
    "stream_simple": (".streaming.stream", "stream_simple"),
    "complete_simple": (".streaming.stream", "complete_simple"),
    # Utilities
    "EventStream": (".streams.event_stream", "EventStream"),
    "AssistantMessageEventStreamClass": (".streams.event_stream", "AssistantMessageEventStream"),
    "create_assistant_message_event_stream": (".streams.event_stream", "create_assistant_message_event_stream"),
    "parse_partial_json": (".streams.json_parse", "parse_partial_json"),
    "parse_streaming_json": (".streams.json_parse", "parse_streaming_json"),
    "validate_tool_arguments": (".schema.validation", "validate_tool_arguments"),
    "validate_tool_call": (".schema.validation", "validate_tool_call"),
    "is_context_overflow": (".failures.overflow", "is_context_overflow"),
    "get_overflow_patterns": (".failures.overflow", "get_overflow_patterns"),
    "sanitize_surrogates": (".request_hygiene.sanitize_unicode", "sanitize_surrogates"),
}

__all__ = [
    # Types
    "Api", "KnownApi", "KnownProvider", "Provider",
    "ThinkingLevel", "ThinkingBudgets", "CacheRetention", "Transport", "StopReason",
    "StreamOptions", "SimpleStreamOptions", "JsonSchemaOutput",
    "StructuredOutputCapabilities", "StructuredOutputPlan", "ApiProviderSnapshot",
    "TextContent", "ThinkingContent", "ImageContent", "DocumentContent", "ToolCall",
    "Citation", "ServerToolUse",
    "Usage", "UsageCost",
    "UserMessage", "AssistantMessage", "ToolResultMessage", "Message",
    "Tool", "Context", "Model", "ModelCost",
    "OpenAICompletionsCompat", "OpenAIResponsesCompat", "OpenRouterRouting", "VercelGatewayRouting",
    "AssistantMessageEvent", "AssistantMessageEventStream",
    "EventStart", "EventTextStart", "EventTextDelta", "EventTextEnd",
    "EventStructuredOutputRetry", "EventStructuredOutputEnd",
    "EventThinkingStart", "EventThinkingDelta", "EventThinkingEnd",
    "EventToolCallStart", "EventToolCallDelta", "EventToolCallEnd",
    "EventServerToolStart", "EventServerToolEnd",
    "EventDone", "EventError",
    # Models
    "get_model", "get_providers", "get_models", "calculate_cost", "supports_xhigh", "models_are_equal",
    # Registry
    "register_api_provider", "get_api_provider", "get_api_provider_snapshot",
    "get_structured_output_capabilities", "resolve_api_provider_snapshot",
    "resolve_structured_output_capabilities", "configure_provider_transform",
    # Detection
    "PROVIDERS", "detect_provider", "check_providers",
    # Streaming
    "stream", "complete", "stream_simple", "complete_simple",
    # Utils
    "EventStream", "AssistantMessageEventStreamClass", "create_assistant_message_event_stream",
    "parse_partial_json", "parse_streaming_json",
    "validate_tool_arguments", "validate_tool_call",
    "is_context_overflow", "get_overflow_patterns",
    "sanitize_surrogates",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    module_path, attr_name = target
    module = import_module(module_path, __name__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
