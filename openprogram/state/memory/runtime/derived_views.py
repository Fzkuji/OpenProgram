"""Deterministic views derived from authoritative Topic memory units."""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..markdown import EvidenceAnnotation, MemoryUnit, is_valid_temporal_value
from ..markdown.parser import read_topic_text


@dataclass(frozen=True)
class DerivedViews:
    structure_map: str
    creation_order: dict[str, int]


@dataclass(frozen=True)
class CoreBlock:
    """What the always-on block came to, and what did not fit in it."""

    tokens: int
    dropped: tuple[str, ...]


def _relative(target: PurePosixPath, source_dir: PurePosixPath) -> str:
    return os.path.relpath(str(target), str(source_dir)).replace(os.sep, "/")


def _structure_map(units: list[MemoryUnit]) -> str:
    rows: dict[str, list[tuple[str, ...]]] = {}
    for unit in units:
        if unit.headings not in rows.setdefault(unit.topic_path, []):
            rows[unit.topic_path].append(unit.headings)
    lines = []
    for path in sorted(rows):
        lines.append(f"topics/{path}")
        seen = set()
        for headings in rows[path]:
            for level, heading in enumerate(headings, 1):
                key = (level, heading)
                if key not in seen:
                    lines.append(f"  {'#' * level} {heading}")
                    seen.add(key)
    return "\n".join(lines)


CORE_TOPIC = "core.md"

# A Markdown link target, with its fragment left out of the match.
_LINK_TARGET = re.compile(r"(?<=\]\()(?P<path>[^)\s#]+)(?=[)#])")
_BLOCK_SUFFIX = re.compile(r"\s\^([A-Za-z0-9-]+)\s*$")
_DEFINITION = re.compile(r"^\[\^[A-Za-z0-9_-]+\]:")


def _move_links(text: str, *, source_dir: str, target_dir: str) -> str:
    """Rewrite relative link targets as a file moves between directories.

    ``topics/core.md`` links other Topics relative to ``topics/``; the same
    text rendered at the workspace root has to say ``topics/…`` or the link
    points nowhere. Chat citations are absolute and stay as they are.
    """
    def replace(match: re.Match[str]) -> str:
        path = match.group("path")
        if path.startswith(("http://", "https://", "mailto:", "/")):
            return path
        moved = os.path.relpath(
            os.path.normpath(os.path.join(source_dir, path)), target_dir
        )
        return moved.replace(os.sep, "/")

    return _LINK_TARGET.sub(replace, text)


def _core_chunks(text: str) -> list[tuple[str, str | None]]:
    """The file as renderable chunks, each with its block ID if it has one.

    A footnote definition belongs to the paragraph above it: dropping the
    paragraph and keeping its definition would leave the block citing
    nothing. Blank-line separation is what the Topic format already uses
    to separate paragraphs.
    """
    chunks: list[tuple[str, str | None]] = []
    for raw in re.split(r"\n\s*\n", text):
        block = raw.strip("\n")
        if not block.strip():
            continue
        if chunks and _DEFINITION.match(block.lstrip()):
            previous, block_id = chunks[-1]
            chunks[-1] = (f"{previous}\n\n{block}", block_id)
            continue
        found = _BLOCK_SUFFIX.search(block)
        chunks.append((block, found.group(1) if found else None))
    return chunks


def _is_heading_chunk(chunk: str) -> bool:
    return all(line.startswith("#") for line in chunk.splitlines() if line.strip())


def _select_chunks_by_usage(
    measured: list[tuple[str, str | None, int]],
    budget_tokens: int,
    usage_scores: dict[str, float],
) -> tuple[list[tuple[str, int]], list[str], int]:
    """Select overflow ``core.md`` chunks prioritizing higher recall/citation utility.

    Preserves each kept paragraph's parent heading chain and renders selected
    chunks back in original file order for prompt-cache stability.
    """
    heading_level_re = re.compile(r"^(#{1,6})\s")
    active_headings: list[tuple[int, int]] = []  # (level, chunk_index)
    parent_headings: dict[int, tuple[int, ...]] = {}
    block_indices: list[int] = []
    for index, (chunk, block_id, _size) in enumerate(measured):
        if _is_heading_chunk(chunk):
            first_line = next((line for line in chunk.splitlines() if line.strip()), "")
            match = heading_level_re.match(first_line)
            level = len(match.group(1)) if match else 1
            active_headings = [
                (lvl, idx) for lvl, idx in active_headings if lvl < level
            ]
            active_headings.append((level, index))
        else:
            parent_headings[index] = tuple(idx for _lvl, idx in active_headings)
            block_indices.append(index)

    ranked_blocks = sorted(
        block_indices,
        key=lambda idx: (
            -float(usage_scores.get(measured[idx][1] or "", 0.0)),
            idx,
        ),
    )
    selected: set[int] = set()
    tokens = 0
    for idx in ranked_blocks:
        needed = [h for h in parent_headings.get(idx, ()) if h not in selected] + [idx]
        added_tokens = sum(measured[item][2] for item in needed)
        if tokens + added_tokens > budget_tokens:
            continue
        selected.update(needed)
        tokens += added_tokens

    kept = [
        (measured[idx][0], measured[idx][2])
        for idx in sorted(selected)
    ]
    dropped = [
        measured[idx][1]
        for idx in block_indices
        if idx not in selected and measured[idx][1]
    ]
    return kept, dropped, tokens


