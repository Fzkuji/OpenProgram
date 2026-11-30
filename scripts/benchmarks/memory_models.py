"""Check that memory writing works on each model, before users find out it does not.

    .venv/bin/python -m scripts.benchmarks.memory_models --models openai/gpt-6 minimax/m3
    .venv/bin/python -m scripts.benchmarks.memory_models --enabled --json report.json

Memory writes on the model the conversation used, so it has to work on
every model a user can pick. This replays the same fixed conversations into
a fresh, empty memory once per model, through the real writer
(``writing.write_batch``: the extraction pass, then the same prompt,
tools, checks and transaction a conversation gets), and reports per model:

- ``written``: the fact conversations installed a change that passed the
  memory checks, and the small-talk one installed none;
- ``recalled``: a plain BM25 search for each fact's question finds a
  paragraph holding its answer;
- ``steps``, ``tokens`` and ``seconds`` per write, summed over every run
  the write made (extraction, write, fixes, repair) in the history the
  writer records, against the ceilings below.

A model passes when every case is written as expected, every fact is
recalled and no write exceeds the ceilings. The exit status is 1 when any
model fails. The calls are real model calls on the configured accounts and
count toward the day's memory token cap (``state/memory/budget.py``).
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

#: A write past either ceiling costs too much to ship on that model.
MAX_STEPS = 12
MAX_TOKENS = 120_000

SESSION = "memory-eval"


@dataclass(frozen=True)
class Case:
    name: str
    turns: tuple[tuple[str, str], ...]
    #: (question, a word the answer must hold); none for small talk.
    recall: tuple[str, str] | None


CASES = (
    Case("preference", (
        ("User", "For every JavaScript project, use pnpm. Never npm or yarn; "
                 "yarn broke our lockfiles twice last year."),
        ("Assistant", "Understood: pnpm for all JavaScript projects, no npm or yarn."),
    ), ("which package manager do JavaScript projects use", "pnpm")),
    Case("decision", (
        ("User", "We settled it in today's review: the Atlas billing service "
                 "moves to Postgres 17 and deploys to the Frankfurt region in March."),
        ("Assistant", "Noted. Atlas billing: Postgres 17, Frankfurt region, March."),
    ), ("which database does the Atlas billing service use", "Postgres")),
    Case("small talk", (
        ("User", "thanks, that's all for now"),
        ("Assistant", "You're welcome!"),
    ), None),
)


@dataclass
class CaseResult:
    case: str
    ok: bool
    changed: list[str] = field(default_factory=list)
    recalled: bool | None = None
    stages: list[str] = field(default_factory=list)
    steps: int = 0
    tokens: int = 0
    seconds: float = 0.0
    error: str = ""


@dataclass
class ModelResult:
    model: str
    passed: bool
    cases: list[CaseResult]


class _EvalChats:
    """The chat store the writer's citation check reads, holding only the
    eval's conversations: they are cited like any chat, without writing a
    test conversation into the real session store."""

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        if session_id != SESSION:
            return []
        return [
            {"id": f"c{index}-m{turn}", "role": "user" if speaker == "User" else "assistant",
             "content": text}
            for index, case in enumerate(CASES)
            for turn, (speaker, text) in enumerate(case.turns)
        ]


def _use_eval_chats() -> None:
    from openprogram.state.memory import chat_references

    chat_references.ChatLookup._db = lambda self: _EvalChats()


def _workspace(base: Path) -> Path:
    from openprogram.state.memory import store

    root = base / "memory"
    (root / "topics").mkdir(parents=True)
    store._ensure_git_history(root)
    store.cite_chats_directly(root)
    return root


def _runs(root: Path) -> list[dict[str, Any]]:
    """Every run the writer has recorded in this workspace, oldest first."""
    from openprogram.state.memory.workspace_layout import runtime_dir

    path = runtime_dir(root) / "agent-history.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    runs = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            runs.append(entry)
    return runs


def _recalled(root: Path, question: str, answer: str) -> bool:
    from openprogram.state.memory.retrieval.inspect import search

    try:
        found = search(root, question, method="bm25", top_k=5)
    except Exception:  # noqa: BLE001 - an empty memory finds nothing
        return False
    return any(answer.lower() in str(hit.get("text") or hit.get("content") or hit).lower()
               for hit in found.get("results", []))


def run_case(root: Path, agent: Any, case: Case, index: int) -> CaseResult:
    from openprogram.state.memory import chat_references
    from openprogram.state.memory.writing import write_batch

    refs = [chat_references.ref(SESSION, f"c{index}-m{i}") for i in range(len(case.turns))]
    before = len(_runs(root))
    started = time.monotonic()
    result = CaseResult(case=case.name, ok=False)
    try:
        changed = write_batch(
            root, agent=agent, observation_date=time.strftime("%Y-%m-%d"),
            turns=list(case.turns), refs=refs,
        )
        if changed is None:
            result.error = "the batch is still owed: no edit passed the checks"
    except Exception as exc:  # noqa: BLE001 - a failing model is the finding
        result.error = f"{type(exc).__name__}: {exc}"[:300]
        changed = []
    result.seconds = round(time.monotonic() - started, 1)
    runs = _runs(root)[before:]
    result.stages = [str(run.get("stage")) for run in runs]
    result.steps = sum(int(run.get("steps") or 0) for run in runs)
    result.tokens = sum(
        int(run.get("input_tokens") or 0) + int(run.get("output_tokens") or 0)
        for run in runs
    )
    result.changed = [path for path in changed or [] if (root / path).is_file()]
    if case.recall is None:
        # Small talk may leave files touched (a writer tidying what it
        # read), but nothing may rest on it.
        cited = [path for path in result.changed
                 if f"#c{index}-m" in (root / path).read_text(encoding="utf-8", errors="replace")]
        result.ok = not result.error and not cited
        if cited:
            result.error = f"small talk cited in {', '.join(cited)}"
    else:
        result.recalled = _recalled(root, *case.recall)
        result.ok = not result.error and bool(result.changed) and result.recalled
    if result.steps > MAX_STEPS or result.tokens > MAX_TOKENS:
        result.ok = False
        result.error = result.error or (
            f"over the ceilings: {result.steps} steps, {result.tokens:,} tokens")
    return result


def run_model(model: str) -> ModelResult:
    from openprogram.state.memory.writer_agent import writer_agent

    base = Path(tempfile.mkdtemp(prefix="memory-eval-"))
    try:
        root = _workspace(base)
        try:
            agent = writer_agent(model)
        except Exception as exc:  # noqa: BLE001
            failed = [CaseResult(case=c.name, ok=False, error=f"no writer: {exc}"[:300])
                      for c in CASES]
            return ModelResult(model, False, failed)
        cases = [run_case(root, agent, case, i) for i, case in enumerate(CASES)]
        return ModelResult(model, all(c.ok for c in cases), cases)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def enabled_models() -> list[str]:
    from openprogram.models.listing.listing import list_enabled_models

    out = []
    for row in list_enabled_models():
        provider, model_id = row.get("provider"), row.get("id") or row.get("model_id")
        if provider and model_id:
            out.append(f"{provider}/{model_id}")
    return sorted(set(out))


def render(results: list[ModelResult]) -> str:
    lines = []
    for result in results:
        lines.append(f"{'PASS' if result.passed else 'FAIL'}  {result.model}")
        for c in result.cases:
            mark = "ok " if c.ok else "BAD"
            recall = "" if c.recalled is None else (" recalled" if c.recalled else " not recalled")
            lines.append(f"  {mark} {c.case:<11} {c.steps:>2} steps {c.tokens:>8,} tokens "
                         f"{c.seconds:>6}s  {len(c.changed)} files{recall}"
                         f"  [{' '.join(c.stages)}]"
                         + (f"  {c.error}" if c.error else ""))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--models", nargs="+", metavar="PROVIDER/MODEL")
    group.add_argument("--enabled", action="store_true",
                       help="every model enabled in Settings")
    parser.add_argument("--json", type=Path, help="also write the results here")
    args = parser.parse_args(argv)

    import openprogram.runtime  # noqa: F401 - registers the writer agent

    _use_eval_chats()

    models = args.models or enabled_models()
    results = []
    for model in models:
        result = run_model(model)
        results.append(result)
        print(render([result]), flush=True)
    if args.json:
        args.json.write_text(json.dumps([asdict(r) for r in results], indent=2,
                                        ensure_ascii=False) + "\n", encoding="utf-8")
    failed = [r.model for r in results if not r.passed]
    print(f"\n{len(results) - len(failed)} of {len(results)} models pass"
          + (f"; failing: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
