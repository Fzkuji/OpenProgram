"""Standalone unit tests for ``examples/auto_research_lite``."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from openprogram import script_roles

import examples.auto_research_lite.app as mod


SAMPLE_ARXIV_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2401.00001v1</id>
    <published>2024-01-02T00:00:00Z</published>
    <title>  Agentic Tool Routing
      in Practice </title>
    <summary> We study how language agents select tools via deferred search. </summary>
    <author><name>Ada Lovelace</name></author>
    <author><name>Alan Turing</name></author>
    <link rel="alternate" type="text/html" href="https://arxiv.org/abs/2401.00001v1" />
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2312.99999v2</id>
    <published>2023-12-15T12:00:00Z</published>
    <title>Verifiable Survey Drafting</title>
    <summary>Citation verification checks claims against source abstracts.</summary>
    <author><name>Grace Hopper</name></author>
  </entry>
</feed>
"""


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))


def test_cli_list_and_schema_expose_three_commands() -> None:
    list_out = io.StringIO()
    list_err = io.StringIO()
    code = mod.app.main(["--list"], stdout=list_out, stderr=list_err)
    assert code == 0, list_err.getvalue()
    assert "search_papers" in list_out.getvalue()
    assert "build_outline" in list_out.getvalue()
    assert "check_citations" in list_out.getvalue()

    schema_out = io.StringIO()
    code = mod.app.main(["schema"], stdout=schema_out, stderr=list_err)
    assert code == 0, list_err.getvalue()
    schema = json.loads(schema_out.getvalue())
    names = [entry["name"] for entry in schema["commands"]]
    assert names == ["search_papers", "build_outline", "check_citations"]
    by_name = {entry["name"]: entry for entry in schema["commands"]}
    assert by_name["search_papers"]["inputSchema"]["properties"]["source"]["enum"] == [
        "local",
        "arxiv",
    ]
    assert "anthropic/searchHint" in by_name["build_outline"]["_meta"]


def test_search_papers_local_and_save_to(tmp_path: Path) -> None:
    saved = tmp_path / "papers.json"
    out = io.StringIO()
    err = io.StringIO()
    code = mod.app.main(
        [
            "search_papers",
            "--query",
            "tool APIs",
            "--source",
            "local",
            "--max-results",
            "2",
            "--save-to",
            str(saved),
            "--json",
        ],
        stdout=out,
        stderr=err,
    )
    assert code == 0, err.getvalue()
    payload = json.loads(out.getvalue())
    assert payload["source"] == "local"
    assert payload["count"] == 2
    assert saved.is_file()
    saved_ids = {p["id"] for p in json.loads(saved.read_text(encoding="utf-8"))["papers"]}
    assert saved_ids <= {"2302.04761", "2305.15334", "2210.03629"}


