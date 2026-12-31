"""Workspace structure rendering and BM25-prioritized paragraph previews.

Extracted from ``management/workspace.py`` so transaction staging stays focused
on transactional invariants while prompt-facing workspace listings live here.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..markdown.parser import read_topic_text
from ..runtime import memory_guide
from ..workspace_layout import is_internal_path

#: A Topic file past this size holds several subjects and is split into
#: a directory of them; the structure listing says so beside the file.
TOPIC_SPLIT_BYTES = 16_000

#: Workspace folders the Runtime writes from Topics, listed as one line.
DERIVED_DIRS = frozenset({"timeline"})

#: How many characters of paragraph previews the structure carries.
PREVIEW_BUDGET = 16_000


def _topic_size_note(relative: Path, text: str) -> str:
    """`` (12 KB)`` beside a Topic path, with the split instruction past the limit."""
    size = len(text.encode("utf-8"))
    note = f"  ({max(1, round(size / 1000))} KB"
    if size > TOPIC_SPLIT_BYTES and relative.name != "core.md":
        target = relative.with_suffix("").as_posix() + "/"
        note += f" — over {TOPIC_SPLIT_BYTES // 1000} KB: split into {target}"
    return note + ")"


def _paragraph_lines(text: str) -> list[str]:
    """A Topic file's block IDs, each with its heading and opening words."""
    lines = []
    heading = ""
    for line in text.splitlines():
        if line.startswith("#"):
            heading = line.strip()
            continue
        block = re.search(r"\s\^([A-Za-z0-9-]+)\s*$", line)
        if not block:
            continue
        summary = re.sub(r"\[\^[^]]+\]", "", line[: block.start()])
        summary = " ".join(summary.split())
        if len(summary) > 90:
            summary = summary[:87] + "..."
        lines.append(
            f"    ^{block.group(1)}"
            + (f"  [{heading.lstrip('# ')}]" if heading else "")
            + f"  {summary}"
        )
        heading = ""
    return lines


def _previewed(
    files: list[tuple[str, str, str]],
    focus: str,
    *,
    preview_budget: int | None = None,
) -> set[str]:
    """The files whose paragraphs fit ``preview_budget`` (defaults to
    :data:`PREVIEW_BUDGET`): all of them when they fit, else the files
    ``focus`` names by path (an organize pass's own files), then the ones
    it ranks first by BM25 (none without a focus)."""
    budget = PREVIEW_BUDGET if preview_budget is None else preview_budget
    sizes = {
        key: sum(len(line) + 1 for line in _paragraph_lines(text))
        for key, _, text in files
    }
    if sum(sizes.values()) <= budget:
        return set(sizes)
    if not focus.strip():
        return set()
    from ..retrieval.bm25 import bm25plus_scores, tokenize

    query = tokenize(focus)
    corpus = [tokenize(key + " " + text) for key, _, text in files]
    if not query or not any(corpus):
        return set()
    scores = bm25plus_scores(corpus, query)
    # BM25+ scores every file above zero; only a file sharing a word with
    # the conversation is about it.
    words = set(query)
    named = [i for i, (key, _, _) in enumerate(files) if key in focus]
    order = named + sorted(
        (i for i in range(len(files)) if i not in named and words & set(corpus[i])),
        key=lambda i: -scores[i],
    )
    shown: set[str] = set()
    used = 0
    for index in order:
        key = files[index][0]
        if used + sizes[key] > budget:
            continue
        shown.add(key)
        used += sizes[key]
    return shown


def render_structure(
    workspace: Any,
    focus: str = "",
    *,
    preview_budget: int | None = None,
) -> str:
    """List the workspace, with the paragraphs of the files ``focus`` is about.

    A bare path list tells the writer nothing about what a file already
    holds, so it reads every file before editing any of them; listing
    every paragraph of every file costs as much as the memory is large,
    and the writer pays it again on each of its steps. So every Topic
    file is listed with its size, and only the files most like
    ``focus`` (the conversation being written) show their headings and
    block IDs, up to :data:`PREVIEW_BUDGET` characters. The rest are a
    Read or Grep away. The Runtime's derived files (the timeline) are
    one line: the writer never edits them.
    """
    lines = []
    topics = workspace.stage_dir / "topics"
    derived: dict[str, int] = {}
    files: list[tuple[str, str, str]] = []
    for path in sorted(workspace.stage_dir.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(workspace.stage_dir)
        if is_internal_path(relative):
            continue
        if relative.as_posix() == memory_guide.GUIDE_FILE:
            # The map's budget, where the agents keeping it look.
            map_text, _core = memory_guide.split(
                read_topic_text(path, lossy=True)
            )
            lines.append(
                relative.as_posix()
                + memory_guide.map_size_note(
                    workspace.memory_dir, len(map_text.encode("utf-8"))
                )
            )
            continue
        if relative.parts[0] in DERIVED_DIRS and len(relative.parts) > 1:
            derived[relative.parts[0]] = derived.get(relative.parts[0], 0) + 1
            continue
        if path.suffix != ".md" or topics not in path.parents:
            lines.append(relative.as_posix())
            continue
        text = read_topic_text(path, lossy=True)
        if workspace.is_outside(path.relative_to(topics).as_posix()):
            # Read it for what it says; it is not ours to change.
            lines.append(
                relative.as_posix()
                + "  (written outside OpenProgram: read-only. Read and mention "
                "it, but do not edit or delete it, and do not link to its "
                "paragraphs; the Move tool may file it into the folder it "
                "belongs in)"
            )
            continue
        files.append(
            (
                relative.as_posix(),
                relative.as_posix() + _topic_size_note(relative, text),
                text,
            )
        )
    for name, count in sorted(derived.items()):
        lines.append(
            f"{name}/  ({count} files the Runtime derives from Topics; never edit)"
        )
    shown = _previewed(files, focus, preview_budget=preview_budget)
    hidden = 0
    for key, label, text in files:
        lines.append(label)
        if key in shown:
            lines.extend(_paragraph_lines(text))
        else:
            hidden += 1
    if hidden and shown:
        lines.append("")
        lines.append(
            f"Paragraphs are listed for the {len(shown)} Topic files closest to "
            f"this conversation; Read or Grep the other {hidden} before you "
            "edit or link to them."
        )
    from . import filing

    misfiled = filing.problems(topics, set(getattr(workspace, "outside", ())))
    if misfiled:
        lines.append("")
        lines.append("Filing problems (fix each with the Move tool):")
        lines.extend(f"- {line}" for line in misfiled)
    return "\n".join(lines) or "(empty workspace)"


__all__ = [
    "DERIVED_DIRS",
    "PREVIEW_BUDGET",
    "TOPIC_SPLIT_BYTES",
    "_paragraph_lines",
    "_previewed",
    "_topic_size_note",
    "render_structure",
]
