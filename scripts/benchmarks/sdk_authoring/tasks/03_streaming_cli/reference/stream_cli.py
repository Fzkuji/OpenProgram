"""Reference solution for Task 03 (03_streaming_cli)."""
from __future__ import annotations

import argparse
import sys
from typing import Sequence, TextIO

from openprogram import Agent

speaker = Agent(
    instructions="Reply concisely to the user's prompt.",
    tools=[],
)


def stream_prompt(prompt: str, out: TextIO | None = None) -> str:
    """Stream the Agent reply for ``prompt`` to ``out`` and return the full text."""
    target = sys.stdout if out is None else out

    def _on_stream(event: dict) -> None:
        if event.get("type") == "text":
            chunk = event.get("text", "")
            if chunk:
                target.write(chunk)
                target.flush()

    return str(speaker(prompt, on_stream=_on_stream))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stream an Agent reply to stdout.")
    parser.add_argument("--prompt", required=True, help="Prompt text to send.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    reply = stream_prompt(args.prompt, out=sys.stdout)
    if reply and not reply.endswith("\n"):
        sys.stdout.write("\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
