"""semble_search — semantic + lexical code search.

Natural-language or code query → ranked code chunks (not whole files),
so the LLM gets the relevant region without paying for surrounding
noise. Index cache lives in the family's ``shared`` module.
"""
from __future__ import annotations

import os
from typing import Optional

from openprogram.programs._host.runtime import function
from openprogram.programs.tools.code.semble.shared import (
    _format_results,
    _resolve_path,
    current_index,
)


_DESCRIPTION = (
    "Semantic + lexical code search. Returns code chunks (not whole "
    "files) ranked by relevance to a natural-language or code query.\n"
    "\n"
    "- `query` can be natural language ('how does login work') or an "
    "identifier / code snippet ('save_pretrained').\n"
    "- `path` defaults to cwd; the first search of a folder builds its "
    "index, and later ones read the files that changed since.\n"
    "- Honors `.gitignore` (and `.sembleignore` if present) when "
    "selecting files to index.\n"
    "- Prefer this for concept/intent queries. Use `grep` for exact-"
    "string searches (constants, env vars, error messages). Use "
    "`glob` to find files by name — semble does not search by filename."
)


@function(
    name="semble_search",
    description=_DESCRIPTION,
    max_result_weight=5_000,
    toolset=["core", "research"],
)
def semble_search(query: str,
                  path: Optional[str] = None,
                  top_k: int = 5) -> str:
    """Semantic + lexical code search.

    Args:
        query: Natural-language description or code / identifier snippet.
        path: Repo root to search. Defaults to cwd.
        top_k: Max number of chunks to return (1-20). Default 5.
    """
    root = _resolve_path(path)
    if not os.path.isdir(root):
        return f"Error: path not a directory: {root}"
    top_k = max(1, min(20, int(top_k)))
    try:
        with current_index(root) as idx:
            return _format_results(idx.search(query, top_k=top_k))
    except Exception as e:  # noqa: BLE001
        return f"Error: search failed: {type(e).__name__}: {e}"
