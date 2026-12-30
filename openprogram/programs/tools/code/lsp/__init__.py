"""Agent-facing language-server tool family.

``@function`` LLM-callable tools over :mod:`openprogram.host.lsp`:

  * ``lsp_diagnostics``    — type-checker errors and warnings for a file
  * ``lsp_references``     — every real use of a symbol
  * ``lsp_definition``     — a symbol's true declaration site
  * ``lsp_hover``          — resolved type signature and docstring
  * ``lsp_symbols``        — document outline and workspace symbol search
  * ``lsp_call_hierarchy`` — incoming callers and outgoing callees
  * ``lsp_implementation`` — concrete implementations of an interface/trait
  * ``lsp_code_actions``   — list, preview, or apply quick-fixes and refactorings
  * ``lsp_rename``         — transactional multi-file workspace symbol rename

Coordinates shared by the tools are 1-based; ``shared.py`` converts to
LSP's 0-based positions. Self-register via @function on import.
"""
from .lsp_call_hierarchy import lsp_call_hierarchy
from .lsp_code_actions import lsp_code_actions
from .lsp_definition import lsp_definition
from .lsp_diagnostics import lsp_diagnostics
from .lsp_hover import lsp_hover
from .lsp_implementation import lsp_implementation
from .lsp_references import lsp_references
from .lsp_rename import lsp_rename
from .lsp_symbols import lsp_symbols

__all__ = [
    "lsp_call_hierarchy",
    "lsp_code_actions",
    "lsp_definition",
    "lsp_diagnostics",
    "lsp_hover",
    "lsp_implementation",
    "lsp_references",
    "lsp_rename",
    "lsp_symbols",
]
