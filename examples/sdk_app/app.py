"""Example: expose document tools as both a CLI and a stdio MCP server."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from openprogram import Agent, Context, JsonSchemaOutput, check_cancelled
from openprogram.interfaces.sdk import App

SUMMARY_SCHEMA = JsonSchemaOutput(
    name="paper_summary",
    schema={
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "key_points": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["summary", "key_points"],
        "additionalProperties": False,
    },
)

writer = Agent(
    instructions="You are a concise technical summarization assistant.",
    tools=[],
)

app = App(
    "paper_tools",
    description="Summarize documents and inspect keyword counts.",
)


@app.command
def summarize(path: str, max_words: int = 120) -> dict[str, Any]:
    """Summarize a local text or markdown document.

    Args:
        path: Path to a UTF-8 text document.
        max_words: Target maximum word count for the summary.
    """
    check_cancelled()
    text = Path(path).read_text(encoding="utf-8")
    check_cancelled()
    return writer(
        f"Summarize the document in at most {max_words} words and extract key points.",
        context=Context({"document": text}),
        response_format=SUMMARY_SCHEMA,
    )


@app.command
def keyword_stats(
    path: str,
    keywords: list[str],
    case_sensitive: bool = False,
) -> dict[str, Any]:
    """Count keyword occurrences in a local text file.

    Args:
        path: Path to a UTF-8 text document.
        keywords: Keywords to count across the document.
        case_sensitive: Whether keyword matching is case-sensitive.
    """
    check_cancelled()
    text = Path(path).read_text(encoding="utf-8")
    haystack = text if case_sensitive else text.lower()
    counts: dict[str, int] = {}
    for keyword in keywords:
        check_cancelled()
        needle = keyword if case_sensitive else keyword.lower()
        counts[keyword] = haystack.count(needle) if needle else 0
    return {
        "path": str(path),
        "counts": counts,
        "total_matches": sum(counts.values()),
    }


if __name__ == "__main__":
    app.run()
