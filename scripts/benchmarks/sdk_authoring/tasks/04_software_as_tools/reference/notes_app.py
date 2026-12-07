"""Reference solution for Task 04 (04_software_as_tools)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from openprogram import Agent, Context, JsonSchemaOutput, check_cancelled
from openprogram.interfaces.sdk import App

NOTE_SUMMARY_SCHEMA = JsonSchemaOutput(
    name="note_summary",
    schema={
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["summary", "tags"],
        "additionalProperties": False,
    },
)

writer = Agent(
    instructions="Summarize short engineering notes and extract concise tags.",
    tools=[],
)

app = App("notes_tools", description="Summarize notes and count keyword terms.")


@app.command
def summarize_note(path: str, max_words: int = 80) -> dict[str, Any]:
    """Summarize a UTF-8 note file into a short summary and tags.

    Args:
        path: Path to the UTF-8 note file.
        max_words: Maximum number of words for the summary.
    """
    check_cancelled()
    text = Path(path).read_text(encoding="utf-8")
    return writer(
        f"Summarize this note in at most {max_words} words and extract tags.",
        context=Context({"note": text}),
        response_format=NOTE_SUMMARY_SCHEMA,
    )


@app.command
def count_terms(
    path: str,
    terms: list[str],
    case_sensitive: bool = False,
) -> dict[str, Any]:
    """Count occurrences of specified terms in a UTF-8 note file.

    Args:
        path: Path to the UTF-8 note file.
        terms: Terms to count in the note.
        case_sensitive: Whether term matching is case-sensitive.
    """
    check_cancelled()
    text = Path(path).read_text(encoding="utf-8")
    haystack = text if case_sensitive else text.lower()
    counts = {
        term: haystack.count(term if case_sensitive else term.lower())
        for term in terms
    }
    return {
        "path": path,
        "counts": counts,
        "total": sum(counts.values()),
    }


if __name__ == "__main__":
    app.run()
