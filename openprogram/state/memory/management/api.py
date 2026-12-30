"""Public writing and maintenance operations."""

import json
import re
from pathlib import Path
from typing import Any

from .config import MemoryConfig, load_memory_config
from .agent import (
    _record_trajectory, _run_agent, model_name, render_conversation, usage_label,
)
from ..markdown.parser import read_topic_text
from ..prompts import (
    EXTRACT_MEMORY,
    EXTRACT_SYSTEM,
    EXTRACTED_FACTS,
    ORGANIZE_MEMORY,
    REGROUP_MEMORY,
    WRITE_MEMORY,
)


def _render_sessions(sessions: list[dict[str, Any]]) -> str:
    return "\n\n".join(
        f"## Observed {session['observation_date']}\n\n"
        f"{render_conversation(session['turns'], session['refs'])}"
        for session in sessions
    )


def render_writer_task(
    sessions: list[dict[str, Any]],
    *,
    memory_dir: str | Path | None = None,
    facts: list[dict[str, Any]] | None = None,
) -> str:
    """Render one writer batch.

    A batch is however much source text fits the input budget. Each part
    carries its own observation date, because relative expressions like
    "yesterday" resolve against the date of the text they appear in.
    ``facts`` is what the extraction pass found (:func:`extract_facts`);
    the writer gets them ahead of the conversation they came from.
    """
    found = EXTRACTED_FACTS.format(facts=_render_facts(facts)) if facts else ""
    return WRITE_MEMORY.format(sessions=found + _render_sessions(sessions))


def _render_facts(facts: list[dict[str, Any]]) -> str:
    lines = []
    for fact in facts:
        refs = ", ".join(fact.get("refs") or [])
        lines.append(f"- {fact['fact']}" + (f" (refs: {refs})" if refs else ""))
    return "\n".join(lines)


_FENCE = re.compile(r"```[a-zA-Z]*\s*(.*?)```", re.DOTALL)


def parse_facts(text: str) -> list[dict[str, Any]] | None:
    """The facts an extraction reply lists: ``[]`` for none, None when the
    reply cannot be read.

    A weak model wraps its JSON in a code fence or a sentence, answers
    with a bare list, or names the field differently; all of that is
    read. What still makes no sense is None, and the write goes on
    without the extraction rather than losing the batch.
    """
    text = (text or "").strip()
    candidates = [text, *_FENCE.findall(text)]
    for opening, closing in ("{}", "[]"):
        start, end = text.find(opening), text.rfind(closing)
        if 0 <= start < end:
            candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        facts = _facts_of(value)
        if facts is not None:
            return facts
    return None


def _facts_of(value: Any) -> list[dict[str, Any]] | None:
    if isinstance(value, dict):
        value = next(
            (value[key] for key in ("facts", "memories", "items") if key in value),
            None,
        )
    if not isinstance(value, list):
        return None
    facts = []
    for item in value:
        if isinstance(item, str):
            item = {"fact": item}
        if not isinstance(item, dict):
            continue
        text = next((
            item[key] for key in ("fact", "text", "content", "memory")
            if isinstance(item.get(key), str) and item[key].strip()
        ), None)
        if text is None:
            continue
        refs = item.get("refs") or item.get("sources") or []
        if isinstance(refs, str):
            refs = [refs]
        facts.append({
            "fact": " ".join(text.split()),
            "refs": [str(ref) for ref in refs if isinstance(ref, (str, int))],
        })
    # A list of things none of which is a fact is a misread reply, not a
    # reading that found nothing.
    if value and not facts:
        return None
    return facts


