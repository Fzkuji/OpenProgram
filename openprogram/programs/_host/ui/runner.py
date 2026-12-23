"""One trusted application operation per process, with JSON messages on stdio.

A runner may start before its operation exists: the service keeps one or two
ready per application, started with ``OPENPROGRAM_APPLICATION_WARM`` naming the
application's directory and backend entry. Such a runner imports the backend
first and then waits for its request, so an operation starts without paying
for Python and the framework. It still runs exactly one operation.
"""
from __future__ import annotations

import contextlib
import importlib
import inspect
import io
import json
import logging
import os
import signal
import threading
from pathlib import Path
import sys
import uuid

from openprogram.host._platform.environment import private_stdin

_log = logging.getLogger(__name__)


def _warm(value: str) -> tuple[str, str]:
    """Import the backend this runner will serve; a failure surfaces later, on the request."""
    warm = json.loads(value)
    with contextlib.redirect_stdout(sys.stderr):
        sys.dont_write_bytecode = True
        sys.path.insert(0, warm["root"])
        try:
            importlib.import_module(warm["entry"].split(":")[0])
            import jsonschema  # noqa: F401
        except Exception:  # noqa: BLE001  the operation imports it again and reports the error
            _log.debug("backend %s not warmed", warm["entry"], exc_info=True)
    return warm["root"], warm["entry"]


