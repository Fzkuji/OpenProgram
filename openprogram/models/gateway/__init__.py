"""Model gateway: outside agents run on OpenProgram's models.

Coding agents (Claude Code, Codex, and any client of the same APIs) send
their model requests to the Worker under ``/gateway/``; each request is read
into OpenProgram's own message types (``models/providers/types.py``), sent
through the provider layer to the model the request names as an explicit
``provider/model`` reference, and the provider's events are written back in
the client's protocol. The design follows yetone/magpie (MIT License).

  messages.py           Anthropic Messages in and out (Claude Code)
  web_search.py         Anthropic's web search tool on Messages
  advisor.py            Claude Code's advisor tool on Messages, run by the gateway
  responses.py          OpenAI Responses in and out (Codex)
  responses_ws.py       Responses over a WebSocket
  prev_response.py      previous_response_id over HTTP, kept per key for 6 hours
  compact.py            /responses/compact, on the provider's own route
  chat_completions.py   OpenAI Chat Completions in and out
  gemini.py             Google's Gemini API in and out (Gemini CLI)
  ollama.py             the Ollama API (VS Code's Copilot and others)
  media.py              images (generations, edits), embeddings, rerank
  image_models.py       the models it draws with, the default one first
  systemone.py          System One (/v1/systemone) on the providers' decision models
  decisions.py          OpenAI's Decisions API (/v1/decisions), System One's models translated
  realtime.py           OpenAI's Realtime API over a WebSocket, passed on to the provider
  native.py             a provider's own API (/v1/openprogram/native/…) with its key
  videos.py             OpenAI's Videos API on OpenAI, Grok, Ark and MiniMax
  audio.py              speech, transcription and translation
  dashscope.py          DashScope's own image, video, speech and transcription APIs
  mcp/forward.py        MCP servers OpenProgram signed in to, lent to agents with its token
  mcp/port.py           the MCP servers and their sign-ins, handed down by the extensions
  claude_code_port.py   the user's Claude Code for the Claude plan, handed down by the runtime
  model_information.py  the model list with what clients read of each model,
                        each agent's own picks, labels and prices
  conversion.py         shared pieces: model lookup, signatures, tool choice
  stream.py             one upstream call; errors in the client's shape
  attribution.py        which agent a request came from: path, key, User-Agent
  keys.py               the gateway key, and each agent's own (token_for)
  key_scope.py          which models a key may use (key_allows)
  self_proof.py         whether an address answers as this gateway
  remote_openprogram.py another computer's OpenProgram as a provider: its models,
                        quotas, Library and agents' picks
  remote_share.py       what this OpenProgram tells another that uses it
  address.py            the Worker address an agent is pointed at
  launch.py             overrides for a harness OpenProgram starts itself
  agents/               the agent registry: one module per agent, the engine
                        that writes and restores their configs, lifecycle,
                        their desktop apps found and restarted
  artifacts/            hosted artifact storage, pages, live rooms, comments, shares
  claude_plan/          Claude Code subscription plan bridge, TUI driver, MCP helper
  codex/                Codex accounts, app-server bridge, policies, bindings, store
  edit/                 surgical TOML, JSON(C), YAML and dotenv edits
  mcp/                  MCP servers, forwarding, hubs, sessions, tool surfaces
  stash.py              original values kept until they are put back

Upstream calls use only the providers configured in OpenProgram and their
own credentials. A credential the client sends authenticates it to the
gateway and is never forwarded; the one exception is Codex beside its
ChatGPT sign-in, whose turns on ChatGPT's own models go on to OpenAI on
Codex's ChatGPT accounts, remembered owner-only in OpenProgram's state
(codex/beside.py, codex/logins.py). Claude Code beside its
Claude plan sign-in has its turns on Anthropic's own models answered by
running the user's own `claude` on the sign-in it keeps itself, never
relayed (claude_plan/plan.py).

See docs/reference/design/integrations/model-gateway.html.
"""