def render_core_block(
    memory_dir: Path,
    *,
    budget_tokens: int,
    usage_scores: dict[str, float] | None = None,
) -> CoreBlock:
    """Rebuild the core section of ``MEMORY.md`` from ``topics/core.md``
    under a token budget.

    The budget is a rendering limit, not a gate. When everything fits,
    paragraphs render in file order. When ``topics/core.md`` exceeds the
    budget and recall/citation usage scores exist for its blocks, higher-utility
    blocks are prioritized into the budget (rendered in original file order) so
    actively useful facts stay promoted while stale overflow blocks drop first
    (remaining indexed and searchable in ``topics/core.md``). Without usage
    scores, paragraphs go in in file order until the next one does not fit.
    What is left out is reported through ``dropped``.
    """
    from openprogram.state.tokenizer import o200k

    memory_dir = Path(memory_dir)
    master = memory_dir / "topics" / CORE_TOPIC
    if not master.is_file():
        # Nothing to render from, and no licence to replace whatever the
        # workspace already has at the root.
        return CoreBlock(0, ())
    chunks = _core_chunks(
        _move_links(
            read_topic_text(master),
            source_dir="topics", target_dir=".",
        )
    )
    encoding = o200k()
    measured = [
        (chunk, block_id, len(encoding.encode(chunk, disallowed_special=())))
        for chunk, block_id in chunks
    ]
    total_tokens = sum(size for _chunk, _bid, size in measured)
    resolved_scores: dict[str, float] = {}
    if total_tokens > budget_tokens:
        if usage_scores is not None:
            resolved_scores = usage_scores
        else:
            try:
                from . import recall_usage

                resolved_scores = recall_usage.block_utilities(memory_dir)
            except Exception:  # noqa: BLE001
                resolved_scores = {}

    has_core_usage = bool(
        resolved_scores
        and any(
            resolved_scores.get(block_id, 0.0) > 0.0
            for _chunk, block_id, _size in measured
            if block_id
        )
    )
    if total_tokens > budget_tokens and has_core_usage:
        kept, dropped, tokens = _select_chunks_by_usage(
            measured, budget_tokens, resolved_scores,
        )
    else:
        kept = []
        dropped = []
        tokens = 0
        for index, (chunk, _block_id, size) in enumerate(measured):
            if tokens + size > budget_tokens:
                dropped.extend(
                    value for _chunk, value, _sz in measured[index:] if value
                )
                break
            kept.append((chunk, size))
            tokens += size
        # A heading the budget cut off from everything under it heads nothing.
        while kept and _is_heading_chunk(kept[-1][0]):
            tokens -= kept.pop()[1]
    from . import memory_guide

    text = "\n\n".join(chunk for chunk, _size in kept).strip()
    body = "\n".join(
        line for line in text.splitlines() if not line.startswith("# ")).strip()
    # The core lives in MEMORY.md; a root core.md is the old place for it.
    memory_guide.write_core(memory_dir, text if body else "")
    (memory_dir / CORE_TOPIC).unlink(missing_ok=True)
    return CoreBlock(tokens, tuple(dropped))


