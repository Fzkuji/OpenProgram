"""Which adapter module serves each wire API, and which registers each sign-in.

The index holds module and function names, not imported objects:
registering the built-in providers (``register.py``) imports no adapter
module. An adapter's module is imported on its API's first request, or
earlier by the Worker's prewarm step for the models in use
(``interfaces/server/prewarm.py``). A new adapter is one entry here;
``tests/contracts/providers/test_adapter_index.py`` keeps the index equal
to the adapters directory.
"""

from __future__ import annotations

from dataclasses import dataclass

_ADAPTERS = "openprogram.models.providers.adapters."


@dataclass(frozen=True)
class Stream:
    """A wire API's stream functions, by module and name, and what its
    adapter does itself."""

    module: str
    stream: str
    stream_simple: str
    #: The adapter sends the request's idempotency key.
    supports_idempotency_key: bool = False
    #: The request builder adds the provider's own server-side web search
    #: tool when ``web_search=True``
    #: (docs/reference/design/providers/requests/web-search.html).
    supports_web_search: bool = False
    #: The adapter reads every attempt under its own idle bound, inside its
    #: retry loop, so the stream chokepoint does not bound it again
    #: (utils/streams/stream_idle.py).
    bounds_own_stream_idle: bool = False


#: Wire API id -> its stream functions.
STREAMS: dict[str, Stream] = {
    "anthropic-messages": Stream(
        _ADAPTERS + "anthropic.anthropic", "stream_simple", "stream_simple",
        supports_web_search=True,
    ),
    "openai-completions": Stream(
        _ADAPTERS + "openai_completions.openai_completions", "stream_simple", "stream_simple",
        supports_idempotency_key=True,
        bounds_own_stream_idle=True,
    ),
    # Neither Google API advertises web search: generateContent rejects
    # google_search next to function declarations on Gemini 2.x, and Google
    # documents the combination for Gemini 3 only on the Interactions API.
    # An agent request always carries function tools, so the runtime keeps the
    # local web_search tool. The builder still honours web_search=True on a
    # request without function tools (shared/google.py google_search_applies).
    "google-generative-ai": Stream(
        _ADAPTERS + "google.google", "stream_simple", "stream_simple",
    ),
    "openai-responses": Stream(
        _ADAPTERS + "openai_responses.openai_responses",
        "stream_openai_responses", "stream_simple_openai_responses",
        supports_idempotency_key=True,
        supports_web_search=True,
    ),
    "openai-codex": Stream(
        _ADAPTERS + "openai_codex.openai_codex",
        "stream_openai_codex_responses", "stream_simple_openai_codex_responses",
        supports_web_search=True,
        bounds_own_stream_idle=True,
    ),
    # Its own retry loop waits silently between attempts, so it bounds each
    # attempt's read itself.
    "gemini-subscription": Stream(
        _ADAPTERS + "google_gemini_cli.google_gemini_cli",
        "stream_google_gemini_cli", "stream_simple_google_gemini_cli",
        bounds_own_stream_idle=True,
    ),
    "bedrock-converse-stream": Stream(
        _ADAPTERS + "amazon_bedrock.amazon_bedrock", "stream_bedrock", "stream_simple_bedrock",
    ),
    "azure-openai-responses": Stream(
        _ADAPTERS + "azure_openai_responses.azure_openai_responses",
        "stream_azure_openai_responses", "stream_simple_azure_openai_responses",
    ),
}

#: The sign-in registrations run when credentials are first looked up
#: (``credential_provider._load_provider_plugins``), in this order:
#: (module, function). Copilot's is the default configuration under its
#: name; it is listed so that every adapter's registration runs the same way.
AUTH: tuple[tuple[str, str], ...] = (
    (_ADAPTERS + "anthropic.auth_adapter", "register_anthropic_auth"),
    (_ADAPTERS + "openai_codex.auth_adapter", "register_codex_auth"),
    (_ADAPTERS + "google_gemini_cli.auth_adapter", "register_gemini_cli_auth"),
    (_ADAPTERS + "xai_subscription.auth_adapter", "register_xai_subscription_auth"),
    (_ADAPTERS + "github_copilot.auth_adapter", "register_github_copilot_auth"),
)


__all__ = ["AUTH", "STREAMS", "Stream"]