def extract_facts(
    memory_dir: str | Path,
    *,
    agent: Any,
    sessions: list[dict[str, Any]],
    config: MemoryConfig | None = None,
) -> list[dict[str, Any]] | None:
    """Phase one of a write: the facts worth keeping in a batch.

    One model call with no tools and no workspace, so a batch that holds
    nothing worth keeping costs a short prompt instead of the writer's.
    ``[]`` means nothing is worth keeping; None means the reply could not
    be read, and the write runs as if this had not.
    """
    config = config or load_memory_config()
    prompt = EXTRACT_MEMORY.format(sessions=_render_sessions(sessions))
    model = model_name(agent)
    try:
        with usage_label("extract"):
            result = agent.run(
                prompt=prompt,
                system_prompt=EXTRACT_SYSTEM,
                cwd=memory_dir,
                tools=[],
                max_turns=1,
                max_budget_usd=config.max_budget_usd,
            )
    except BaseException as exc:
        # A model that cannot answer this call cannot answer the write's
        # either: the failure is the write's, classified and retried as
        # one, and the batch stays unmarked.
        _record_trajectory(memory_dir, "extract", EXTRACT_SYSTEM, prompt,
                           error=exc, model=model)
        raise
    _record_trajectory(memory_dir, "extract", EXTRACT_SYSTEM, prompt, result,
                       model=model)
    return parse_facts(getattr(result, "text", "") or getattr(result, "reply", ""))


def organize_topics(
    memory_dir: str | Path,
    *,
    agent: Any,
    touched: set[str] | None = None,
    usage_logger: Any | None = None,
    config: MemoryConfig | None = None,
) -> list[dict[str, Any]]:
    """Reorganize Topic files. ``touched`` limits the pass to those files.

    Passing None organizes every Topic file, which is the end-of-build pass.

    Files written outside OpenProgram are left off the list: the organizer
    reads them but never rewrites them (see ``ownership``).
    """
    from . import ownership

    config = config or load_memory_config()
    root = Path(memory_dir) / "topics"
    outside = {
        f"topics/{relative}" for relative in ownership.outside_paths(Path(memory_dir))
    }
    if touched is None:
        paths = sorted(
            path.relative_to(memory_dir).as_posix()
            for path in root.rglob("*.md")
        )
    else:
        paths = sorted({
            Path(path).as_posix()
            for path in touched
            if Path(path).as_posix().startswith("topics/")
        })
    paths = [
        path for path in paths
        if not ownership.contains(outside, path)
    ]
    if not paths:
        return []
    # A scoped pass lists the paragraphs of its own files, so the agent
    # edits them without Reading each one first. The whole-workspace pass
    # has no subject to rank by.
    focus = "" if touched is None else _scope_text(Path(memory_dir), paths)
    task = ORGANIZE_MEMORY.format(topic_paths="\n".join(paths))
    try:
        from ..runtime.recall_usage import format_usage_guidance

        usage_guidance = format_usage_guidance(Path(memory_dir), paths)
    except Exception:  # noqa: BLE001 - organize proceeds without usage hints
        usage_guidance = ""
    if usage_guidance:
        task = f"{task}\n\n{usage_guidance}"
    return _run_agent(
        memory_dir,
        agent=agent,
        task=task,
        usage_logger=usage_logger,
        config=config,
        stage="organize",
        allowed_new_source_refs=set(),
        focus=focus,
    )


def _scope_text(memory_dir: Path, paths: list[str]) -> str:
    """The paths and text of the files an organize pass is given."""
    parts = []
    for path in paths:
        try:
            text = read_topic_text(memory_dir / path, lossy=True)
        except OSError:
            text = ""
        parts.append(f"{path}\n{text}")
    return "\n\n".join(parts)


def regroup_topics(
    memory_dir: str | Path,
    *,
    agent: Any,
    directory: str,
    usage_logger: Any | None = None,
    config: MemoryConfig | None = None,
) -> list[dict[str, Any]]:
    """File the notes that sit directly in ``directory`` (workspace
    relative, such as ``topics/career``) into folders that follow meaning.

    The agent decides which note is about which thing; the Move tool does
    the moving. Files written outside OpenProgram are on the list: a move
    changes no byte of them.
    """
    from . import filing

    paths = filing.run_notes(Path(memory_dir) / "topics", directory)
    if not paths:
        return []
    return _run_agent(
        memory_dir,
        agent=agent,
        task=REGROUP_MEMORY.format(
            directory=directory, count=len(paths), topic_paths="\n".join(paths),
        ),
        usage_logger=usage_logger,
        config=config or load_memory_config(),
        stage="regroup",
        allowed_new_source_refs=set(),
    )
