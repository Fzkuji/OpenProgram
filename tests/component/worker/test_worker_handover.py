"""A worker's successor prepares while it serves, and only the lock makes it the worker."""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from openprogram.host.worker import paths
from openprogram.host.worker.lock import WorkerLock
from openprogram.operations.worker import handover, lifecycle, services


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "state_dir", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def predecessor(state):
    """A process that holds the lock as the running worker does, until it is told to stop."""
    process = subprocess.Popen([sys.executable, "-c", textwrap.dedent(f"""
        import os, pathlib, signal, sys, time
        from openprogram.host.worker import paths
        paths.state_dir = lambda: pathlib.Path({str(state)!r})
        from openprogram.host.worker.lock import WorkerLock
        lock = WorkerLock()
        assert lock.try_acquire()
        print(os.getpid(), flush=True)
        sys.stdin.read()
        lock.release()
    """)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    # The python.exe of a Windows virtual environment is a launcher; its child holds the lock.
    process.pid = int(process.stdout.readline())
    yield process
    process.kill()
    process.wait()
    process.stdin.close()
    process.stdout.close()


def _stop(process) -> None:
    process.stdin.close()
    process.wait(timeout=30)


def _waiting(prepare=lambda: None):
    """``take_over`` on a thread; the thread, the lock and where its answer goes."""
    lock, answer = WorkerLock(), []
    assert lock.try_acquire() is False
    thread = threading.Thread(target=lambda: answer.append(handover.take_over(lock, prepare)), daemon=True)
    thread.start()
    return thread, lock, answer


def _until(condition, seconds=20.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_the_successor_prepares_first_and_takes_the_lock_when_it_is_released(predecessor):
    handover.request(predecessor.pid)
    prepared = threading.Event()
    thread, lock, answer = _waiting(lambda: (prepared.wait(20), None)[1])
    assert handover.ready_successor() is None  # still importing
    prepared.set()
    _until(lambda: handover.ready_successor() == os.getpid())
    assert answer == [] and predecessor.poll() is None

    _stop(predecessor)
    thread.join(20)

    assert answer == [True] and lock.holder_pid == os.getpid()
    assert handover.current() is None and handover.ready_successor() is None
    lock.release()


def test_what_the_old_worker_ran_until_the_end_began_before_the_successor_owned_the_profile(predecessor):
    """Startup closes the runs that began before this; the successor's process is older than some of them."""
    from openprogram.host.worker.lock import claimed_at
    from openprogram.interfaces.server.server import serving_since

    handover.request(predecessor.pid)
    thread, lock, answer = _waiting()
    _until(lambda: handover.ready_successor() is not None)
    last_run = time.time()
    _stop(predecessor)
    thread.join(20)

    assert answer == [True] and claimed_at() >= last_run and serving_since() == claimed_at()
    lock.release()


def test_a_second_worker_nobody_asked_for_does_not_wait(predecessor):
    lock = WorkerLock()
    assert lock.try_acquire() is False
    assert handover.take_over(lock, lambda: pytest.fail("it prepared")) is False


def test_a_request_for_another_workers_successor_is_not_this_ones(predecessor):
    handover.request(predecessor.pid + 1)
    lock = WorkerLock()
    assert lock.try_acquire() is False
    assert handover.take_over(lock, lambda: pytest.fail("it prepared")) is False


def test_stopping_the_worker_sends_the_successor_away(predecessor):
    """``openprogram stop`` during an update leaves nothing running."""
    handover.request(predecessor.pid)
    thread, lock, answer = _waiting()
    _until(lambda: handover.ready_successor() is not None)

    handover.withdraw()
    thread.join(20)
    _stop(predecessor)

    assert answer == [False]
    assert lock.try_acquire() is True
    lock.release()


def test_an_expired_request_is_none(predecessor, monkeypatch):
    monkeypatch.setattr(handover, "LIFETIME_SECONDS", -1.0)
    handover.request(predecessor.pid)
    assert handover.current() is None


def test_a_worker_that_takes_the_lock_first_wins(predecessor, monkeypatch):
    handover.request(predecessor.pid)
    lock = WorkerLock()
    assert lock.try_acquire() is False

    class Taken:
        holder_pid = predecessor.pid

        def try_acquire(self):
            self.holder_pid = 4242
            return False

    assert handover.take_over(Taken(), lambda: None) is False


# The process that replaces the worker --------------------------------------------


def test_without_a_worker_there_is_nothing_to_succeed(state, monkeypatch):
    monkeypatch.setattr(lifecycle, "_launch_detached", lambda *_a: pytest.fail("it started one"))
    assert lifecycle.prepare_successor(prefer_service=False) is False


def test_a_successor_that_ends_is_given_up_and_the_worker_goes_on(predecessor, monkeypatch):
    class Ended:
        pid = 0

        def poll(self):
            return 1

    monkeypatch.setattr(lifecycle, "_launch_detached", lambda *_a: (Ended(), False))
    assert lifecycle.prepare_successor(prefer_service=False) is False
    assert handover.current() is None
    assert lifecycle.current_worker_pid() == predecessor.pid


def test_the_worker_is_stopped_only_once_its_successor_waits(predecessor, monkeypatch):
    order = []
    waiting: dict = {}

    class Running:
        pid = os.getpid()

        def poll(self):
            return None

    def launch(*_a):
        order.append("start")
        waiting["thread"], waiting["lock"], waiting["answer"] = _waiting(lambda: order.append("prepare"))
        return Running(), False

    def stop(pid):
        order.append("stop")
        assert pid == predecessor.pid
        _stop(predecessor)
        return 0

    monkeypatch.setattr(lifecycle, "_launch_detached", launch)
    monkeypatch.setattr(lifecycle, "_stop_process", stop)

    assert lifecycle.restart_worker(prefer_service=False) == 0
    waiting["thread"].join(20)

    assert order == ["start", "prepare", "stop"] and waiting["answer"] == [True]
    waiting["lock"].release()


def test_a_service_that_cannot_run_two_workers_is_restarted_by_its_manager(predecessor, monkeypatch):
    monkeypatch.setattr(services, "start_successor", lambda _predecessor: 1)
    monkeypatch.setattr(services, "restart_if_installed", lambda: 7)
    monkeypatch.setattr(lifecycle, "_launch_detached", lambda *_a: pytest.fail("a worker outside the service"))
    assert lifecycle.restart_worker() == 7


def test_the_job_of_a_successor_that_does_not_take_over_is_unloaded(predecessor, monkeypatch):
    """launchd starts a job that failed again and again, beside the worker that goes on."""
    unloaded = []
    monkeypatch.setattr(services, "start_successor", lambda pid: handover.request(pid, job="next") or 0)
    monkeypatch.setattr(services, "successor_running", lambda: False)
    monkeypatch.setattr(services, "cancel_successor", unloaded.append)
    assert lifecycle.prepare_successor() is False
    assert unloaded == ["next"] and handover.on_disk() is None


def test_a_request_left_by_a_process_that_ended_is_cancelled_after_it_expired(state, monkeypatch):
    handover.request(1, job="next")
    monkeypatch.setattr(handover.time, "time", lambda: 2**40)
    unloaded = []
    monkeypatch.setattr(services, "cancel_successor", unloaded.append)
    assert handover.current() is None
    lifecycle.cancel_successor()
    assert unloaded == ["next"]


def test_the_job_that_runs_the_worker_is_not_unloaded_for_an_old_request(state, monkeypatch):
    """A computer that went down during a handover starts the worker at login under the job the request names."""
    handover.request(1, job="next")
    unloaded = []
    monkeypatch.setattr(lifecycle, "current_worker_pid", lambda: 2)
    monkeypatch.setattr(services, "cancel_successor", unloaded.append)
    lifecycle.cancel_successor()
    assert unloaded == [] and handover.on_disk() is None


def test_stopping_the_worker_withdraws_the_request_before_anything_else(state, monkeypatch):
    handover.request(1)
    seen = []
    monkeypatch.setattr(services, "stop_if_installed", lambda: seen.append(handover.current()) or 0)
    assert lifecycle.stop_worker() == 0
    assert seen == [None]


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps no ended process for its parent")
def test_a_worker_its_own_starter_stops_counts_as_stopped_before_it_is_reaped():
    """An update controller that rolls back stops the candidate it started itself."""
    from openprogram.host._platform.processes import process_alive

    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    assert process_alive(child.pid) is True
    child.kill()
    _until(lambda: not process_alive(child.pid), 10)
    assert child.returncode is None  # nobody has waited for it
    child.wait()
    child.stdin.close()


# What a waiting successor does ----------------------------------------------------


def test_preparing_only_imports_and_leaves_create_app_nothing_to_import(tmp_path):
    """The profile is another worker's while this runs, so nothing of it may be written or opened."""
    code = textwrap.dedent("""
        import os, sys, threading
        state = os.environ["OPENPROGRAM_DATA_DIR"]
        import openprogram.interfaces.cli.application
        from openprogram.operations.worker import runner
        touched = []
        def hook(event, args):
            if event in ("subprocess.Popen", "socket.connect", "socket.bind"):
                touched.append(event)
            elif event in ("open", "os.mkdir", "os.remove", "os.rename", "sqlite3.connect") and isinstance(args[0], (str, bytes)):
                # Which extra packages are installed is read by importing openprogram, like in any
                # command. Nothing else is even read: the old worker may still change it.
                if os.fsdecode(args[0]).startswith(state) and "program-dependencies" not in os.fsdecode(args[0]):
                    touched.append((event, os.fsdecode(args[0])))
        sys.addaudithook(hook)
        threads = threading.active_count()
        runner._import_what_serving_needs()
        assert touched == [], touched
        assert threading.active_count() == threads
        before = set(sys.modules)
        from openprogram.models.providers.catalog.initialization import initialize_provider_runtime
        initialize_provider_runtime()
        from openprogram.interfaces.server.server import create_app
        create_app()
        print("LEFT", len(set(sys.modules) - before), sorted(set(sys.modules) - before))
    """)
    state = tmp_path / "state"
    (tmp_path / "home").mkdir()
    state.mkdir()
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=240, env={
        **os.environ, "OPENPROGRAM_DATA_DIR": str(state), "HOME": str(tmp_path / "home")})
    assert done.returncode == 0, done.stderr[-3000:]
    left = next(line for line in done.stdout.splitlines() if line.startswith("LEFT"))
    # create_app alone imports about 1400 modules. A few small ones are fine.
    assert int(left.split()[1]) < 80, left
