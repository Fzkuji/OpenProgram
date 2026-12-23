"""Memory Writer and Manager execution through the registered writer agent."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import replace_file

from ..writer_agent import MemoryWriterAgent
from .. import chat_references
from .config import MemoryConfig
from .guidance import repair_guidance
from ..prompts import FEW_SHOT_INSTRUCTIONS, SYSTEM_PROMPT
from .tools import management_tools
from .transaction import BatchCommit, TransactionError
from .workspace import MemoryWorkspace
from ..workspace_layout import runtime_dir


def _cite(ref: str) -> str:
    """What the writer pastes into a footnote: the chat link of a message."""
    try:
        return chat_references.link(ref)
    except ValueError:
        return ref


def render_conversation(
    turns: list[tuple[str, str]], refs: list[str]
) -> str:
    return "\n".join(
        (
            json.dumps(
                {"ref": _cite(ref), "speaker": speaker, "content": text},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
        for (speaker, text), ref in zip(turns, refs)
    )


def _baseline(workspace: MemoryWorkspace) -> tuple[Any, ...] | None:
    """Snapshot the stage, or None if it cannot be read.

    The stage is read the way memory is read, so a file another tool wrote
    never makes this fail; only an unreadable stage does, and that is a
    reason to skip committing, never to abort the whole build.
    """
    try:
        return workspace.baseline()
    except Exception:
        workspace._refresh_stage()
        try:
            return workspace.baseline()
        except Exception:
            return None


def _commit_turn(
    workspace: MemoryWorkspace,
    baseline: tuple[Any, ...] | None,
    audit: list[dict[str, Any]],
) -> str | None:
    """Install what the turn staged. Returns the error text if it failed."""
    if baseline is None:
        workspace._refresh_stage()
        return None
    if not workspace.stage_is_dirty():
        return None
    try:
        workspace.commit_edits(*baseline)
    except Exception as exc:
        # A completed install, a superseded batch or revoked permission
        # cannot be fixed by giving the model the same edits again.
        from ..policy import MemoryPolicyError

        if (workspace.committed or isinstance(exc, MemoryPolicyError)
                or (isinstance(exc, TransactionError) and (exc.retryable or exc.code == "CONCURRENT_UPDATE"))):
            raise
        message = f"{type(exc).__name__}: {exc}"
        audit.append({
            "tool": "commit", "status": "error", "output": message,
        })
        return message
    audit.append({
        "tool": "commit",
        "status": "ok",
        "count": workspace.last_created_blocks,
        "topic_paths": workspace.last_changed_topics,
    })
    return None


#: Characters of the prompt and of the system prompt a history entry keeps.
HISTORY_PROMPT_CHARS = 4_000
#: Past this size the history moves to ``agent-history.jsonl.1``.
HISTORY_ROTATE_BYTES = 20 * 1024 * 1024


def model_name(agent: Any) -> str:
    """``provider/id`` of the model a writer runs on, or "" when unknown."""
    model = getattr(agent, "model", None)
    provider, ident = getattr(model, "provider", None), getattr(model, "id", None)
    if provider and ident:
        return f"{provider}/{ident}"
    return str(model) if isinstance(model, str) else ""


def _record_trajectory(
    memory_dir: str | Path,
    stage: str,
    system_prompt: str,
    prompt: str,
    result: Any = None,
    error: BaseException | None = None,
    *,
    model: str = "",
) -> None:
    """Append one agent run to the runtime directory's agent-history.jsonl.

    What the model was sent (cut to :data:`HISTORY_PROMPT_CHARS`), every
    tool call it made, what it replied, and what it cost. Usage counters say
    a batch took sixty turns; only this says what those turns were doing,
    and a failed run is the one most worth reading. The file moves to
    ``.1`` once it passes :data:`HISTORY_ROTATE_BYTES`.
    """
    record: dict[str, Any] = {
        "ts": round(time.time(), 3),
        "stage": stage,
        "model": model,
        "system_prompt": system_prompt[:HISTORY_PROMPT_CHARS],
        "prompt": prompt[:HISTORY_PROMPT_CHARS],
    }
    if error is not None:
        turns = getattr(error, "turns", []) or []
        record.update({
            "error": f"{type(error).__name__}: {error}",
            "turns": turns,
            "steps": sum(1 for turn in turns if isinstance(turn, dict) and "tool" in turn),
            "input_tokens": getattr(error, "input_tokens", None),
            "output_tokens": getattr(error, "output_tokens", None),
            "stop_reason": "error",
        })
    else:
        record.update({
            "turns": result.turns,
            "reply": result.reply or result.text,
            "steps": result.num_turns,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "stop_reason": result.stop_reason,
        })
    # The runtime directory, not the workspace root: this is a log of how
    # the memory was produced, not memory, and the transaction compares the
    # workspace against the stage to decide what an edit changed.
    path = runtime_dir(memory_dir) / "agent-history.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.stat().st_size > HISTORY_ROTATE_BYTES:
            replace_file(path, path.with_name(path.name + ".1"))
    except FileNotFoundError:
        pass
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def usage_label(stage: str) -> Any:
    """The usage scope a memory run's model calls are counted under."""
    from openprogram.state.facts import model as model_facts

    return model_facts.usage_scope(call_kind="memory", call_label=stage)


