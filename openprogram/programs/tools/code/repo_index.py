"""Backward-compatible re-export of pure-state :mod:`openprogram.state.code_index`."""
from __future__ import annotations

from openprogram.state.code_index import (
    RepoCodeIndex,
    RepoSymbol,
    clear_repo_map_cache,
    close_pooled_repo_indices,
    get_pooled_repo_index,
    invalidate_repo_map_for_root,
    notify_repo_file_changed,
)

__all__ = [
    "RepoCodeIndex",
    "RepoSymbol",
    "clear_repo_map_cache",
    "close_pooled_repo_indices",
    "get_pooled_repo_index",
    "invalidate_repo_map_for_root",
    "notify_repo_file_changed",
]
