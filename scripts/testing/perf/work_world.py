"""The synthetic user and model the work checks run against.

The conversations are written through the session store in a child process
with a temporary home, as ``worker_responsiveness_seed`` writes its larger
user. Ids, text and the time between two turns come from indexes, so two runs
write the same conversations.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

from openprogram.operations.self_update.trial.fake_model import FakeModel, MODEL_ID, PROVIDER_ID
from scripts.testing import worker_responsiveness_seed as seeding

ROOT = Path(__file__).resolve().parents[3]
PROFILE = "work"
#: Conversations in the sidebar, and the turns of the short and the very long one.
CONVERSATIONS = 250
PROJECTS = 6
SHORT_TURNS = 4
LONG_TURNS = 1000
#: Pieces of the streamed reply, and the pause between two: longer than the
#: Worker waits to join pieces, so that each piece is a step of its own
#: however busy the machine is.
STREAM_PIECES = 40
STREAM_PAUSE = 0.05
STREAM_MARK = "WORK-STREAM"
SEARCHED = "quasarlantern"
#: Written as if used until now: what is done with old conversations is not what is counted.
NOW = float(int(time.time()))


def session_id(index: int) -> str:
    return f"local_00000000-0000-4000-8000-{index:012d}"


#: The conversations each path uses: opened once cold, so each has its own.
SHORT, LONG, CHAT, FIRST = (session_id(index) for index in range(4))


class Model(FakeModel):
    """Answers with one word, with many pieces, or with one tool call first, as the message asks."""

    def __init__(self) -> None:
        super().__init__()
        # The Worker drops its open connections when it ends; that is no news.
        self._server.handle_error = lambda *_arguments: None

    def _reply(self, request):
        said = json.dumps((request.get("messages") or [{}])[-1])
        if STREAM_MARK in said:
            return {"role": "assistant", "pieces": [f"word{index} " for index in range(STREAM_PIECES)],
                    "pause": STREAM_PAUSE}
        return super()._reply(request)


def seed(home: Path, model_url: str) -> None:
    """Write the user's conversations and settings into ``home``."""
    folders = []
    for index in range(PROJECTS):
        folder = home / "work" / f"project-{index}"
        (folder / "src").mkdir(parents=True)
        for name in range(20):
            (folder / "src" / f"part{name}.py").write_text(f"VALUE = {name}\n", encoding="utf-8")
        folders.append(str(folder))
    environment = seeding.worker_environment(home, PROFILE)
    environment["PYTHONPATH"] = str(ROOT)
    state = seeding.state_dir(home, PROFILE)
    state.mkdir(parents=True, exist_ok=True)
    provider = {
        "enabled": True, "source": "custom", "local": True, "label": "Work", "base_url": model_url,
        "models": [{"id": MODEL_ID, "name": "Work model", "provider": PROVIDER_ID, "api": "openai-completions",
                    "base_url": model_url, "enabled": True, "source": "manual", "input": ["text"],
                    "context_window": 2_000_000, "max_tokens": 4096}],
    }
    (state / "config.json").write_text(json.dumps({
        "providers": {PROVIDER_ID: provider},
        "last_used_model": {"provider": PROVIDER_ID, "model": MODEL_ID},
    }), encoding="utf-8")
    # As fetched just now: a Worker without it asks models.dev, which the checks never reach.
    (state / "cache").mkdir(exist_ok=True)
    (state / "cache" / "models_dev.json").write_text(json.dumps({
        PROVIDER_ID: {"name": "Work", "models": {MODEL_ID: {"name": "Work model", "limit": {"context": 2_000_000}}}},
    }), encoding="utf-8")
    done = subprocess.run([sys.executable, "-m", "scripts.testing.perf.work_world", *folders], cwd=ROOT,
                          env=environment, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"writing the conversations failed:\n{done.stderr[-3000:]}")


def _turns(index: int, turns: int):
    from openprogram.state.store.session.nodes import Call, ROLE_CODE, ROLE_LLM, ROLE_USER

    start = NOW - index * 600.0 - turns * 60.0
    yield Call(id=f"c{index}_u0000", created_at=start, role=ROLE_USER, output=_said(index, 0), caller="ROOT",
               predecessor="ROOT", metadata={"source": "web"})
    for turn in range(turns):
        user, reply, at = f"c{index}_u{turn:04d}", f"c{index}_a{turn:04d}", start + turn * 60.0
        if turn:
            yield Call(id=user, created_at=at, role=ROLE_USER, output=_said(index, turn), caller="ROOT",
                       predecessor=f"c{index}_a{turn - 1:04d}", metadata={"source": "web"})
        text = f"Part {turn} answers with a sentence that is long enough to be read. " * 4
        call = {"tool": "bash", "tool_call_id": f"call_{index}_{turn}", "input": json.dumps({"command": "ls src"}),
                "result": "\n".join(f"src/part{line}.py" for line in range(20)), "is_error": False}
        with_tool = turn % 3 == 1
        blocks = ([{"type": "tool", **call}] if with_tool else []) + [{"type": "text", "text": text}]
        yield Call(id=reply, created_at=at + 1, role=ROLE_LLM, name=MODEL_ID, output=text, predecessor=user, metadata={
            "source": "web", "status": "completed", "started_at": at + 1, "completed_at": at + 5,
            "model": MODEL_ID, "token_model": MODEL_ID, "input_tokens": 2000 + turn, "output_tokens": 60,
            "extra": json.dumps({"tool_calls": [{"id": call["tool_call_id"], **call}] if with_tool else [],
                                 "blocks": blocks})})
        if with_tool:
            yield Call(id=f"{reply}_t", created_at=at + 2, role=ROLE_CODE, name="bash", input={"command": "ls src"},
                       output=call["result"], caller=reply,
                       metadata={"tool_call_id": call["tool_call_id"], "is_error": False, "status": "completed"})


def _said(index: int, turn: int) -> str:
    special = f" {SEARCHED}" if index % 40 == 5 and turn == 0 else ""
    return f"Question {turn} of conversation {index}: why did the list draw again?{special}"


def _write(folders: list[str]) -> None:
    from openprogram.host.worker.lock import WorkerLock
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.project import project_store
    from openprogram.state.store.session.nodes import Call, ROLE_USER
    from openprogram.state.store.session.session_store import default_store

    lock = WorkerLock()
    if not lock.try_acquire():
        raise RuntimeError("the temporary home is in use")
    projects = [project_store.resolve_project(folder) for folder in folders]
    store = default_store()
    for index in range(CONVERSATIONS):
        store.create_session(session_id(index), "main", title=f"Conversation {index:04d}", source="web",
                             created_at=NOW - index * 600.0, project_id=projects[index % len(projects)].id)
    for index in range(CONVERSATIONS):
        turns = LONG_TURNS if session_id(index) == LONG else SHORT_TURNS if index < 4 else 1
        SessionNodeWriter(store, session_id(index), advance_head=False).append(
            Call(id="ROOT", created_at=NOW - 1e6, role=ROLE_USER, output="", metadata={"display": "root"}))
        SessionNodeWriter(store, session_id(index)).append_many(list(_turns(index, turns)))
        if session_id(index) == LONG:
            # Counted as they came: without it the next message is taken for the first one, which names the branch.
            store.set_branch_meta(LONG, f"c{index}_a{turns - 1:04d}", turns=turns)
        store.update_session(session_id(index), updated_at=NOW - index * 600.0)
    store.close()
    lock.release()


if __name__ == "__main__":
    began = time.monotonic()
    _write(sys.argv[1:])
    print(json.dumps({"seconds": round(time.monotonic() - began, 1), "pid": os.getpid()}))