#: The fewest steps a fix or repair round runs on: enough to read the file
#: the message names, make one edit and reply.
REPAIR_FLOOR = 3


class StepBudget:
    """The steps one memory run may spend, shared by all its rounds.

    The first round gets the whole budget (``memory.max_turns``); each fix
    or repair round after it gets what is left, never less than
    :data:`REPAIR_FLOOR`, and none starts once the budget is spent. A
    round that hit its own cap spent all of it.
    """

    def __init__(self, total: int) -> None:
        self.total = max(1, int(total))
        self.used = 0

    def first(self) -> int:
        return self.total

    def next(self) -> int:
        """Steps for the next round, 0 when the budget is spent."""
        left = self.total - self.used
        return max(left, REPAIR_FLOOR) if left > 0 else 0

    def spend(self, result: Any, allowance: int) -> None:
        steps = int(getattr(result, "num_turns", 0) or 0)
        if getattr(result, "stop_reason", None) == "max_turns":
            steps = allowance
        self.used += max(1, min(steps, allowance))


def _turn(
    agent: MemoryWriterAgent,
    workspace: MemoryWorkspace,
    audit: list[dict[str, Any]],
    *,
    prompt: str,
    system_prompt: str,
    config: MemoryConfig,
    history_dir: str | Path,
    stage: str,
    usage_logger: Any | None,
    max_turns: int | None = None,
) -> Any:
    """One agent run on the stage, recorded in the agent history."""
    model = model_name(agent)
    try:
        with usage_label(stage):
            result = agent.run(
                prompt=prompt,
                system_prompt=system_prompt,
                cwd=workspace.stage_dir,
                tools=management_tools(workspace, audit),
                max_turns=config.max_turns if max_turns is None else max_turns,
                max_budget_usd=config.max_budget_usd,
            )
    except BaseException as exc:
        _record_trajectory(history_dir, stage, system_prompt, prompt, error=exc, model=model)
        raise
    _record_trajectory(history_dir, stage, system_prompt, prompt, result, model=model)
    if usage_logger is not None:
        usage_logger(result)
    return result


def _fix_in_place(
    workspace: MemoryWorkspace,
    baseline: tuple[Any, ...] | None,
    task: str,
    run_turn: Any,
    stage: str,
    budget: StepBudget,
) -> None:
    """Send the agent back to its staged edits until they pass the checks.

    The edits stay on the stage, so a fix changes what is wrong instead of
    redoing the work. Stops when the budget is spent, or when a round
    leaves the same problem it was sent to fix: a model that could not fix
    it once does not fix it by being asked again. The commit then rejects
    what is left and says why.
    """
    sent: str | None = None
    while workspace.stage_is_dirty():
        problem = workspace.check_edits(baseline)
        if problem is None or problem == sent:
            return
        steps = budget.next()
        if not steps:
            return
        sent = problem
        guidance = repair_guidance(problem)
        run_turn(
            prompt=(
                "Your edits are still staged, but they fail the memory "
                f"checks:\n\n{problem}\n\n"
                + (f"{guidance}\n\n" if guidance else "")
                + "Fix the staged files in place so they pass. Keep what "
                "you wrote and change only what the message reports.\n\n"
                f"The task these edits are for:\n\n{task}"
            ),
            stage=f"{stage}-fix",
            max_turns=steps,
        )


