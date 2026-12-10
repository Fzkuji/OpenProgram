"""Agent-facing language-server tool family.

Three ``@function`` LLM-callable tools over
:mod:`openprogram.host.lsp`, one per subdirectory:

  * ``lsp_diagnostics`` — type-checker errors and warnings for a file
  * ``lsp_references``  — every real use of a symbol
  * ``lsp_definition``  — a symbol's true declaration site

Coordinates shared by the tools are 1-based; ``shared.py`` converts to
LSP's 0-based positions. Self-register via @function on import.
"""
from .lsp_call_hierarchy import lsp_call_hierarchy
from .lsp_definition import lsp_definition
from .lsp_diagnostics import lsp_diagnostics
from .lsp_hover import lsp_hover
from .lsp_references import lsp_references
from .lsp_symbols import lsp_symbols

__all__ = [
    "lsp_call_hierarchy",
    "lsp_diagnostics",
    "lsp_hover",
    "lsp_references",
    "lsp_symbols",
    "lsp_definition",
]