def rebuild_derived_views(
    memory_dir: Path,
    units: list[MemoryUnit],
    *,
    recent_limit: int = 50,
    creation_order: dict[str, int] | None = None,
    first_seen: dict[str, str] | None = None,
) -> DerivedViews:
    """Replace Timeline and Recent from Topic units and stable creation order.

    Relations hold only paragraphs with an ``^id`` of memory's own; Recent
    and Timeline hold every paragraph. A paragraph that cites nothing has
    no event date, so Timeline files it under ``first_seen`` (the day
    memory first read it) and says so: "recorded", not "happened".
    """
    if recent_limit < 0:
        raise ValueError("recent_limit must be non-negative")
    memory_dir = Path(memory_dir)
    timeline = memory_dir / "timeline"
    if timeline.exists():
        shutil.rmtree(timeline)
    timeline.mkdir(parents=True)

    order = dict(creation_order or {})
    if creation_order is None:
        order.update({unit.memory_id: unit.created_order for unit in units})
    next_order = max(order.values(), default=-1) + 1
    for unit in units:
        if unit.memory_id not in order:
            order[unit.memory_id] = next_order
            next_order += 1

    unit_ids = {unit.memory_id for unit in units}
    outbound = {
        unit.memory_id: sorted(set(unit.relation_targets)) for unit in units
        if not unit.derived_id and not unit.outside
    }
    backlinks: dict[str, list[str]] = {}
    for source, targets in outbound.items():
        missing = set(targets) - unit_ids
        if missing:
            raise ValueError(f"dangling block link: {sorted(missing)[0]}")
        for target in targets:
            backlinks.setdefault(target, []).append(source)
    (memory_dir / "relations.json").write_text(
        json.dumps(
            {
                "backlinks": {
                    target: sorted(sources)
                    for target, sources in sorted(backlinks.items())
                },
                "outbound": dict(sorted(outbound.items())),
            },
            ensure_ascii=False,
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )

    grouped: dict[str, list[tuple[MemoryUnit, EvidenceAnnotation | None]]] = {}
    for unit in units:
        dated = [
            row for row in unit.evidence
            if row.when is not None and is_valid_temporal_value(row.when)
        ]
        if dated:
            for annotation in dated:
                grouped.setdefault(annotation.when, []).append((unit, annotation))
        elif unit.when is not None and is_valid_temporal_value(unit.when):
            grouped.setdefault(unit.when, []).append((unit, None))
        elif not unit.source_refs and (first_seen or {}).get(unit.memory_id):
            grouped.setdefault(first_seen[unit.memory_id], []).append((unit, None))
    for when, rows in grouped.items():
        path = timeline / Path(*when.split("-"))
        path = path.with_suffix(".md")
        path.parent.mkdir(parents=True, exist_ok=True)
        timeline_relative = PurePosixPath("timeline") / path.relative_to(timeline).as_posix()
        blocks = [f"# {when}"]
        for unit, annotation in sorted(
            rows,
            key=lambda item: (
                ((item[1].source_refs if item[1] else item[0].source_refs)
                 or ("",))[0],
                item[0].memory_id,
            ),
        ):
            topic_target = PurePosixPath("topics") / unit.topic_path
            topic_link = _relative(topic_target, timeline_relative.parent)
            source_links = []
            refs = annotation.source_refs if annotation else unit.source_refs
            links = annotation.source_links if annotation else unit.source_links
            labels = (
                annotation.source_labels if annotation else unit.source_labels
            )
            if len(labels) != len(refs):
                labels = refs
            # Chat citations are absolute, so they read the same from here.
            source_links.extend(
                f"[{label}]({link})" for label, link in zip(labels, links)
            )
            if unit.derived_id:
                # A derived ID is no anchor: the link names the file.
                target = f"[Topic]({topic_link})"
            else:
                fragment = (
                    unit.memory_id
                    if unit.memory_id.startswith("mem_")
                    else f"^{unit.memory_id}"
                )
                target = f"[Topic]({topic_link}#{fragment})"
            if not refs:
                # No event date stands behind it: the day memory recorded it.
                blocks.extend(["", f"{unit.content} (recorded {when}) {target}"])
                continue
            blocks.extend([
                "",
                f"{annotation.quote if annotation else unit.content} "
                f"{target} " + " ".join(source_links),
            ])
        path.write_text("\n".join(blocks).rstrip() + "\n", encoding="utf-8")

    recent_units = sorted(units, key=lambda unit: order[unit.memory_id])
    recent_units = recent_units[-recent_limit:] if recent_limit else []
    recent = memory_dir / "recent_events.jsonl"
    recent.write_text("".join(json.dumps({
        "memory_id": unit.memory_id,
        "when": unit.when,
        "whens": list(dict.fromkeys(
            annotation.when
            for annotation in unit.evidence
            if annotation.when is not None
        )),
        "content": unit.content,
        "refs": list(unit.source_refs),
        "source_refs": list(unit.source_refs),
        "topic_path": f"topics/{unit.topic_path}",
        "headings": list(unit.headings),
        "created_order": order[unit.memory_id],
    }, ensure_ascii=False) + "\n" for unit in recent_units), encoding="utf-8")
    return DerivedViews(_structure_map(units), order)