def main():
    from openprogram.host._platform import process_launcher
    process_launcher.install()  # before the application starts a command
    channel = sys.stdout.buffer
    # The programs a backend starts must not inherit the pipe the messages arrive on.
    sys.stdin = io.TextIOWrapper(private_stdin(), encoding="utf-8")
    warmed = _warm(os.environ["OPENPROGRAM_APPLICATION_WARM"]) if os.environ.get("OPENPROGRAM_APPLICATION_WARM") else None
    line = sys.stdin.readline()
    if not line:
        return  # a ready runner whose service went away
    request = json.loads(line)
    definition = request["definition"]
    if warmed and warmed != (request["root"], definition["backend"]["entry"]):
        raise SystemExit("runner was prepared for another application")
    # The supervisor is the only owner. A hard worker exit must not leave
    # an operation continuing to modify application data unnoticed.
    parent_pid = os.getppid()
    finished = threading.Event()
    def watch_parent():
        while not finished.wait(0.5):
            if os.getppid() != parent_pid:
                if os.name != "nt":
                    os.killpg(os.getpgrp(), signal.SIGKILL)
                os._exit(1)
    watcher = threading.Thread(target=watch_parent, daemon=True)
    watcher.start()
    def send(event):
        # The service limits a message by its bytes, so text goes as UTF-8. A
        # lone surrogate has no UTF-8 form; "backslashreplace" writes it as
        # \udXXX, which is its JSON escape.
        line = json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n"
        channel.write(line.encode("utf-8", "backslashreplace"))
        channel.flush()

    class Context:
        instance_id = request["instance"]["id"]
        run_id = request["run_id"]

        @property
        def project_path(self):
            from .state import current_project_path
            project_id = request["instance"]["project_id"]
            return current_project_path(project_id) if project_id else ""

        def progress(self, value):
            send({"type": "progress", "value": value})

        def load(self):
            self._require("storage.app")
            from .state import data
            return data(self.instance_id)

        def save(self, value, *, expected_version):
            self._require("storage.app")
            from .state import data
            saved = data(self.instance_id, value, expected_version=expected_version)
            # The worker tells the instance's window; a signal here reaches only this process.
            send({"type": "saved"})
            return saved

        @property
        def files(self):
            """The instance's own directory (``storage.files``)."""
            self._require("storage.files")
            from .state import files_root
            return files_root(self.instance_id)

        def transcribe(self, path, *, language=""):
            """One recording under ``files``: ``{duration_ms, silent, segments, engine, model}``."""
            return self._host("speech.transcribe", {"path": str(path), "language": language})

        def diarize(self, chunks):
            """Speaker turns of one track, ``chunks`` its ``{t_ms, path}`` in order:
            ``{available, reason, message, turns: [{start_ms, end_ms, speaker}]}``."""
            return self._host("speech.diarize", {"chunks": list(chunks)})

        def speech_readiness(self):
            """``{speech, ffmpeg, ffmpeg_missing}``: whether recordings can be transcribed here."""
            return self._host("speech.readiness", {})

        def open_conversation(self, title):
            """A new conversation with the owner's default Agent: ``{session_id}``."""
            return self._host("conversation.open", {"title": str(title)})

        def converse(self, session_id, text):
            """One turn without tools in a conversation this application opened: ``{answer, error}``."""
            return self._host("conversation.ask", {"session_id": session_id, "text": str(text)})

        def _host(self, method, params):
            request_id = uuid.uuid4().hex
            send({"type": "host", "request_id": request_id, "method": method, "params": params})
            reply = json.loads(sys.stdin.readline() or "{}")
            if reply.get("request_id") != request_id:
                raise ValueError("host call response mismatch")
            if reply.get("error"):
                raise RuntimeError(reply["error"])
            return reply.get("result")

        def read_file(self, relative):
            self._require("files.project.read")
            project_path = self.project_path
            if not project_path:
                raise ValueError("no project bound")
            from .catalog import contained
            return contained(Path(project_path), relative).read_text(encoding="utf-8")

        def write_file(self, relative, content):
            """Write a project file atomically; never outside the project or into .git."""
            self._require("files.project.write")
            project_path = self.project_path
            if not project_path:
                raise ValueError("no project bound")
            from .catalog import write_project_file
            return write_project_file(project_path, relative, content)

        def ask(self, question):
            request_id = uuid.uuid4().hex
            send({"type": "question", "request_id": request_id, "question": str(question)})
            answer = json.loads(sys.stdin.readline())
            if answer.get("request_id") != request_id:
                raise ValueError("question response mismatch")
            return answer.get("answer")

        def _require(self, capability):
            if capability not in definition["capabilities"]:
                raise PermissionError(f"application requires {capability}")

    runtime = None
    token = None
    writer_token = None
    session_store = None
    class LazyRuntime:
        def __getattr__(self, name):
            nonlocal runtime
            if runtime is None:
                from openprogram.runtime.agent.runtime.factory import create_runtime
                runtime = create_runtime(model=request.get("model") or None)
            return getattr(runtime, name)
    with contextlib.redirect_stdout(sys.stderr):
        try:
            # Avoid writing bytecode into the application's source directory.
            sys.dont_write_bytecode = True
            sys.path.insert(0, request["root"])
            if "model.invoke" in definition["capabilities"]:
                from openprogram.runtime.agent.scopes.state import _current_runtime
                from openprogram.state.store import SessionStore, SessionNodeWriter, _store
                from .catalog import home
                session_store = SessionStore(root_path=home() / "runs")
                writer_token = _store.set(SessionNodeWriter(session_store, request["run_id"]))
                token = _current_runtime.set(LazyRuntime())
            module, name = definition["backend"]["entry"].split(":")
            operations = getattr(importlib.import_module(module), name)
            function = operations[request["operation"]]
            result = function(request["input"], Context())
            if inspect.isawaitable(result):
                import asyncio
                result = asyncio.run(result)
            from jsonschema import validate
            validate(result, definition["operations"][request["operation"]].get("output", {}))
            send({"type": "result", "value": result})
        except Exception as exc:
            send({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        finally:
            finished.set()
            watcher.join(timeout=1)
            if writer_token is not None:
                _store.reset(writer_token)
            if session_store is not None:
                session_store.close()
            if token is not None:
                _current_runtime.reset(token)
            if runtime is not None:
                close = getattr(runtime, "close", None)
                if close:
                    close()


if __name__ == "__main__":
    main()
