"""Unit tests for the ``examples/sdk_app`` CLI + MCP example."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from openprogram import script_roles

from examples.sdk_app.app import app, keyword_stats, summarize, writer


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))


def test_summarize_uses_agent_structured_output_with_script_roles(tmp_path: Path) -> None:
    doc = tmp_path / "paper.txt"
    doc.write_text("OpenProgram unifies CLI flags and MCP tools.", encoding="utf-8")

    scripted = {
        "summary": "Unifies CLI and MCP from one definition.",
        "key_points": ["Single schema source", "Stdio MCP server"],
    }
    with script_roles({writer: [scripted]}) as calls:
        result = summarize(str(doc), max_words=60)

    assert result == scripted
    assert len(calls[writer]) == 1
    assert "OpenProgram unifies CLI flags and MCP tools." in calls[writer][0].text
    assert "60" in calls[writer][0].prompt


def test_cli_summarize_json_and_keyword_stats(tmp_path: Path) -> None:
    doc = tmp_path / "notes.txt"
    doc.write_text("MCP tools and CLI flags share one schema. mcp works!", encoding="utf-8")

    scripted = {
        "summary": "Shared schema for CLI and MCP.",
        "key_points": ["Shared schema"],
    }
    out = io.StringIO()
    err = io.StringIO()
    with script_roles({writer: [scripted]}):
        code = app.main(
            ["summarize", "--path", str(doc), "--max-words", "50", "--json"],
            stdout=out,
            stderr=err,
        )

    assert code == 0, err.getvalue()
    assert json.loads(out.getvalue()) == scripted

    stats = keyword_stats(str(doc), ["mcp", "schema"], case_sensitive=False)
    assert stats["counts"] == {"mcp": 2, "schema": 1}
    assert stats["total_matches"] == 3

    stats_out = io.StringIO()
    code = app.main(
        [
            "keyword_stats",
            "--path",
            str(doc),
            "--keywords",
            "mcp",
            "schema",
            "--case-sensitive",
            "--json",
        ],
        stdout=stats_out,
        stderr=err,
    )
    assert code == 0, err.getvalue()
    parsed = json.loads(stats_out.getvalue())
    assert parsed["counts"] == {"mcp": 1, "schema": 1}
    assert parsed["total_matches"] == 2