def test_search_papers_arxiv_parses_mocked_atom_xml(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _FakeResponse:
        def __init__(self, data: bytes) -> None:
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["timeout"] = timeout
        return _FakeResponse(SAMPLE_ARXIV_ATOM.encode("utf-8"))

    monkeypatch.setattr(mod.urllib.request, "urlopen", _fake_urlopen)

    result = mod.search_papers("agentic tool routing", max_results=2, source="arxiv")
    assert "search_query=all:agentic%20tool%20routing" in str(captured["url"])
    assert captured["timeout"] == 15.0
    assert result["count"] == 2
    first = result["papers"][0]
    assert first["id"] == "2401.00001v1"
    assert first["title"] == "Agentic Tool Routing in Practice"
    assert first["authors"] == ["Ada Lovelace", "Alan Turing"]
    assert first["year"] == 2024
    assert first["url"] == "https://arxiv.org/abs/2401.00001v1"
    second = result["papers"][1]
    assert second["id"] == "2312.99999v2"
    assert second["authors"] == ["Grace Hopper"]
    assert second["year"] == 2023


def test_build_outline_and_check_citations_workflow_with_script_roles(
    tmp_path: Path,
) -> None:
    papers_file = tmp_path / "papers.json"
    mod.search_papers(
        "reasoning tools",
        max_results=3,
        source="local",
        save_to=str(papers_file),
    )
    saved_papers = json.loads(papers_file.read_text(encoding="utf-8"))["papers"]
    cited_ids = [saved_papers[0]["id"], saved_papers[1]["id"]]

    scripted_outline = {
        "title": "Survey on Tool-Use and Reasoning",
        "thesis": "Interleaving reasoning with tool calls improves accuracy.",
        "sections": [
            {
                "heading": "Interleaved Reasoning and Acting",
                "summary": "Agents alternate between reasoning traces and actions.",
                "citations": [cited_ids[0]],
            },
            {
                "heading": "Self-Supervised Tool Learning",
                "summary": "Models learn API invocation from demonstrations.",
                "citations": [cited_ids[1]],
            },
        ],
    }

    draft_md = tmp_path / "outline.md"
    with script_roles({mod.outline_agent: [scripted_outline]}) as calls:
        outline_res = mod.build_outline(
            topic="Tool-use reasoning agents",
            papers_path=str(papers_file),
            max_sections=3,
            save_to=str(draft_md),
        )

    assert len(calls[mod.outline_agent]) == 1
    assert "Tool-use reasoning agents" in calls[mod.outline_agent][0].text
    assert outline_res["title"] == scripted_outline["title"]
    assert draft_md.is_file()
    draft_json = tmp_path / "outline.json"
    assert draft_json.is_file()

    # Deterministic check on saved Markdown and JSON drafts.
    md_check = mod.check_citations(str(draft_md), str(papers_file), verify_claims=False)
    assert md_check["passed"] is True
    assert md_check["valid_citations"] == cited_ids
    assert md_check["missing_citations"] == []
    assert md_check["uncited_papers"] == [p["id"] for p in saved_papers[2:]]

    json_check = mod.check_citations(str(draft_json), str(papers_file), verify_claims=False)
    assert json_check["passed"] is True
    assert json_check["valid_citations"] == cited_ids

    # Missing citation is caught deterministically.
    bad_md = tmp_path / "bad_outline.md"
    bad_md.write_text(
        f"# Draft\n\nThis cites [{cited_ids[0]}] and [9999.00000].\n",
        encoding="utf-8",
    )
    bad_check = mod.check_citations(str(bad_md), str(papers_file), verify_claims=False)
    assert bad_check["passed"] is False
    assert bad_check["valid_citations"] == [cited_ids[0]]
    assert bad_check["missing_citations"] == ["9999.00000"]

    # Claim verification via Agent + script_roles.
    scripted_claims = {
        "supported_claims": ["Models learn API invocation from demonstrations."],
        "unsupported_claims": [
            {
                "claim": "ReAct achieves 100% accuracy on ImageNet.",
                "cited_id": cited_ids[0],
                "reason": "Abstract does not mention ImageNet.",
            }
        ],
    }
    out = io.StringIO()
    err = io.StringIO()
    with script_roles({mod.claim_verifier: [scripted_claims]}) as verify_calls:
        code = mod.app.main(
            [
                "check_citations",
                "--draft-path",
                str(draft_md),
                "--papers-path",
                str(papers_file),
                "--verify-claims",
                "--json",
            ],
            stdout=out,
            stderr=err,
        )
    assert code == 0, err.getvalue()
    assert len(verify_calls[mod.claim_verifier]) == 1
    verified_payload = json.loads(out.getvalue())
    assert verified_payload["passed"] is False
    assert len(verified_payload["claim_verification"]["unsupported_claims"]) == 1


def test_cli_broken_input_errors_return_nonzero(tmp_path: Path) -> None:
    out = io.StringIO()
    err = io.StringIO()

    # Missing required argument -> argparse exits 2.
    code = mod.app.main(["search_papers"], stdout=out, stderr=err)
    assert code == 2

    # Invalid Literal choice -> argparse exits 2.
    code = mod.app.main(
        ["search_papers", "--query", "rag", "--source", "scholar"],
        stdout=out,
        stderr=err,
    )
    assert code == 2

    # Missing papers file -> command error exits 1.
    code = mod.app.main(
        [
            "build_outline",
            "--topic",
            "RAG",
            "--papers-path",
            str(tmp_path / "does_not_exist.json"),
        ],
        stdout=out,
        stderr=err,
    )
    assert code == 1
    assert "Papers file not found" in err.getvalue()

    # Blank query -> ValueError exits 1.
    err_blank = io.StringIO()
    code = mod.app.main(
        ["search_papers", "--query", "   ", "--source", "local"],
        stdout=out,
        stderr=err_blank,
    )
    assert code == 1
    assert "query" in err_blank.getvalue()
