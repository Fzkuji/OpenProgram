"""Draft and check one paper section from author-supplied text."""

from .workflow import write_paper_section

PROGRAM_ENTRIES = [write_paper_section]
ENTRY_OPTIONS = {
    "write_paper_section": {
        "input": {
            "section": {"description": "Section, scope and desired length"},
            "context": {"description": "Author notes or data, separated by blank lines", "multiline": True},
            "reference": {"description": "Style example only, never evidence", "multiline": True},
            "before": {"description": "Read-only preceding text", "multiline": True},
            "after": {"description": "Read-only following text", "multiline": True},
            "output": {"options": ["Markdown", "LaTeX"]},
            "compete": {"description": "Compare with an independent draft in both orders"},
            "publication": {"description": "Check a blind reading against every note instead of voting"},
        }
    }
}

__all__ = ["PROGRAM_ENTRIES", "ENTRY_OPTIONS", "write_paper_section"]