def _run_agent(
    memory_dir: str | Path,
    *,
    agent: MemoryWriterAgent,
    task: str,
    usage_logger: Any | None = None,
    final_output: list[str] | None = None,
    config: MemoryConfig | None = None,
    history_dir: str | Path | None = None,
    stage: str | None = None,
    allowed_new_source_refs: set[str] | None = None,
    batch_commit: BatchCommit | None = None,
    focus: str | None = None,
) -> list[dict[str, Any]]:
    """Run one memory stage on a staged copy and install what it wrote.

    ``focus`` is the text the workspace structure lists paragraphs for;
    None lists them for the task itself on a write or verify stage, and
    for nothing otherwise.
    """
    if config is None:
        from .config import load_memory_config

        config = load_memory_config()
    # Verification runs against a throwaway copy of the memory. Its history
    # belongs with the real workspace, or it is deleted with the copy.
    history_dir = memory_dir if history_dir is None else history_dir
    workspace = MemoryWorkspace(
        memory_dir,
        config=config,
        allowed_new_source_refs=allowed_new_source_refs,
        batch_commit=batch_commit,
    )
    try:
        # A write is about its conversation; an organize pass already
        # carries the files it reorganizes.
        if focus is None:
            focus = task if (stage or "").startswith(("write", "verify")) else ""
        task = f"{task}\n\nCurrent workspace structure:\n{workspace.structure(focus)}"
        audit: list[dict[str, Any]] = []
        system_prompt = (
            f"{SYSTEM_PROMPT}\n{FEW_SHOT_INSTRUCTIONS}"
            if config.few_shot_instructions
            else SYSTEM_PROMPT
        )
        # The file tools only stage edits; the transaction runs once the
        # turn is over.
        baseline = _baseline(workspace)
        if baseline is None:
            # Committing against a tree that cannot be parsed would drop
            # the turn's edits and still report it done.
            raise TransactionError(
                "INVALID_TOPIC_FORMAT",
                "committed Topic files do not parse",
                retryable=True,
            )
        # The Write and Edit tools check each edit against it as it lands.
        workspace.turn_baseline = baseline
        stage = stage or "organize"

        # The write and every fix or repair round after it share one step
        # budget, so a batch costs at most about one run's worth of steps
        # however its edits fail.
        budget = StepBudget(config.max_turns)

        def run_turn(*, prompt: str, stage: str, max_turns: int) -> Any:
            if batch_commit is not None:
                batch_commit.validate()
            result = _turn(
                agent, workspace, audit, prompt=prompt,
                system_prompt=system_prompt, config=config,
                history_dir=history_dir, stage=stage,
                usage_logger=usage_logger, max_turns=max_turns,
            )
            budget.spend(result, max_turns)
            return result

        result = run_turn(prompt=task, stage=stage, max_turns=budget.first())
        _fix_in_place(workspace, baseline, task, run_turn, stage, budget)
        error = _commit_turn(workspace, baseline, audit)
        if error is not None and not budget.next():
            # Nothing installed and nothing left to redo it with. The turns
            # stay unmarked, so the batch is still owed to memory.
            raise TransactionError(
                "COMMIT_REJECTED",
                f"edits were rejected and the step budget is spent: {error}",
            )
        if error is not None:
            # A rejected turn was rolled back, so the pre-repair stage is the
            # committed state. Snapshot it now: reading it after the repair
            # edits would parse the model's malformed text and raise.
            repair_baseline = _baseline(workspace)
            workspace.turn_baseline = repair_baseline
            guidance = repair_guidance(error)
            run_turn(
                prompt=(
                    "Your edits were rejected and discarded:\n\n"
                    f"{error}\n\n"
                    + (f"{guidance}\n\n" if guidance else "")
                    + "The workspace is back to its state before this turn. "
                    "Redo the work, fixing what the message reports.\n\n"
                    f"{task}"
                ),
                stage=f"{stage}-repair",
                max_turns=budget.next(),
            )
            _fix_in_place(workspace, repair_baseline, task, run_turn, stage, budget)
            repair_error = _commit_turn(workspace, repair_baseline, audit)
            if repair_error is not None:
                # Two rejected turns leave the workspace as it started.
                # Reporting success here is what lets the caller advance
                # its cursor past turns that never reached memory.
                raise TransactionError(
                    "COMMIT_REJECTED",
                    f"repair edits were rejected too: {repair_error}",
                )
        if final_output is not None:
            final_output.append(result.text)
        audit.append({
            "tool": "agent",
            "status": "ok",
            "reason": result.stop_reason or "complete",
            "rounds": result.num_turns,
            "steps": budget.used,
            "turns": result.turns,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "anthropic_equivalent_cost_usd": (
                result.anthropic_equivalent_cost_usd
            ),
        })
        return audit
    finally:
        shutil.rmtree(workspace.stage_dir, ignore_errors=True)
