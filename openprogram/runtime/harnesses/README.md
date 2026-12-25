# `openprogram/runtime/harnesses/`

> Outside coding agents that run a conversation's turns (Codex, Claude Code, DeepSeek Harness, Gemini CLI and Hermes over ACP, any other agent with an ACP server, Antigravity's app or its headless ``agy``, Cursor's CLI).

## Overview

A conversation whose model belongs to a harness provider (``codex-harness``)
hands each turn to that agent's engine instead of OpenProgram's agent loop:
the agent makes the model calls and runs the tools, OpenProgram streams what
it does, asks the person its approvals and keeps the record.

## Files in this directory

- **`archive_sync.py`** — Propagate OpenProgram archive/unarchive changes back to supported external harnesses
- **`capabilities.py`** — The capabilities an external engine actually supplies to a conversation
- **`execution.py`** — Admission and dispatch for the selected external conversation engine
- **`failure.py`** — Why an outside agent could not run a turn, in both languages
- **`folder_files.py`** — The files of a folder that an outside agent reads by itself, before it is started or continued there
- **`handoff.py`** — Which harness thread a turn continues, and the turns that thread has not seen
- **`host_tools.py`** — OpenProgram's tools for the conversation an outside agent runs, given to that agent
- **`kept.py`** — What the last Worker read of the outside agents, for the Worker after it
- **`launch.py`** — How an outside agent's program is started, its message among the arguments
- **`machine.py`** — An outside agent that runs where the conversation's folder is: on an SSH host or in a WSL distribution
- **`models.py`** — The outside agents installed on this computer, their sign-in and models (``GET /api/harnesses``)
- **`permissions.py`** — An outside agent's tool calls, decided as OpenProgram's own
- **`session_removal.py`** — Remove a session an outside agent kept, in the way the agent itself documents
- **`steering.py`** — Messages the person sends while an outside agent's turn runs
- **`thinking_effort.py`** — Thinking / reasoning-effort picker config + runtime apply helpers
- **`tools_relay.py`** — An MCP server on stdio that passes each message on to the Worker
- **`turn.py`** — What the turns of all outside agents have in common: their state, their calls' cards, and how a call ends
- **`turn_files.py`** — What an outside agent's turn changes in the files
- **`usage.py`** — External turn evidence kept separate from host provider receipts

## Sub-packages

- **`acp/`** — Any agent with an Agent Client Protocol server run as a conversation engine (Grok Build, OpenCode, Pi, Goose, GitHub Copilot CLI, and the person's own entries)
- **`antigravity/`** — Google Antigravity run as a conversation's engine: the person's own Antigravity app, or its ``agy`` CLI run headless, answers
- **`claude_code/`** — Claude Code as a conversation's engine: the person's own installed Claude Code runs the turns
- **`codex/`** — Codex (OpenAI's coding agent) driven through ``codex app-server``
- **`cursor/`** — Cursor's ``cursor-agent`` run as a conversation's engine: each turn is one ``cursor-agent -p`` in the chat's folder
- **`deepseek/`** — DeepSeek Harness run as a conversation engine over ACP
- **`gemini_cli/`** — Google's Gemini CLI run as a conversation engine over ACP (``gemini --acp``)
- **`hermes/`** — Hermes Agent (Nous Research) run as a conversation engine over ACP (``hermes acp``)

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
