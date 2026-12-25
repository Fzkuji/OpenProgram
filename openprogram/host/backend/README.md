# `openprogram/host/backend/`

> Pluggable execution backend for shell-style tools.

## Overview

The ``bash`` tool (and any future sibling that wants to) routes
command execution through ``machines.get_active_backend().run(...)`` instead
of calling ``subprocess`` directly. That keeps the tool code
backend-agnostic.

Four backends ship out of the box:
    local    — subprocess.run on this computer
    docker   — a long-lived container per conversation (``docker exec``)
    ssh      — ``ssh <target> "..."`` per call, one shared connection
    wsl      — ``wsl.exe --distribution <name>`` per call, on Windows

Which one runs is decided by the session's environment
(``openprogram.host.machines``, which sits above the backends): a
conversation runs on its project's machine, and the backend follows that
machine's connection method. This module keeps, in ``SHELLS``, which
methods commands run through: ``local``, ``ssh``, ``wsl`` and ``docker``; the
machines ask ``shell_for`` and ``backend_for``, build the backend for the
running session (``machines.get_active_backend``) and register ``ssh``,
``wsl`` and ``docker`` as connection methods (``machines.shells``). The backends
know nothing of configured machines.

## Files in this directory

- **`base.py`** — Backend ABC + shared RunResult type
- **`cloud_sandboxes.py`** — Cloud sandbox drivers for E2B and Firecracker MicroVM control planes
- **`docker.py`** — Docker backend
- **`env_image_builder.py`** — Content-Addressed Declarative Sandbox Environment Image Builder with Merkle layer caching
- **`local.py`** — Local backend
- **`memory_checkpoint.py`** — Unified Live Memory + Filesystem Sandbox Hibernation & Restore helpers
- **`mesh.py`** — Transparent N-Computer MeshExecutionBackend & mesh:// URI parser for unified remote execution
- **`mesh_transfer.py`** — Raw bytes to and from a command on a paired computer, in pieces that its ``exec`` route carries
- **`process.py`** — Collect a local command with execution cancellation and child cleanup
- **`program.py`** — A program that runs on a machine for a while and talks over its standard input and output
- **`remote_sandbox.py`** — HTTP client backend driver for remote/cloud execution sandboxes (Modal/Firecracker/worker)
- **`sandbox_snapshots.py`** — CoW sandbox snapshot registry, APFS/reflink local snapshots, and async PTY streaming
- **`ssh.py`** — SSH backend
- **`ssh_config.py`** — The hosts named in the user's SSH configuration, for Add device → SSH server
- **`visual_runtime.py`** — Headless Chromium CDP, Xvfb virtual desktop & deterministic VirtualViewport visual runtime
- **`workdir.py`** — Resolve a one-shot shell location without changing worktree or process state
- **`wsl.py`** — WSL backend

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
