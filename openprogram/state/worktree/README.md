# `openprogram/state/worktree/`

> Agent Worktree subsystem.

## Overview

Provides the ``git worktree`` lifecycle (create / merge / discard / list /
keep) used by agent tools to make isolated changes to the user's real
repository before deciding whether to land them.

Public surface:

  * :class:`Worktree`, :class:`WorktreeStatus` — entity + state machine
    (``openprogram.state.worktree.types``).
  * :func:`get_manager` — process-wide :class:`WorktreeManager` singleton
    (``openprogram.state.worktree.manager``).
  * :func:`set_worktree` / :func:`current_worktree_path` — ContextVar
    helpers (``openprogram.state.worktree.context``).

The worktree directory is **never** placed inside ``~/.openprogram/projects/``
— that subtree belongs to OpenProgram's own conversation-memory git
repositories. See ``docs/design/runtime/agent-worktree.md`` Part 1 D4.

## Files in this directory

- **`context.py`** — ``_current_worktree_path`` ContextVar
- **`folder_git.py`** — Per-folder Git state for the composer's git pills
- **`git_hosts.py`** — Which service hosts the repository of a folder, and the GitLab servers it can be
- **`github_problems.py`** — What a refusal of ``gh`` or of a push to GitHub means
- **`gitlab_api.py`** — Requests to the API of the GitLab server a folder's repository is on
- **`include_sync.py`** — ``.worktreeinclude``
- **`init_script.py`** — ``.worktreeinit``
- **`manager.py`** — WorktreeManager
- **`merge_requests.py`** — The merge requests of a folder's GitLab project, in the form of :mod:`.pull_requests`
- **`merge_train.py`** — Multi-worktree merge train: overlap matrix, isolated integration worktree, and 3-way conflict extraction
- **`path_resolve.py`** — Path resolution helper for worktree-aware tools
- **`problem_words.py`** — A refusal of Git, GitHub or a GitLab server for a person, by its code
- **`pull_request_reference.py`** — Resolve a PR reference (``123`` / ``#123`` / ``!123`` / the address of a
- **`pull_requests.py`** — The pull requests of a folder's GitHub repository, read and changed with ``gh``
- **`results.py`** — What Git ignores in a worktree that is about to be removed, such as the results of an experiment
- **`store.py`** — Worktree persistence
- **`types.py`** — Worktree entity + state machine

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
