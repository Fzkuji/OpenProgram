"""Minimal research workflow (search, outline, citation check) on OpenProgram App."""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Literal

from openprogram import Agent, Context, JsonSchemaOutput, check_cancelled
from openprogram.interfaces.sdk import App

DEFAULT_CORPUS_PATH = Path(__file__).with_name("sample_corpus.json")
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}
_BRACKET_CIT_RE = re.compile(r"\[([^\]\n]+)\](?!\()")
_CIT_ID_RE = re.compile(r"^[A-Za-z0-9_.:/-]+$")

OUTLINE_SCHEMA = JsonSchemaOutput(
    name="survey_outline",
    schema={
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "thesis": {"type": "string"},
            "sections": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "heading": {"type": "string"},
                        "summary": {"type": "string"},
                        "citations": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": ["heading", "summary", "citations"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["title", "thesis", "sections"],
        "additionalProperties": False,
    },
)

CLAIM_CHECK_SCHEMA = JsonSchemaOutput(
    name="citation_claim_check",
    schema={
        "type": "object",
        "properties": {
            "supported_claims": {
                "type": "array",
                "items": {"type": "string"},
            },
            "unsupported_claims": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "claim": {"type": "string"},
                        "cited_id": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["claim", "cited_id", "reason"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["supported_claims", "unsupported_claims"],
        "additionalProperties": False,
    },
)

outline_agent = Agent(
    instructions=(
        "You are a careful research survey planner. Organize the provided papers "
        "into a clear, concise literature survey outline and cite only paper IDs "
        "that appear in the provided context."
    ),
    tools=[],
)

claim_verifier = Agent(
    instructions=(
        "You are a strict scientific fact-checker. Compare every cited claim in "
        "the draft against the provided paper abstracts and flag claims that are "
        "contradicted or unsupported by the cited abstract."
    ),
    tools=[],
)

app = App(
    "auto_research_lite",
    description="Search literature, build survey outlines, and verify citations.",
)


def _load_papers(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise FileNotFoundError(f"Papers file not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("papers")
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError(f"Expected a JSON list or {{'papers': [...]}} in {path}")
    if not isinstance(items, list):
        raise ValueError(f"'papers' must be a list in {path}")
    papers: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not item.get("id") or not item.get("title"):
            raise ValueError(f"Invalid paper entry at index {index} in {path}")
        papers.append(item)
    return papers


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _search_local(query: str, max_results: int, corpus_path: Path) -> list[dict[str, Any]]:
    check_cancelled()
    papers = _load_papers(corpus_path)
    tokens = _tokenize(query)
    if not tokens:
        raise ValueError("query must contain at least one alphanumeric token")
    query_lower = query.strip().lower()

    scored: list[tuple[int, int, str, dict[str, Any]]] = []
    for paper in papers:
        check_cancelled()
        title = str(paper.get("title", "")).lower()
        abstract = str(paper.get("abstract", "")).lower()
        authors = " ".join(str(a) for a in (paper.get("authors") or [])).lower()
        paper_id = str(paper.get("id", "")).lower()
        title_words = set(_tokenize(title))
        body_words = set(_tokenize(f"{abstract} {authors} {paper_id}"))

        score = 0
        if query_lower in title:
            score += 5
        if query_lower in abstract:
            score += 2
        for tok in tokens:
            if tok in title_words or tok in title:
                score += 3
            if tok in body_words or tok in abstract or tok in paper_id:
                score += 1

        if score > 0:
            year = paper.get("year")
            year_int = year if isinstance(year, int) else 0
            scored.append((score, year_int, str(paper.get("id", "")), paper))

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [item[3] for item in scored[:max_results]]


def _parse_arxiv_atom(xml_text: str) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid arXiv Atom XML: {exc}") from exc

    papers: list[dict[str, Any]] = []
    for entry in root.findall("atom:entry", _ATOM_NS):
        check_cancelled()
        raw_id = (entry.findtext("atom:id", default="", namespaces=_ATOM_NS) or "").strip()
        if not raw_id:
            continue
        paper_id = raw_id.rsplit("/abs/", 1)[-1].strip() if "/abs/" in raw_id else raw_id.rsplit("/", 1)[-1].strip()
        title = " ".join((entry.findtext("atom:title", default="", namespaces=_ATOM_NS) or "").split())
        abstract = " ".join((entry.findtext("atom:summary", default="", namespaces=_ATOM_NS) or "").split())
        authors = [
            " ".join((author.findtext("atom:name", default="", namespaces=_ATOM_NS) or "").split())
            for author in entry.findall("atom:author", _ATOM_NS)
        ]
        authors = [a for a in authors if a]
        published = (entry.findtext("atom:published", default="", namespaces=_ATOM_NS) or "").strip()
        year = int(published[:4]) if len(published) >= 4 and published[:4].isdigit() else None

        alt_url = raw_id
        for link in entry.findall("atom:link", _ATOM_NS):
            if link.attrib.get("rel") == "alternate" and link.attrib.get("href"):
                alt_url = link.attrib["href"]
                break

        papers.append(
            {
                "id": paper_id,
                "title": title,
                "authors": authors,
                "year": year,
                "abstract": abstract,
                "url": alt_url,
            }
        )
    return papers


def _search_arxiv(query: str, max_results: int, *, timeout_s: float = 15.0) -> list[dict[str, Any]]:
    check_cancelled()
    encoded = urllib.parse.quote(query.strip())
    url = (
        "https://export.arxiv.org/api/query"
        f"?search_query=all:{encoded}&start=0&max_results={max_results}"
    )
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "auto-research-lite/0.1 (OpenProgram SDK example)"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as response:
        xml_bytes = response.read()
    check_cancelled()
    return _parse_arxiv_atom(xml_bytes.decode("utf-8"))[:max_results]


def _render_outline_markdown(
    topic: str,
    outline: dict[str, Any],
    papers_by_id: dict[str, dict[str, Any]],
) -> str:
    lines = [
        f"# {outline['title']}",
        "",
        f"Topic: {topic}",
        "",
        "## Thesis",
        "",
        outline["thesis"],
        "",
    ]
    cited_order: list[str] = []
    seen_cited: set[str] = set()
    for index, section in enumerate(outline.get("sections") or [], start=1):
        citations = [str(c) for c in (section.get("citations") or [])]
        for cid in citations:
            if cid not in seen_cited:
                seen_cited.add(cid)
                cited_order.append(cid)
        cite_str = ", ".join(f"[{cid}]" for cid in citations) if citations else "(none)"
        lines.extend(
            [
                f"## {index}. {section['heading']}",
                "",
                section["summary"],
                "",
                f"Citations: {cite_str}",
                "",
            ]
        )
    if cited_order:
        lines.extend(["## References", ""])
        for cid in cited_order:
            paper = papers_by_id.get(cid)
            if paper is not None:
                year = paper.get("year")
                suffix = f" ({year})" if year else ""
                lines.append(f"- `{cid}`: {paper['title']}{suffix}")
            else:
                lines.append(f"- `{cid}`: (unverified)")
        lines.append("")
    return "\n".join(lines)


def _extract_citations_from_markdown(text: str) -> list[str]:
    cited: list[str] = []
    seen: set[str] = set()
    for match in _BRACKET_CIT_RE.finditer(text):
        group = match.group(1)
        for part in re.split(r"[,;]", group):
            token = part.strip()
            if token.startswith("@"):
                token = token[1:].strip()
            elif token.lower().startswith("cite:"):
                token = token[5:].strip()
            if token and _CIT_ID_RE.fullmatch(token) and token not in seen:
                seen.add(token)
                cited.append(token)
    return cited


def _extract_citations_from_json(data: Any) -> list[str]:
    if not isinstance(data, dict):
        raise ValueError("JSON draft must be an object with 'sections' or 'citations'")
    cited: list[str] = []
    seen: set[str] = set()

    def _collect(values: Any) -> None:
        if not isinstance(values, list):
            return
        for item in values:
            cid = str(item).strip()
            if cid and cid not in seen:
                seen.add(cid)
                cited.append(cid)

    _collect(data.get("citations"))
    for section in data.get("sections") or []:
        if isinstance(section, dict):
            _collect(section.get("citations"))
    return cited


@app.command
def search_papers(
    query: str,
    max_results: int = 5,
    source: Literal["local", "arxiv"] = "arxiv",
    corpus_path: str | None = None,
    save_to: str | None = None,
) -> dict[str, Any]:
    """Search academic papers from a local JSON corpus or the arXiv Atom API.

    Args:
        query: Search keywords or topic phrase.
        max_results: Maximum number of matching papers to return.
        source: Paper source backend, either 'local' or 'arxiv'.
        corpus_path: Optional JSON corpus path when source is 'local'.
        save_to: Optional path to save the search results JSON file.
    """
    check_cancelled()
    if not query or not query.strip():
        raise ValueError("query must be a non-empty string")
    if max_results < 1:
        raise ValueError("max_results must be >= 1")

    if source == "local":
        resolved = Path(corpus_path) if corpus_path else DEFAULT_CORPUS_PATH
        papers = _search_local(query, max_results, resolved)
    elif source == "arxiv":
        papers = _search_arxiv(query, max_results)
    else:
        raise ValueError(f"Unsupported source {source!r}; expected 'local' or 'arxiv'")

    payload: dict[str, Any] = {
        "query": query.strip(),
        "source": source,
        "count": len(papers),
        "papers": papers,
    }
    if save_to is not None:
        out_path = Path(save_to)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        payload["saved_to"] = str(out_path)
    return payload


@app.command
def build_outline(
    topic: str,
    papers_path: str,
    max_sections: int = 5,
    save_to: str | None = None,
) -> dict[str, Any]:
    """Build a structured literature survey outline from searched papers.

    Args:
        topic: Research survey topic or question.
        papers_path: Path to the JSON file produced by search_papers or a paper corpus.
        max_sections: Maximum number of outline sections to generate.
        save_to: Optional path to save the generated Markdown and JSON outline draft.
    """
    check_cancelled()
    if not topic or not topic.strip():
        raise ValueError("topic must be a non-empty string")
    if max_sections < 1:
        raise ValueError("max_sections must be >= 1")

    papers = _load_papers(Path(papers_path))
    if not papers:
        raise ValueError(f"No papers found in {papers_path}")
    check_cancelled()

    papers_by_id = {str(p["id"]): p for p in papers}
    ctx = Context({"topic": topic.strip(), "max_sections": max_sections, "papers": papers})
    outline = outline_agent(
        f"Draft a structured literature survey outline on '{topic.strip()}' with at most "
        f"{max_sections} sections. Cite only paper IDs present in the papers context.",
        context=ctx,
        response_format=OUTLINE_SCHEMA,
    )
    check_cancelled()

    markdown = _render_outline_markdown(topic.strip(), outline, papers_by_id)
    result: dict[str, Any] = {
        "topic": topic.strip(),
        "title": outline["title"],
        "thesis": outline["thesis"],
        "sections": outline["sections"],
        "markdown": markdown,
    }

    if save_to is not None:
        requested = Path(save_to)
        requested.parent.mkdir(parents=True, exist_ok=True)
        if requested.suffix.lower() == ".json":
            json_path = requested
            md_path = requested.with_suffix(".md")
        else:
            md_path = requested
            json_path = requested.with_suffix(".json")

        json_payload = {
            "topic": result["topic"],
            "title": result["title"],
            "thesis": result["thesis"],
            "sections": result["sections"],
        }
        json_path.write_text(
            json.dumps(json_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        md_path.write_text(markdown, encoding="utf-8")
        result["saved_markdown"] = str(md_path)
        result["saved_json"] = str(json_path)

    return result


@app.command
def check_citations(
    draft_path: str,
    papers_path: str,
    verify_claims: bool = False,
) -> dict[str, Any]:
    """Check draft citations against a paper corpus and optionally verify claims.

    Args:
        draft_path: Path to a Markdown (.md) or JSON (.json) draft outline.
        papers_path: Path to the JSON paper corpus or search_papers output.
        verify_claims: Also ask an Agent to verify claims against paper abstracts.
    """
    check_cancelled()
    draft_file = Path(draft_path)
    if not draft_file.is_file():
        raise FileNotFoundError(f"Draft file not found: {draft_file}")

    papers = _load_papers(Path(papers_path))
    known_ids = [str(p["id"]) for p in papers]
    known_set = set(known_ids)

    raw_text = draft_file.read_text(encoding="utf-8")
    if draft_file.suffix.lower() == ".json":
        draft_data = json.loads(raw_text)
        cited_ids = _extract_citations_from_json(draft_data)
    else:
        cited_ids = _extract_citations_from_markdown(raw_text)

    cited_set = set(cited_ids)
    valid_citations = [cid for cid in cited_ids if cid in known_set]
    missing_citations = [cid for cid in cited_ids if cid not in known_set]
    uncited_papers = [pid for pid in known_ids if pid not in cited_set]
    passed = len(missing_citations) == 0 and len(valid_citations) > 0

    result: dict[str, Any] = {
        "draft_path": str(draft_file),
        "papers_path": str(papers_path),
        "cited_ids": cited_ids,
        "valid_citations": valid_citations,
        "missing_citations": missing_citations,
        "uncited_papers": uncited_papers,
        "passed": passed,
    }

    if verify_claims:
        check_cancelled()
        verification = claim_verifier(
            "Verify every claim with a citation in the draft against the paper abstracts.",
            context=Context({"draft": raw_text, "papers": papers}),
            response_format=CLAIM_CHECK_SCHEMA,
        )
        result["claim_verification"] = verification
        result["passed"] = passed and len(verification.get("unsupported_claims") or []) == 0

    return result


if __name__ == "__main__":
    app.run()
