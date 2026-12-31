# `openprogram/state/memory/`

Persistent, Markdown-workspace memory for OpenProgram agents.

**Design doc:** [`docs/reference/design/memory/overview.html`](../../docs/reference/design/memory/overview.html).
Read that first — this README is a navigation aid for working in the
directory, not a substitute.

## TL;DR

Memory is a workspace of Markdown files under:
- Personal memory (home project): `<state>/projects/default/memory/`
- Project memory: `<state>/projects/<project-id>/memory/`
- Agent self-spaces (when configured): `<state>/memory-spaces/agents/<agent-id>/`

Each workspace holds:

1. `topics/**/*.md` — the editable semantic memory, in folders that follow meaning: a thing with several notes is a folder (`overview.md` plus one file per aspect), things of one kind sit under a kind folder (`management/filing.py`).
   Every paragraph ends in a stable `^block-id` and cites a footnote
   linking the chat message it rests on, `/s/<session>#<message>`. The
   chat history is the evidence; memory keeps no copy of it.
2. `MEMORY.md` — the entry point injected into every session: a map of the
   workspace kept by the memory agents, then a core section deterministically
   rendered from `topics/core.md` (pinned blocks first, then file order,
   within `core_max_tokens`).

`timeline/`, `recent_events.jsonl` and `relations.json` are derived and
rebuilt after every write. Memory does not own scheduled work. Scheduler tasks
may keep stable `workspace_id` + `memory_id` references to Topic blocks and
resolve their current content at execution time.

Writing happens in the background, not in the conversation: in the default
`auto` trigger mode, turns are written on context compaction, every 12
substantive unwritten turns (~6 exchanges), at 16k tokens, or after 20 minutes
idle; a nightly / threshold pass organizes what has landed.

Settings live under `memory.*`, including hybrid recall tuning
(`retrieval.*`), project-layer reading and writing (`layers.*`), writer
trigger/model/verification (`writer.*`), core budget (`core.*`), and daily
organize budgets (`organize.daily_tokens`).

## File map

| Path | Role |
|---|---|
| `_io.py` | Shared owner-only (`0o600`) file locks, atomic writes, and deadline-bounded `git` runner |
| `store.py` | Where workspaces live on disk (`root()`, `ensure()`, `workspace_id()`) and Git history init |
| `store_migrations.py` | One-time legacy workspace migrations (superseded layout, `sources/` -> chat links, `0600`/`0700` permissions) |
| `backend.py` | `MemoryBackend` ABC, write-failure taxonomy, and the `<memory-context>` fence |
| `local_backend.py` | `LocalMemoryBackend` — the lifecycle hooks the agent runtime calls |
| `policy.py` | Per-execution memory access: modes, spaces, the commit guard (entered via `openprogram/runtime/conversation/memory_execution.py`) |
| `project_layer.py` | A project's own memory: which one, when it is read, routing writes across personal/project layers |
| `waiting_turns.py` | Which turns may become memory; how many wait |
| `writing.py` | Accumulate, write, verify; the nightly reorganize |
| `organizing.py` | Organize the Topics changed since the last pass, when enough writes have gathered |
| `budget.py` | Per-workspace daily token cap on organizing passes (`memory.organize.daily_tokens`) |
| `scheduler.py` | Daemon thread; the 03:00 reorganize of every space and project, and the threshold organize the idle watcher runs |
| `ingest_state.py` | Durable idle-watcher ingest state, retry backoff, and scope-based failure stops (`ingest-state.json`) |
| `session_watcher.py` | Writes a session's remainder once it goes idle |
| `checkpoints.py` | Five-minute Git checkpoints for manual edits |
| `references.py` | Stable references to Topic blocks, for the Scheduler |
| `chat_references.py` | Citing chat messages: refs, links, which messages may be cited, excerpts |
| `workspace_layout.py` | Names the runtime owns inside a workspace (`.scriptorium`/`.nativemem`, revision filters) |
| `tool_names.py` | Canonical `MEMORY_TOOL_NAMES` shared across policy, tool presets, and setup |
| `management/` | Transactional staging (`workspace.py`, `structure_view.py`, `block_views.py`, `transaction.py`, `patching.py`, `topic_normalization.py`, `filing.py`, `ownership.py`, `verification.py`, `agent.py`, `tools.py`, `api.py`, `config.py`, `guidance.py`) |
| `retrieval/` | BM25, embedding and hybrid search; layered reads across workspaces |
| `markdown/` | The topic format — blocks, footnotes, links |
| `prompts/` | What the writer, the organizer and the verifier are told |
| `runtime/` | Node marks, thresholds, derived views (`derived_views.py`), core pinning (`core_pins.py`), recall usage (`recall_usage.py`), guide rendering (`memory_guide.py`), batch sources (`batch_sources.py`), tokenization (`tokenization.py`), first-seen dates (`first_seen.py`), and writer status (`writer_status.py`) |
| `writer_agent.py` | The writer result types and the hook the runtime registers its writer through (`OpenProgramAgent`, in `openprogram/runtime/conversation/memory_agent.py`) |

## Below the runtime

Memory is part of `openprogram.state` and never imports
`openprogram.runtime`, not even inside a function. What it needs from the
runtime comes through ports the runtime fills in when it loads
(`openprogram/runtime/lower_layers.py`):

- `state/store/current.py` — `current_store()`, the session store of the
  active Context;
- `state/facts/execution.py` — the bound session, the saved-Agent registry
  (`agent_registry()`), used by `policy.py`, `project_layer.py` and
  `scheduler.py`;
- `state/event_sink.py` — `memory.*` events and the writer-failure frame;
- `state/authority.py` — the authority record a turn carries, which decides
  whose words may become memory;
- `writer_agent.py` — the writer itself.

## Working here

The writer runs on the user's own login and on the configured writer model,
default Agent model, or last used model, so nothing needs a separate API key.
A write is transactional: it stages, validates and installs, or it changes
nothing.

Two invariants worth knowing before editing:

- **Block IDs are the runtime's.** A `^id` that disappears breaks every
  view and link reaching it, so the writer copies them through and the
  transaction rejects an edit that drops one.
- **A new citation must name a real chat message.** Topics can be
  rewritten freely, but a footnote added by an edit is checked against
  the session store: the message must exist and be a person's or the
  assistant's words. Committed citations are left alone, so deleting a
  chat leaves its memory standing.
