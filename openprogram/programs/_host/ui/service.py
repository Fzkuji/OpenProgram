"""Application operations owned by the server, not by an open browser view."""
from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import subprocess
from pathlib import Path
import uuid

from openprogram.host._platform.changes import signal
from openprogram.runtime.execution.model import ExecutionStatus as Status, TERMINAL_EXECUTION_STATUSES
from openprogram.runtime.execution.store import default_store
from openprogram.state.store.session.files.placement import scoped_session_id
from . import catalog, state, windows

_log = logging.getLogger(__name__)


_WORKER_STOPPED = "The worker stopped. Review saved progress before starting a new operation."


def _settled_status(operation: dict) -> str:
    """The end status of an operation whose execution record is gone.

    Execution retention deletes a finished execution 30 days after its end;
    the operation row keeps what it ended with: a result (completed), the
    worker-stopped note (interrupted), another error (failed), or neither
    (cancelled, which writes nothing).
    """
    if operation.get("result") is not None:
        return Status.COMPLETED.value
    if operation.get("error") == _WORKER_STOPPED:
        return Status.INTERRUPTED.value
    if operation.get("error"):
        return Status.FAILED.value
    return Status.CANCELLED.value


class ApplicationService:
    def __init__(self):
        self.tasks: dict[str, asyncio.Task] = {}
        self.processes: dict[str, subprocess.Popen] = {}
        # Runners started ahead per application: (key, process, owner).
        # The application used longest ago comes first.
        self.ready: dict[str, list[tuple[tuple, subprocess.Popen, object]]] = {}
        # When each of these applications was last used, and the timer that ends what nobody uses.
        self.used: dict[str, float] = {}
        self.unused_timer: asyncio.TimerHandle | None = None
        self.background: set[asyncio.Task] = set()
        self.lock = asyncio.Lock()
        self.attempts = {}
        self.cancel_commands = {}
        from openprogram.runtime.execution.control import default_control_service
        from .driver import ApplicationDriver
        self.control = default_control_service()
        self.driver = ApplicationDriver(self)

    def describe(self, run_id: str) -> dict:
        # The status first: a run writes its result before it ends, so one
        # read as ended has its result in the row read after it.
        record = default_store().get_execution(run_id)
        with state.connect() as db:
            row = db.execute("SELECT * FROM operations WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise FileNotFoundError("application operation not found")
            value = dict(row)
        instance = state.get_instance(value["instance_id"])
        catalog.get(instance["app_id"])
        return {"id": run_id, "instance_id": instance["id"], "operation": value["operation"],
                "status": record.status.value if record else _settled_status(value),
                "result": json.loads(value["result"]) if value["result"] else None,
                "error": value["error"], "question": json.loads(value["question"]) if value["question"] else None}

    async def submit(self, instance_id: str, operation: str, value: dict, request_key: str, *, agent: bool = False) -> dict:
        if not isinstance(request_key, str) or not 1 <= len(request_key) <= 128:
            raise ValueError("request_key is required (1–128 characters)")
        instance = state.get_instance(instance_id)
        app = catalog.get(instance["app_id"])
        spec = app["operations"].get(operation)
        if spec is None or (agent and not spec.get("agent", False)):
            raise ValueError("operation is not available")
        from jsonschema import validate
        validate(value, spec.get("input", {}))
        fingerprint = hashlib.sha256(json.dumps([operation, value], sort_keys=True, allow_nan=False).encode()).hexdigest()
        async with self.lock:
            current = catalog.get(instance["app_id"])
            if current["digest"] != app["digest"]:
                raise ValueError("application changed during submission; reopen it")
            with state.connect() as db:
                old = db.execute("SELECT id,fingerprint FROM operations WHERE instance_id=? AND request_key=?", (instance_id, request_key)).fetchone()
                if old:
                    if old["fingerprint"] != fingerprint:
                        raise ValueError("request_key already used with different input")
                    return self.describe(old["id"])
            # The operation runs from the application's own directory; its
            # content must still be the version the caller opened.
            if await asyncio.to_thread(catalog.package_digest, Path(app["path"])) != app["digest"]:
                from . import loader
                await asyncio.to_thread(loader.reload, app["id"])
                raise ValueError("application source changed; reopen it before starting a new operation")
            instance = await asyncio.to_thread(state.refresh_instance_location, instance_id)
            run_id = "app_" + uuid.uuid4().hex

            def admit():
                # The execution store takes the conversation's lock: never on the event loop.
                store = default_store()
                revision = store.create_revision(manifest={"application": app["id"], "digest": app["digest"], "operation": operation})
                store.create_execution(session_id=scoped_session_id("app", instance_id), revision_id=revision.revision_id, execution_id=run_id)
                with state.connect() as db:
                    db.execute("INSERT INTO operations(id,instance_id,request_key,fingerprint,definition,operation,input) VALUES(?,?,?,?,?,?,?)",
                               (run_id, instance_id, request_key, fingerprint, json.dumps(app), operation, json.dumps(value)))
                record = store.get_execution(run_id)
                attempt, leased = self.control.attempts.lease(run_id, expected_version=record.status_version,
                                                            owner_id="application-worker")
                attempt, _ = self.control.attempts.activate(attempt.attempt_id, generation=attempt.generation,
                                                           expected_execution_version=leased.status_version)
                self.control.attempts.set_process_owner(attempt.attempt_id, generation=attempt.generation, active=True)
                return attempt

            from openprogram.runtime.execution.driver import DriverBinding
            attempt = await asyncio.to_thread(admit)
            self.attempts[run_id] = attempt
            self.control.registry.bind(DriverBinding(run_id, attempt.attempt_id, attempt.generation, self.driver, attempt))
            state.emit(run_id, {"type": "accepted"})
            task = asyncio.create_task(self._execute(run_id, instance, app, operation, value))
            self.tasks[run_id] = task
            task.add_done_callback(lambda _: self.tasks.pop(run_id, None))
            return self.describe(run_id)

    def transition(self, run_id: str, target: Status):
        store = default_store()
        record = store.get_execution(run_id)
        if record and record.status not in TERMINAL_EXECUTION_STATUSES and record.status != target:
            attempt = self.attempts.get(run_id)
            if attempt and target in TERMINAL_EXECUTION_STATUSES:
                self.control.finish_attempt(attempt_id=attempt.attempt_id, generation=attempt.generation,
                    expected_execution_version=record.status_version, target=target, outcome=target.value,
                    command_id=self.cancel_commands.pop(run_id, None))
                self.attempts.pop(run_id, None)
            else:
                store.transition_execution(run_id, expected_version=record.status_version, target=target)
            state.emit(run_id, {"type": "status", "status": target.value})

    async def _execute(self, run_id, instance, app, operation, value):
        from openprogram.host._platform.process_ownership import ProcessTreeOwner
        owner = ProcessTreeOwner()
        # Blocking pipe reads and waits must never occupy the shared executor
        # needed by cancellation. Each process has two dedicated reader slots.
        io_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="application-io")
        loop = asyncio.get_running_loop()
        process = None
        waiter = None
        try:
            executable = await asyncio.to_thread(catalog.ensure_environment, app)
            root = Path(app["path"])
            # A runner started ahead has Python, the framework and the backend
            # loaded already; without one, start it now. Either way the next
            # operation gets a ready one. Taking or spawning happens without an
            # await so cancellation cannot lose the new owner.
            taken = self._take_ready(app, executable)
            if taken:
                process, owner = taken
            else:
                process = owner.popen(**self._runner_args(app, executable))
            self._refill(app, executable)
            self.in_use(app["id"])
            waiter = loop.run_in_executor(io_pool, process.wait)
            self.processes[run_id] = process
            await asyncio.to_thread(self._send, process, {"run_id": run_id, "instance": instance, "definition": app,
                "root": str(root), "operation": operation, "input": value, "model": app.get("model", "")})
            outcome = None
            while line := await loop.run_in_executor(io_pool, process.stdout.readline, 1024 * 1024 + 1):
                if len(line) > 1024 * 1024:
                    raise ValueError("application event exceeds 1 MiB")
                event = json.loads(line)
                if event.get("type") == "host":
                    await self._answer_host(process, instance, app, event)
                    continue
                if event.get("type") == "saved":
                    signal("application-state", instance["id"])
                    continue
                if event.get("type") not in {"progress", "question", "result", "error"}:
                    raise ValueError("invalid application event")
                state.emit(run_id, event)
                if event["type"] == "question":
                    with state.connect() as db:
                        db.execute("UPDATE operations SET question=? WHERE id=?", (json.dumps(event), run_id))
                elif event["type"] in {"result", "error"}:
                    outcome = event
            await asyncio.shield(waiter)
            await self._stop(process, owner)
            if process.returncode or not outcome:
                raise RuntimeError(f"application process exited without a result (exit {process.returncode})")
            with state.connect() as db:
                db.execute("UPDATE operations SET result=?,error=?,question=NULL WHERE id=?",
                           (json.dumps(outcome.get("value")) if outcome["type"] == "result" else None,
                            outcome.get("message"), run_id))
            self.transition(run_id, Status.COMPLETED if outcome["type"] == "result" else Status.FAILED)
        except asyncio.CancelledError:
            if process:
                await self._stop(process, owner)
            record = default_store().get_execution(run_id)
            if record.status != Status.CANCELLING:
                with state.connect() as db:
                    db.execute("UPDATE operations SET error=? WHERE id=?", (_WORKER_STOPPED, run_id))
            self.transition(run_id, Status.CANCELLED if record.status == Status.CANCELLING else Status.INTERRUPTED)
            raise
        except Exception as exc:
            if process:
                await self._stop(process, owner)
            with state.connect() as db:
                db.execute("UPDATE operations SET error=?,question=NULL WHERE id=?", (str(exc), run_id))
            self.transition(run_id, Status.FAILED)
        finally:
            if waiter:
                await asyncio.shield(waiter)
            if process:
                for stream in (process.stdin, process.stdout):
                    try:
                        stream.close()
                    except OSError:
                        pass
            io_pool.shutdown(wait=False, cancel_futures=True)
            self.processes.pop(run_id, None)
            with state.connect() as db:
                db.execute("UPDATE operations SET question=NULL WHERE id=?", (run_id,))

    async def _answer_host(self, process, instance, app, event):
        """A host call of the running operation (``host_calls``), answered on its stdin."""
        from .host_calls import handle
        reply = {"request_id": event.get("request_id")}
        try:
            reply["result"] = await asyncio.to_thread(handle, instance, app, event.get("method"), event.get("params"))
        except Exception as exc:  # noqa: BLE001 — the backend hears why and decides
            reply["error"] = str(exc) or type(exc).__name__
        await asyncio.to_thread(self._send, process, reply)

    #: Runners kept ready per application: enough for a page that asks for a
    #: few things at once, few enough that an idle application costs little.
    READY = 2
    #: Ready runners of all applications together; each holds Python, the
    #: framework and a backend, about 137 MB.
    READY_TOTAL = 6
    #: How long an application no window shows keeps its ready runners after
    #: its last use: a window closed and opened again finds them.
    KEPT_SECONDS = 300.0

    @staticmethod
    def _ready_key(app, executable) -> tuple:
        return (str(executable), app["path"], app["digest"], app["backend"]["entry"])

    @staticmethod
    def _runner_args(app, executable, *, warm: bool = False) -> dict:
        env = dict(os.environ)
        # Load only the installed framework package, not arbitrary project
        # directories inherited through PYTHONPATH.
        import openprogram
        env["PYTHONPATH"] = str(Path(openprogram.__file__).resolve().parent.parent)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if warm:
            env["OPENPROGRAM_APPLICATION_WARM"] = json.dumps({"root": app["path"], "entry": app["backend"]["entry"]})
        # UTF-8 mode: the messages, and the files a backend opens, are not in
        # the Windows ANSI code page.
        return {"args": [str(executable), "-X", "utf8", "-m", "openprogram.programs._host.ui.runner"],
                "stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL,
                "cwd": app["path"], "env": env}

    def _take_ready(self, app, executable):
        """A ready runner for this exact application version, or None.
        Runners for an older version, or that died, are stopped."""
        key = self._ready_key(app, executable)
        ready = self.ready.get(app["id"], [])
        while ready:
            ready_key, process, owner = ready.pop(0)
            if ready_key == key and process.poll() is None:
                return process, owner
            self._discard(process, owner)
        return None

    def _refill(self, app, executable):
        from openprogram.host._platform.process_ownership import ProcessTreeOwner
        key = self._ready_key(app, executable)
        ready = self.ready[app["id"]] = self.ready.pop(app["id"], [])
        for stale in [item for item in ready if item[0] != key or item[1].poll() is not None]:
            ready.remove(stale)
            self._discard(stale[1], stale[2])
        while len(ready) < self.READY:
            while sum(map(len, self.ready.values())) >= self.READY_TOTAL:
                self._take_back(app["id"])
            owner = ProcessTreeOwner()
            try:
                process = owner.popen(**self._runner_args(app, executable, warm=True))
            except OSError:
                return
            ready.append((key, process, owner))

    def shown_by(self, window, applications):
        """``window`` shows ``applications`` and no others; without a window an application's time starts now."""
        for app_id in windows.show(window, applications):
            self.used[app_id] = asyncio.get_running_loop().time()
        self._drop_unused()

    def _take_back(self, for_app_id: str):
        """Stop one ready runner of another application: of those with the most, the one used longest ago."""
        app_id = max((each for each in self.ready if each != for_app_id), key=lambda each: len(self.ready[each]))
        _, process, owner = self.ready[app_id].pop()
        self._discard(process, owner)

    def in_use(self, app_id: str):
        """``app_id`` is used now; its ready runners stay for KEPT_SECONDS more, or while a window shows it."""
        self.used[app_id] = asyncio.get_running_loop().time()
        self._drop_unused()

    def _drop_unused(self):
        loop = asyncio.get_running_loop()
        if self.unused_timer is not None:
            self.unused_timer.cancel()
            self.unused_timer = None
        ends = {app_id: self.used.get(app_id, 0.0) + self.KEPT_SECONDS
                for app_id in self.ready.keys() - windows.shown()}
        for app_id in [each for each, end in ends.items() if end <= loop.time()]:
            del ends[app_id]
            self.drop_ready(app_id)
        if ends:
            self.unused_timer = loop.call_at(min(ends.values()), self._drop_unused)

    @staticmethod
    def _discard(process, owner):
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            owner.terminate()
        except Exception:  # noqa: BLE001  it is already gone
            _log.debug("application runner owner not terminated", exc_info=True)
        import threading
        threading.Thread(target=process.wait, daemon=True, name="application-runner-reap").start()

    def prepare_soon(self, app: dict):
        task = asyncio.create_task(self.prepare(app))
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    async def prepare(self, app: dict):
        """Have runners ready for an application a window just opened."""
        if not app.get("backend") or len(self.ready.get(app["id"], [])) >= self.READY:
            return
        try:
            executable = await asyncio.to_thread(catalog.ensure_environment, app)
        except ValueError:
            return  # the first operation reports why
        self._refill(app, executable)
        self.in_use(app["id"])

    def drop_ready(self, app_id: str | None = None):
        """Stop the ready runners of one application, or of all."""
        for key in [app_id] if app_id else list(self.ready):
            self.used.pop(key, None)
            for _, process, owner in self.ready.pop(key, []):
                self._discard(process, owner)

    @staticmethod
    def _send(process, value):
        process.stdin.write((json.dumps(value) + "\n").encode())
        process.stdin.flush()

    async def _stop(self, process, owner):
        # The leader may have exited while descendants still own stdout.
        await asyncio.to_thread(owner.terminate)
        await asyncio.to_thread(process.wait)

    async def _interrupt(self, task):
        # Every caller shares one cancellation. Shield the wait from a client
        # disconnect; neither repeated requests nor shutdown may cancel cleanup.
        if not task.done() and not task.cancelling():
            task.cancel()
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))

    async def cancel(self, run_id: str):
        self.describe(run_id)
        if run_id in self.tasks:
            self.transition(run_id, Status.CANCELLING)
            task = self.tasks[run_id]
            await self._interrupt(task)
            self.transition(run_id, Status.CANCELLED)
            with state.connect() as db:
                db.execute("UPDATE operations SET question=NULL WHERE id=?", (run_id,))
        return self.describe(run_id)

    async def answer(self, run_id: str, request_id: str, answer):
        async with self.lock:
            run = self.describe(run_id)
            question = run["question"]
            process = self.processes.get(run_id)
            if run["status"] != Status.RUNNING.value or not question or question["request_id"] != request_id or process is None:
                raise ValueError("question is no longer waiting")
            await asyncio.to_thread(self._send, process, {"request_id": request_id, "answer": answer})
            with state.connect() as db:
                db.execute("UPDATE operations SET question=NULL WHERE id=?", (run_id,))
            return self.describe(run_id)

    async def revoke(self, app_id: str):
        from . import audio
        await asyncio.to_thread(audio.cancel_application, app_id)
        self.drop_ready(app_id)
        for run_id in list(self.tasks):
            run = self.describe(run_id)
            if state.get_instance(run["instance_id"])["app_id"] == app_id:
                await self.cancel(run_id)

    async def close(self):
        self.drop_ready()
        self._drop_unused()
        run_ids = list(self.tasks)
        tasks = list(self.tasks.values())
        await asyncio.gather(*(self._interrupt(task) for task in tasks))
        for run_id in run_ids:
            self.transition(run_id, Status.INTERRUPTED)

    def recover(self):
        with state.connect() as db:
            ids = [r[0] for r in db.execute("SELECT id FROM operations")]
        for run_id in ids:
            record = default_store().get_execution(run_id)
            if record and record.status not in TERMINAL_EXECUTION_STATUSES:
                if record.current_attempt_id:
                    # No restart continues an application run.
                    self.control.recover_owner_loss(run_id, continuable=False)
                else:
                    self.transition(run_id, Status.CANCELLED if record.status == Status.CANCELLING else Status.INTERRUPTED)
                with state.connect() as db:
                    db.execute("UPDATE operations SET question=NULL,error=? WHERE id=?", (_WORKER_STOPPED, run_id))
