# `openprogram/models/gateway/`

> Model gateway: outside agents run on OpenProgram's models.

## Overview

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
  mcp_forward.py        MCP servers OpenProgram signed in to, lent to agents with its token
  mcp_port.py           the MCP servers and their sign-ins, handed down by the extensions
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
  edit/                 surgical TOML, JSON(C), YAML and dotenv edits
  stash.py              original values kept until they are put back
  codex_app.py          the Codex app's model catalog and thread history

Upstream calls use only the providers configured in OpenProgram and their
own credentials. A credential the client sends authenticates it to the
gateway and is never forwarded; the one exception is Codex beside its
ChatGPT sign-in, whose turns on ChatGPT's own models go on to OpenAI on
Codex's ChatGPT accounts, remembered owner-only in OpenProgram's state
(codex_beside.py, codex_logins.py). Claude Code beside its
Claude plan sign-in has its turns on Anthropic's own models answered by
running the user's own `claude` on the sign-in it keeps itself, never
relayed (claude_plan.py).

See docs/reference/design/integrations/model-gateway.html.

## Files in this directory

- **`address.py`** — Where a harness reaches the gateway: this profile's Worker, on loopback
- **`advisor.py`** — Claude Code's advisor on ``/v1/messages``, run by the gateway
- **`agent_accounts.py`** — Which credential of a provider an outside agent is set to use
- **`agent_effort.py`** — The reasoning effort picked in OpenProgram for an agent whose own config can't carry one
- **`agy_subagent.py`** — Antigravity CLI's subagents and swarm workers moved onto the model set for its subagents
- **`artifact_assets.py`** — Files people add to an artifact's page: its assets
- **`artifact_comments.py`** — The viewer's comments on an artifact's page, and sending one to the agent
- **`artifact_page.py`** — An artifact's page as a browser opens it, and its runtime's calls
- **`artifact_room.py`** — An artifact page's room on this computer: ``room``
- **`artifact_sample.py`** — An artifact page asking a model: ``sample``
- **`artifact_share.py`** — A page the user shares, served to anyone with its link from this computer
- **`artifact_store.py`** — Artifacts: pages an agent publishes for the user, kept with every version
- **`attribution.py`** — Which agent a gateway request came from, for the usage ledger
- **`audio.py`** — Speech and transcription: ``/v1/audio/speech``, ``/transcriptions``, ``/translations``
- **`chat_completions.py`** — OpenAI Chat Completions (``POST /v1/chat/completions``) in and out
- **`claude_code_port.py`** — What the gateway's Claude plan needs of the person's Claude Code
- **`claude_plan.py`** — Claude Code's Claude plan, served by running the user's own Claude Code
- **`claude_plan_mcp.py`** — The stdio MCP server a Claude plan run's Claude Code starts for the caller's tools
- **`claude_plan_tui.py`** — Claude Code's interactive mode for a Claude plan run
- **`claude_plan_warm.py`** — Starting a Claude plan's next window as soon as the last one resets
- **`claude_subagent.py`** — Claude Code's Explore and Plan subagents moved onto the model set for its subagents
- **`codex_accounts.py`** — Codex's ChatGPT accounts: their allowances, routing, and the sign-in moved on
- **`codex_app.py`** — The Codex app on OpenProgram's models
- **`codex_beside.py`** — Codex beside its ChatGPT sign-in: OpenProgram's models join ChatGPT's
- **`codex_bindings.py`** — Upgrade a shared native Codex gateway connection to independent App and CLI settings
- **`codex_bundled.py`** — What official Codex sends a model, as its rust-v0.172.0 release has it
- **`codex_logins.py`** — The ChatGPT accounts OpenProgram remembers for Codex, and their tokens
- **`codex_policy.py`** — The Codex row's policies for its ChatGPT accounts
- **`codex_projects.py`** — One list of projects for every account of the Codex app
- **`codex_store.py`** — Codex's own ChatGPT sign-in, read and written where Codex keeps it
- **`compact.py`** — ``POST /v1/responses/compact``: Codex's remote compaction
- **`conversion.py`** — What the three client protocols share on the way in and out
- **`dashscope.py`** — DashScope's own media APIs: Alibaba's images, videos, speech and transcripts
- **`decisions.py`** — OpenAI's Decisions API: ``POST /v1/decisions``
- **`desktop.py`** — Claude Desktop on the gateway: the model ids it keeps, and its requests
- **`drawing_route.py`** — The model an image Codex's tool asks for is drawn with: the provider that served Codex's turn
- **`dsh_compact.py`** — DeepSeek Harness's compactions, put on the model picked for them
- **`gemini.py`** — Google's Gemini API (``/v1beta``) in and out, for Gemini CLI and Google's SDKs
- **`image_models.py`** — The models the gateway draws with for an agent's own list, the default one first
- **`kept_picks.py`** — An agent's choices that outlive disconnecting (magpie ``Field.Own``)
- **`key_scope.py`** — Whether a model a subagent pick moves a turn to may serve it
- **`keys.py`** — The gateway key: what a harness config authenticates to ``/gateway/`` with
- **`launch.py`** — Launch overrides for a harness OpenProgram starts for a chat
- **`masking.py`** — An agent's request masked before the gateway routes it, with request redaction on
- **`mcp_artifacts.py`** — OpenProgram Artifacts: pages an agent publishes for the user, as an MCP server
- **`mcp_browser.py`** — The user's own browser, through OpenProgram, as an MCP server of the gateway's own
- **`mcp_forward.py`** — MCP servers OpenProgram is signed in to, lent to agents through the gateway
- **`mcp_hub.py`** — The MCP hub: one MCP server an agent is given for all of OpenProgram's
- **`mcp_image.py`** — OpenProgram's image and video generation as an MCP server of the gateway's own
- **`mcp_memory.py`** — OpenProgram Memory: the memory every agent shares, as an MCP server
- **`mcp_port.py`** — What the gateway needs of OpenProgram's MCP servers
- **`mcp_serve.py`** — OpenProgram's own MCP servers, which the gateway serves to agents
- **`mcp_sessions.py`** — OpenProgram Sessions: what was said in every session, as an MCP server
- **`mcp_settings.py`** — OpenProgram Settings: how OpenProgram is set up, as an MCP server
- **`mcp_tools.py`** — OpenProgram's tools as an MCP server of the gateway's own
- **`mcp_vision.py`** — OpenProgram's image recognition as an MCP server of the gateway's own
- **`mcp_web_search.py`** — OpenProgram's web search as an MCP server of the gateway's own
- **`media.py`** — The gateway's image, video, embedding and rerank models: listed and served
- **`messages.py`** — Anthropic Messages (``POST /v1/messages``) in and out, for Claude Code
- **`model_information.py`** — The gateway's model list, with what clients read about each model
- **`native.py`** — A provider's own API through the gateway: ``/v1/openprogram/native/{provider}/{path}``
- **`ollama.py`** — The Ollama API, for clients that take a custom endpoint only as an Ollama server
- **`openrouter_upstream.py`** — A model's upstream at OpenRouter: the one provider OpenRouter serves it from
- **`own_mcp_port.py`** — What OpenProgram's own MCP servers need of the layers above the models
- **`own_servers.py`** — The MCP servers the gateway serves itself, as an app that gives a model MCP servers asks for them
- **`prev_response.py`** — ``previous_response_id`` over HTTP: the conversation a Responses client names
- **`realtime.py`** — OpenAI's Realtime API over a WebSocket: ``GET /v1/realtime?model=…`` upgraded
- **`remote_openprogram.py`** — Another computer's OpenProgram as a provider: its models, quotas, Library and agents' picks
- **`remote_share.py`** — What this OpenProgram tells another that uses it as a provider
- **`responses.py`** — OpenAI Responses (``POST /v1/responses``) in and out, for Codex
- **`responses_ws.py`** — OpenAI Responses over a WebSocket (``GET /v1/responses`` upgraded)
- **`science.py`** — Claude Science at the gateway: how it is known, listed models and served
- **`search_native.py`** — The web searches a provider's model ran with its own provider's tool, one usage row each
- **`search_quota.py`** — What the web search's key has left of its limit: Tavily's, by its ``/usage``
- **`self_proof.py`** — Is the gateway at an address this OpenProgram's, or another one's?
- **`speech_port.py`** — What an artifact page's speech needs of OpenProgram's voice settings
- **`stash.py`** — What an agent's config said before OpenProgram pointed it at the gateway
- **`status.py`** — What an agent may ask the gateway about OpenProgram itself: quotas, accounts, usage, its status line
- **`stream.py`** — One upstream call for a gateway request
- **`systemone.py`** — Decision models and magpie's System One API: ``POST /v1/systemone``
- **`trace.py`** — The gateway's routing trace: what became of each request an agent sent, as it went
- **`unrouted.py`** — An agent's turn the gateway holds before routing it: shown, then answered, never held in silence
- **`videos.py`** — OpenAI's Videos API at each vendor's own: ``/v1/videos`` and its content
- **`web_search.py`** — Anthropic's ``web_search`` server tool on ``/v1/messages``

## Sub-packages

- **`agents/`** — The outside agents OpenProgram's gateway can be written into: one registry
- **`edit/`** — Surgical edits of an outside agent's own config files, after magpie's ``internal/edit``

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
