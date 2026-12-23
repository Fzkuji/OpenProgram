# `openprogram/operations/worker/`

> Persistent worker process for OpenProgram.

## Overview

The worker is a long-running process that hosts the webui WebSocket
server (model calls, sessions, tool execution) and any configured
channel adapters (Discord, Telegram, WeChat, ...). All TUI / Web UI
front-ends connect to this single process, so multiple front-ends and
external channels share state.

Public surface (re-exported here for convenience):

    spawn_detached()       — fork a worker, return immediately
    run_foreground()       — run in the current process; blocks until SIGTERM
    stop_worker()          — SIGTERM the live worker
    restart_worker()       — stop + start
    print_status()         — pretty-printed status (PID, port, uptime)
    current_worker_pid()   — PID of the live worker, or None
    read_worker_port()     — port the live worker is listening on, or None

    services.install()     — install launchd / systemd user service
    services.uninstall()   — remove the service
    services.status()      — service-manager view of the install state

## Files in this directory

- **`config_reloader.py`** — Reactive hot config reloader notifying live subsystems on config mutations
- **`control_plane_daemons.py`** — Supervised background control-plane daemons for workflows, timers, swarms, batches, and routing
- **`dev_instance.py`** — The development instance of a source checkout, beside the official App
- **`fleet.py`** — Cluster-wide worker fleet registry, heartbeat health checks, and graceful drain
- **`handover.py`** — One worker replaces another with its imports already done
- **`idle_reaper.py`** — Background reaper sweeping idle LSP servers, local MCP servers (their tools stay listed), Docker containers, and worktrees
- **`library_readiness.py`** — Do once per base what its libraries cost a process the first time, on this computer
- **`lifecycle.py`** — Lifecycle controls for the persistent worker process
- **`runner.py`** — Foreground run-loop for the persistent worker
- **`services_ready.py`** — Whether the services a worker starts after binding its port are up
- **`startup_log.py`** — Worker status lines stamped with the seconds since the process started
- **`subsystems.py`** — What this worker started, as reported to ``/api/diagnostics``
- **`web.py`** — Manage the Next.js frontend subprocess

## Sub-packages

- **`services/`** — System service integration for the persistent worker

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
