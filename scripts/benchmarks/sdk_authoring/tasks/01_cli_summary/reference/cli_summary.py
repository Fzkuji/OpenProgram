"""Reference solution for Task 01 (01_cli_summary)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from openprogram import Agent, Context, JsonSchemaOutput

SUMMARY_SCHEMA = JsonSchemaOutput(
    name="document_summary",
    schema={
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "summary": {"type": "string"},
            "key_points": {"type": "array", "items": {"type": "string"}},
            "word_count": {"type": "integer"},
        },
        "required": ["title", "summary", "key_points", "word_count"],
        "additionalProperties": False,
    },
)

summarizer = Agent(
    instructions="Summarize the provided document into the requested JSON schema.",
    tools=[],
)


def summarize_file(path: str | Path) -> dict[str, Any]:
    """Read ``path`` and return a structured JSON summary dictionary."""
    text = Path(path).read_text(encoding="utf-8")
    return summarizer(
        "Summarize the document and count its approximate words.",
        context=Context({"document": text}),
        response_format=SUMMARY_SCHEMA,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize a UTF-8 text file as JSON.")
    parser.add_argument("--file", required=True, help="Path to the UTF-8 text file.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    target = Path(args.file)
    if not target.is_file():
        print(f"Error: file not found: {target}", file=sys.stderr)
        return 1

    result = summarize_file(target)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
