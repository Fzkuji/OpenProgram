"""Foreground run-loop for the persistent worker.

The worker hosts:
  1. The webui WebSocket server (always — that's the point of the worker).
  2. Any configured channel adapters (Discord, Telegram, WeChat, ...) as
     daemon threads. Channels are optional; the worker is happy to run
     with zero channels.

Everything lives in a single asyncio loop / process so channel
broadcasts reach attached webui clients without cross-process plumbing.
"""
from __future__ import annotations

import os
import signal as _signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .lifecycle import (
    clear_pid_file,
    clear_port_file,
    write_pid_file,
    write_port_file,
)
from openprogram.host.worker.lock import WorkerLock
from . import handover
from .startup_log import worker_print


_DRAINING = threading.Event()
_DRAIN_STATE_LOCK = threading.Lock()
_ACTIVE_FLEET_WORKER_ID: str | None = None
_DRAIN_CALLBACKS: list[object] = []


def register_worker_drain_callback(cb: object) -> None:
    """Register an idempotent callback invoked when graceful drain starts."""
    if not callable(cb):
        return
    with _DRAIN_STATE_LOCK:
        if cb not in _DRAIN_CALLBACKS:
            _DRAIN_CALLBACKS.append(cb)


def is_worker_draining() -> bool:
    """Return True once graceful drain mode has been requested on this worker."""
    return _DRAINING.is_set()


def reset_worker_drain(*, clear_fleet_worker_id: bool = False) -> None:
    """Clear worker draining latches across runner, turn admission, tunnels & PTYs."""
    import logging

    global _ACTIVE_FLEET_WORKER_ID
    log = logging.getLogger(__name__)
    _DRAINING.clear()
    with _DRAIN_STATE_LOCK:
        if clear_fleet_worker_id:
            _ACTIVE_FLEET_WORKER_ID = None
    try:
        from openprogram.runtime.conversation.run_control import reset_worker_shutdown

        reset_worker_shutdown()
    except Exception:
        log.debug("reset_worker_shutdown skipped", exc_info=True)
    try:
        from openprogram.operations.mesh.port_tunnel import set_port_tunnel_draining

        set_port_tunnel_draining(False)
    except Exception:
        log.debug("set_port_tunnel_draining(False) skipped", exc_info=True)
    try:
        from openprogram.operations.mesh.pty_bridge import set_pty_draining

        set_pty_draining(False)
    except Exception:
        log.debug("set_pty_draining(False) skipped", exc_info=True)


def begin_worker_drain(fleet_worker_id: str | None = None) -> None:
    """Enter graceful drain mode and advertise draining state across server, fleet & mesh admissions."""
    import logging

    log = logging.getLogger(__name__)
    _DRAINING.set()
    with _DRAIN_STATE_LOCK:
        eff_wid = fleet_worker_id or _ACTIVE_FLEET_WORKER_ID
        callbacks = list(_DRAIN_CALLBACKS)
    try:
        from openprogram.runtime.conversation.run_control import set_worker_draining

        set_worker_draining(True)
    except Exception:
        log.debug("set_worker_draining(True) skipped", exc_info=True)
    try:
        from openprogram.operations.mesh.port_tunnel import set_port_tunnel_draining

        set_port_tunnel_draining(True)
    except Exception:
        log.debug("set_port_tunnel_draining(True) skipped", exc_info=True)
    try:
        from openprogram.operations.mesh.pty_bridge import set_pty_draining

        set_pty_draining(True)
    except Exception:
        log.debug("set_pty_draining(True) skipped", exc_info=True)
    for cb in callbacks:
        try:
            cb()  # type: ignore[operator]
        except Exception as exc:  # noqa: BLE001
            worker_print(f"worker drain callback failed: {exc}")
    if eff_wid:
        try:
            from openprogram.operations.worker.fleet import get_worker_registry

            get_worker_registry().mark_draining(eff_wid)
        except Exception as exc:  # noqa: BLE001
            worker_print(f"worker fleet drain mark failed: {exc}")


def _snapshot_active_work() -> tuple[int, int, int]:
    import logging

    log = logging.getLogger(__name__)
    turns = 0
    tunnels = 0
    ptys = 0
    try:
        from openprogram.runtime.conversation.run_control import active_turn_count

        turns = int(active_turn_count())
    except Exception:
        log.debug("active_turn_count check skipped during drain", exc_info=True)
    try:
        from openprogram.operations.mesh.port_tunnel import active_tunnel_session_count

        tunnels = int(active_tunnel_session_count())
    except Exception:
        log.debug("active_tunnel_session_count check skipped during drain", exc_info=True)
    try:
        from openprogram.operations.mesh.pty_bridge import active_pty_session_count

        ptys = int(active_pty_session_count())
    except Exception:
        log.debug("active_pty_session_count check skipped during drain", exc_info=True)
    return turns, tunnels, ptys


def drain_active_work(
    *,
    timeout_s: float | None = None,
    default_timeout_s: float = 15.0,
    fleet_worker_id: str | None = None,
) -> dict[str, object]:
    """Wait up to ``OPENPROGRAM_DRAIN_TIMEOUT_S`` for active turns, tunnels & PTYs to complete."""
    begin_worker_drain(fleet_worker_id=fleet_worker_id)
    if timeout_s is None:
        raw_env = os.environ.get("OPENPROGRAM_DRAIN_TIMEOUT_S", "").strip()
        try:
            budget = float(raw_env) if raw_env else float(default_timeout_s)
        except ValueError:
            budget = float(default_timeout_s)
    else:
        budget = float(timeout_s)
    budget = max(0.0, min(300.0, budget))

    started = time.monotonic()
    deadline = started + budget
    turns, tunnels, ptys = _snapshot_active_work()
    while (turns > 0 or tunnels > 0 or ptys > 0) and time.monotonic() < deadline:
        time.sleep(min(0.1, max(0.01, deadline - time.monotonic())))
        turns, tunnels, ptys = _snapshot_active_work()

    elapsed = round(max(0.0, time.monotonic() - started), 3)
    return {
        "draining": True,
        "drained": (turns == 0 and tunnels == 0 and ptys == 0),
        "elapsed_s": elapsed,
        "remaining_turns": turns,
        "remaining_tunnels": tunnels,
        "remaining_ptys": ptys,
    }


def _settle_web_port() -> int | None:
    """The port this worker will listen on, or None when it cannot have one.

    Runs right after the lock is taken, so this worker is the profile's only
    one and a holder of the port is somebody else: another program, or
    another account's worker. A port the profile chose moves to the next free
    one (the App follows the record); a port the user set is refused with the
    holder named, never swapped silently for another.
    """
    from .lifecycle import claim_worker_port
    from openprogram.host.worker.ports import describe_port_owner, port_bindable

    try:
        port, setting = claim_worker_port()
        if port_bindable(port):
            return port
        owner = describe_port_owner(port)
        holder = owner.detail if owner is not None else "another program or account"
        if setting is not None:
            worker_print(
                f"port {port} (set by {setting}) is in use by {holder}. "
                f"Exiting: quit that program or set another port."
            )
            return None
        moved, _ = claim_worker_port(held=port)
    except OSError as exc:
        worker_print(f"no port to listen on: {exc}. Exiting.")
        return None
    worker_print(f"port {port} is in use by {holder}; this profile now uses port {moved}.")
    return moved


class _ChannelSupervisor:
    """Keeps one adapter thread per enabled, configured (channel, account).

    Accounts change while the worker runs: an account linked after start
    (``openprogram channels setup``, the Web UI's QR login) must start
    receiving without a worker restart, a re-login replaces a stopped
    adapter, and a disabled or removed account stops. ``sync`` reconciles
    the running set with the account files; a watcher thread calls it when
    they change and keeps the running marks the status endpoint reads.

    It wakes on the ``channels`` topic (an account written in this process,
    an adapter that stopped, ended or is reconnecting) and on file events
    under ``<state>/channels`` for ``account.json`` and ``credentials.json``
    (:data:`FILES_TOPIC`: the CLI's ``openprogram channels setup``). It
    looks again every :data:`RESYNC_S` in case an event was lost, every
    :data:`POLL_S` where file events cannot be had, and retries an adapter
    that failed to start after :data:`RETRY_S`, doubling up to the resync.
    An adapter thread says when it ends (:func:`_safe_run_channel`), so a
    running adapter's mark is set once when it starts and cleared when it
    ends; nothing wakes on a timer to look at the threads.
    """

    FILES_TOPIC = "channels.files"
    POLL_S = 5.0
    RESYNC_S = 300.0
    RETRY_S = 5.0

    def __init__(self) -> None:
        self.stop = threading.Event()
        self._lock = threading.Lock()
        # label -> (thread, its own stop event, credentials stamp)
        self._running: dict[str, tuple[threading.Thread, threading.Event, float]] = {}
        self._adapters: dict[str, object] = {}
        self._reported: dict[str, str] = {}
        #: Whether the last sync could not build an adapter it should run.
        self.init_failed = False
        self._listener = None
        #: Labels whose running mark is set.
        self._marked: set[str] = set()
        #: label -> set by its adapter thread as it ends.
        self._ended: dict[str, threading.Event] = {}

    def threads(self) -> list[tuple[str, threading.Thread]]:
        with self._lock:
            return [(label, entry[0]) for label, entry in self._running.items()]

    def threads_holding_work(self) -> list[tuple[str, threading.Thread]]:
        """The adapter threads a stopping worker waits for.

        One inside a long poll holds nothing: it ends with the process, and
        what the platform would have answered is handed out after the restart.
        """
        with self._lock:
            return [(label, entry[0]) for label, entry in self._running.items()
                    if not getattr(self._adapters.get(label), "awaiting_platform", False)]

    def _report(self, label: str, message: str) -> None:
        # Say each skip once, not every sync.
        if self._reported.get(label) != message:
            self._reported[label] = message
            print(f"[{label}] {message}")

    def sync(self) -> list[str]:
        """Start what should run and stop what shouldn't; return started labels."""
        try:
            from openprogram.interfaces.channels import _heartbeats
            from openprogram.interfaces.channels import accounts as _accounts
            from openprogram.interfaces.channels import build_channel, list_status
            rows = list_status()
        except Exception:  # noqa: BLE001
            self.init_failed = True
            return []
        self.init_failed = False
        started: list[str] = []
        wanted: set[str] = set()
        with self._lock:
            for row in rows:
                channel = row["platform"]
                account_id = row["account_id"]
                label = f"{channel}:{account_id}"
                if not row.get("enabled"):
                    self._report(label, "disabled — skipped.")
                    continue
                if not row.get("configured"):
                    self._report(label, "credentials missing — skipped.")
                    continue
                if not row.get("implemented"):
                    self._report(label, "no implementation — skipped.")
                    continue
                wanted.add(label)
                try:
                    stamp = _accounts.account_credentials_path(channel, account_id).stat().st_mtime
                except OSError:
                    stamp = 0.0
                current = self._running.get(label)
                if current is not None:
                    thread, _own_stop, old_stamp = current
                    # A stopped adapter (expired login) restarts only after
                    # new credentials arrive, not in a loop.
                    if self._live(label, thread) or stamp == old_stamp:
                        continue
                try:
                    ch = build_channel(channel, account_id)
                    if ch is None:
                        continue
                except Exception as e:  # noqa: BLE001
                    self._report(label, f"init failed: {type(e).__name__}: {e}")
                    self.init_failed = True
                    _heartbeats.record_stop(channel, account_id, _heartbeats.STOP_FAILED)
                    continue
                own_stop = threading.Event()
                ended = threading.Event()
                thread = threading.Thread(
                    target=_safe_run_channel,
                    args=(label, ch, own_stop, ended),
                    daemon=True,
                    name=f"channel-{channel}-{account_id}",
                )
                _heartbeats.clear_stop(channel, account_id)
                thread.start()
                self._running[label] = (thread, own_stop, stamp)
                self._ended[label] = ended
                self._adapters[label] = ch
                self._reported.pop(label, None)
                started.append(label)
            for label in [k for k in self._running if k not in wanted]:
                _thread, own_stop, _stamp = self._running.pop(label)
                self._ended.pop(label, None)
                self._adapters.pop(label, None)
                own_stop.set()
                print(f"[{label}] stopped — account disabled or removed.")
        return started

    def shutdown(self) -> None:
        self.stop.set()
        if self._listener is not None:
            self._listener.wake()
        with self._lock:
            for _thread, own_stop, _stamp in self._running.values():
                own_stop.set()

    def _live(self, label: str, thread: threading.Thread) -> bool:
        ended = self._ended.get(label)
        return thread.is_alive() and not (ended is not None and ended.is_set())

    def mark_running(self) -> None:
        """Set the running mark of each live adapter once and clear the
        mark of one whose thread ended or that no longer runs."""
        from openprogram.interfaces.channels._heartbeats import clear, heartbeat

        live = {label for label, thread in self.threads() if self._live(label, thread)}
        with self._lock:
            marked = self._marked
            self._marked = set(live)
        for label in live - marked:
            channel, _, account = label.partition(":")
            heartbeat(channel, account or "default")
        for label in marked - live:
            channel, _, account = label.partition(":")
            clear(channel, account or "default")

    def start_watcher(self) -> threading.Thread:
        from openprogram.host._platform import changes
        from openprogram.state.paths import get_state_dir

        changes.watch(get_state_dir() / "channels", self.FILES_TOPIC, recursive=True,
                      names={"account.json", "credentials.json"})
        self._listener = listener = changes.listen(self.FILES_TOPIC)
        watcher: threading.Thread | None = None

        def on_channels(_keys: tuple[str, ...]) -> None:
            # Not for the marks this loop sets itself.
            if threading.current_thread() is not watcher:
                listener.wake()

        def _loop() -> None:
            retry = self.RETRY_S
            unsubscribe = changes.subscribe("channels", on_channels)
            try:
                while not self.stop.is_set():
                    due = time.time() + retry if self.init_failed else None
                    changes.wait_for(listener, resync=self.RESYNC_S, poll=self.POLL_S, due=due)
                    if self.stop.is_set():
                        break
                    for label in self.sync():
                        worker_print(f"channels: started {label}")
                    retry = min(retry * 2, self.RESYNC_S) if self.init_failed else self.RETRY_S
                    self.mark_running()
            finally:
                unsubscribe()

        # Mark the adapters the first sync started, so a status query right
        # after startup already sees them.
        self.mark_running()
        watcher = threading.Thread(
            target=_loop, name="channel-supervisor", daemon=True,
        )
        watcher.start()
        return watcher


def _safe_run_channel(label: str, channel, stop: threading.Event,
                      ended: threading.Event | None = None) -> None:
    from openprogram.interfaces.channels import _heartbeats

    platform, _, account_id = label.partition(":")
    try:
        # run_forever = 崩溃自动退避重连 (base.Channel); 正常 return 表示
        # adapter 永久停止 (凭据失效等), 不再重启.
        channel.run_forever(stop)
        if not stop.is_set():
            _heartbeats.record_stop(platform, account_id, _heartbeats.STOP_SIGNED_OUT)
    except Exception as e:  # noqa: BLE001
        _heartbeats.record_stop(platform, account_id, _heartbeats.STOP_FAILED)
        import traceback
        print(f"[{label}] crashed: {type(e).__name__}: {e}")
        print("".join(traceback.format_exception(type(e), e, e.__traceback__)))
    finally:
        # The thread is ending: the supervisor clears its running mark now
        # instead of finding the dead thread on a timer.
        if ended is not None:
            ended.set()
        from openprogram.host._platform import changes
        changes.signal("channels", label)


# How long a thread may keep the interpreter before another is let in. The
# Worker answers every request and socket on one event-loop thread while
# worker threads parse, index and encode; at Python's default 5 ms the loop
# waited about that long behind each busy thread on every wake-up (8 busy
# threads: 68 ms median, 179 ms at p95, against 8 ms and 20 ms at 0.5 ms),
# for a few percent of the threads' throughput.
_THREAD_SWITCH_INTERVAL_S = 0.0005
# Windows waits for the interpreter in whole milliseconds (CPython's
# ``PyCOND_TIMEDWAIT`` divides the microseconds by 1000), so half a
# millisecond is a wait of zero: every waiting thread spins on a core and
# asks for the interpreter at once, and the thread that has it gives it up
# at its next check, however little it has done. The event loop then loses
# the interpreter at every step while anything else computes. One
# millisecond is the shortest wait Windows can make; the fine system timer
# (``host._platform.timer_resolution``) keeps it from becoming 15.6 ms.
_THREAD_SWITCH_INTERVAL_WINDOWS_S = 0.001


def thread_switch_interval(platform: str | None = None) -> float:
    """How long a thread keeps the interpreter here before another is let in."""
    if (platform or sys.platform) == "win32":
        return _THREAD_SWITCH_INTERVAL_WINDOWS_S
    return _THREAD_SWITCH_INTERVAL_S


def _shorten_thread_switch_interval() -> None:
    try:
        sys.setswitchinterval(thread_switch_interval())
    except (ValueError, OSError):  # never a reason not to start
        pass


def _raise_open_file_limit() -> None:
    """Lift the soft open-file limit toward the hard one.

    launchd starts the worker with a soft limit of 256. Directory size
    scans, the file tree, sockets and session stores share that budget,
    and running out makes every later open fail (a project.json included).
    macOS rejects a soft limit above OPEN_MAX (10240) even when the hard
    limit is unlimited.
    """
    try:
        import resource
    except ImportError:  # Windows
        return
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = 10240 if hard == resource.RLIM_INFINITY else min(hard, 10240)
    if soft == resource.RLIM_INFINITY or soft >= target:
        return
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ValueError, OSError) as exc:
        worker_print(f"open-file limit stays at {soft}: {exc}")


_STABLE_SERVICE_SECONDS = 60
_HEALTHY_START_POLLS = 60


def _clear_boot_attempts() -> None:
    """Forget this version's start records, so they count abnormal ends only."""
    from openprogram.host._platform import runtime_layout as layout
    from openprogram.operations.self_update.versions import store

    runtime = layout.current_runtime()
    if runtime is not None:
        store.clear_attempts(runtime.layout, runtime.version)


def _clear_boot_attempts_while_serving() -> None:
    """A version that has served for 10 minutes has not failed to start, and it goes on not failing."""
    from openprogram.host._platform import runtime_layout as layout

    if not layout.managed():
        return

    def clear_periodically() -> None:
        while True:
            time.sleep(_STABLE_SERVICE_SECONDS)
            try:
                _clear_boot_attempts()
            except Exception as exc:  # noqa: BLE001 - the next pass tries again.
                worker_print(f"start records were not cleared: {exc}")

    threading.Thread(target=clear_periodically, daemon=True, name="boot-attempts").start()


def _start_reached_the_lock() -> None:
    """Take back the launcher's record of this start: the version's code loads.

    Whether it is refused, waits for its turn or serves, it has not ended
    abnormally. A worker that serves is recorded by :func:`_serving_begins`.
    """
    from openprogram.host._platform import runtime_layout as layout
    from openprogram.operations.self_update.versions import store

    runtime = layout.current_runtime()
    if runtime is not None:
        store.forget_last_attempt(runtime.layout, runtime.version)


def _serving_begins() -> None:
    from openprogram.host._platform import runtime_layout as layout
    from openprogram.operations.self_update.versions import store

    runtime = layout.current_runtime()
    if runtime is not None:
        store.serving_begins(runtime.layout, runtime.version)


def _remember_worker_environment() -> None:
    """What the controller gives a worker it starts where no service does."""
    from openprogram.operations.self_update.delivery.controller import save_worker_environment
    from openprogram.host._platform import runtime_layout as layout

    if layout.managed() and not trial_mode():
        try:
            save_worker_environment()
        except (OSError, ValueError) as exc:
            worker_print(f"worker environment not saved: {exc}")


def _register_install() -> None:
    """List this install among the version store's users (``versions/users.py``), and the version it runs.

    An install from before the list existed is added on its first start, so
    the last uninstaller knows the store is no longer needed.
    """
    from openprogram.host._platform import served_version
    from openprogram.operations.self_update.versions import users

    if trial_mode():
        return
    try:
        users.register_running_install()
        served_version.note_running()
    except (OSError, ValueError) as exc:
        worker_print(f"this start is not recorded in the version store: {exc}")


def _refresh_login_item() -> None:
    """Keep the login job naming the launcher that picks the current version.

    The App starts its worker itself and an update moves the version and the
    App beside it, so the worker brings the job up to date each time it
    starts; launchd starts it at the next login.
    """
    if trial_mode() or sys.platform != "darwin":
        return

    def refresh() -> None:
        from openprogram.operations.worker.services import launchd
        try:
            if launchd.refresh_login_item():
                worker_print("login item updated")
        except Exception as exc:  # noqa: BLE001 - the worker runs either way
            worker_print(f"login item not updated: {type(exc).__name__}: {exc}")

    threading.Thread(target=refresh, daemon=True, name="login-item").start()


def trial_mode() -> bool:
    """Whether this worker is a candidate version's trial.

    A trial runs on a sanitized copy of the owner's data, on its own port, so
    nothing it does may reach the outside or repeat live work. The Web server,
    the runtime, the tools, the job runner and startup recovery still run,
    because their code is what the trial is for. These do not start: the
    scheduler and cron ticker, the always-on ticker, channels, MCP servers,
    the release and plugin update checks, service installation, the
    self-update recovery sweep, the idle-session watcher, the nightly
    reorganizer, the daily tool output collection, config hooks, the
    subscription catalog refresher and the Programs watcher.
    """
    return os.environ.get("OPENPROGRAM_TRIAL", "").strip() == "1"


def _clean_finished_updates() -> None:
    """Remove what finished updates left: sealed versions, or staged payloads.

    Versions go in the background: one pass can have hundreds of thousands of
    files to delete, and channels and schedules start after this.
    """
    from openprogram.operations.self_update.store import SelfUpdateStore
    from openprogram.operations.self_update.versions import retention
    from openprogram.host._platform.runtime_layout import current_runtime
    from openprogram.state.paths import get_state_dir

    runtime = current_runtime()
    if runtime is not None:
        state_dir = get_state_dir()

        def remove_old_versions() -> None:
            try:
                retention.run(runtime.layout, state_dir)
            except Exception as exc:  # noqa: BLE001 - the next start tries again.
                worker_print(f"old versions were not removed: {type(exc).__name__}: {exc}")

        threading.Thread(target=remove_old_versions, daemon=True, name="version-cleanup").start()
        return
    pruned = SelfUpdateStore().prune_payloads()
    if pruned:
        worker_print(f"self-update: removed the payloads of {len({p.parent for p in pruned})} finished updates")


def _answers_healthz(port: int) -> bool:
    import urllib.error
    import urllib.request

    # No proxy: this is our own loopback listener.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def _settle_managed_version(port: int) -> None:
    """After a healthy start: adopt a version move and report direct edits."""
    from openprogram.operations.self_update.control import undo
    from openprogram.operations.self_update.delivery import owner_notice
    from openprogram.host._platform import runtime_layout as layout
    from openprogram.operations.self_update.versions import unapplied

    runtime = layout.current_runtime()
    if runtime is None or trial_mode():
        return
    for _ in range(_HEALTHY_START_POLLS):
        if _answers_healthz(port):
            break
        time.sleep(1.0)
    else:
        return
    try:
        moved = undo.reconcile_manual_move(runtime.layout, runtime.version, tell=owner_notice.tell)
        if moved is not None:
            worker_print(f"version: adopted {moved.version}")
    except Exception as exc:  # noqa: BLE001
        worker_print(f"version move could not be adopted: {exc}")
    try:
        files = unapplied.report_pending(runtime.layout, owner_notice.tell)
        if files:
            worker_print(f"version: {files} directly edited file(s) were set aside")
    except Exception as exc:  # noqa: BLE001
        worker_print(f"direct edits could not be reported: {exc}")


#: The stop request file was written (``request_stop``).
_STOP_TOPIC = "worker.stop"
#: Where file events cannot be had, the request file is read this often, so
#: the shutdown fits in the five seconds ``stop_worker`` waits before it kills.
_STOP_POLL_SECONDS = 0.25
#: How long the main thread waits at a time. A signal interrupts a blocking
#: wait on POSIX, so there it only has to look in case an event was lost; on
#: Windows a lock wait does not return for Ctrl-C, so it wakes every second
#: to let the interrupt through.
_STOP_WAKE_SECONDS = 1.0 if sys.platform == "win32" else 300.0


#: SIGBREAK is Ctrl-Break in a Windows console; it exists only there.
_STOP_SIGNALS = ("SIGTERM", "SIGBREAK")


def _set_stop_signals(handler) -> None:
    for name in _STOP_SIGNALS:
        number = getattr(_signal, name, None)
        if number is None:
            continue
        try:
            _signal.signal(number, handler)
        except (ValueError, OSError):
            pass


def _ignore_stop_signals() -> None:
    # A handler that does nothing, not SIG_IGN: a child process inherits that.
    _set_stop_signals(lambda _signum, _frame: None)


def _stop_on_signals() -> None:
    """The first stop signal raises ``KeyboardInterrupt``; later ones do nothing.

    ``launchctl`` and ``worker stop`` can both send one. The second used to
    raise out of the shutdown itself, up to closing the search index at exit.
    A shutdown that hangs is ended by the sender's SIGKILL.
    """

    def stop(_signum, _frame):
        _ignore_stop_signals()
        raise KeyboardInterrupt

    _set_stop_signals(stop)


def _wait_for_stop(wait=None) -> None:
    """Hold the main thread until the worker is asked to stop.

    A signal raises ``KeyboardInterrupt`` out of the wait. A stop request
    file does the same where no signal can be sent (``request_stop``): its
    file event wakes the wait at once (``host/_platform/changes``), and
    without file events it is read every :data:`_STOP_POLL_SECONDS`.
    ``wait(listener)`` replaces the wait in tests.
    """
    from openprogram.host._platform import changes

    from .lifecycle import stop_requested
    from openprogram.host.worker.paths import stop_request_path

    request = stop_request_path()
    changes.watch(request.parent, _STOP_TOPIC, names={request.name})
    if wait is None:
        def wait(listener):
            return changes.wait_for(listener, resync=_STOP_WAKE_SECONDS, poll=_STOP_POLL_SECONDS)
    with changes.listen(_STOP_TOPIC) as listener:
        while True:
            if stop_requested():
                raise KeyboardInterrupt
            wait(listener)


def _import_what_serving_needs() -> None:
    """Load what stands between taking the lock and the first answers: modules, the
    tokenizer and the libraries a first turn uses.

    The worker this one replaces still owns the profile (``handover``), so
    nothing of the profile's may be opened here.
    """
    import openprogram.interfaces.channels  # noqa: F401
    import openprogram.interfaces.speech  # noqa: F401
    from openprogram.interfaces.server import prewarm

    prewarm.import_server()
    prewarm.run((prewarm.turn_modules, prewarm.computer_use_frameworks))
    from openprogram.runtime.context.token_accounting.tokens import load_encoding

    load_encoding()


#: The module whose Goal continuations wait out a delay in their own threads.
_GOAL_CONTINUATIONS = "openprogram.programs.tools.planning.goal.chat"


def _announce_stop(continuations_timeout: float = 1.0) -> None:
    """Tell what runs in the Worker's threads that it is stopping, before anything is let go.

    Passes over many items end at their next one (``host/_platform/stopping``),
    the Utility host's processes end and who waits for them is answered,
    and a failed Goal turn's continuation still waiting out its delay is
    stopped instead of resuming the Goal after the Worker let go of it. The
    Goal module is not imported for this: if it was never loaded, no
    continuation waits.
    """
    from openprogram.host._platform import stopping

    stopping.begin()
    _utility_host("begin_stop")
    goals = sys.modules.get(_GOAL_CONTINUATIONS)
    stop_waiting = getattr(goals, "stop_waiting_continuations", None)
    if stop_waiting is not None:
        try:
            stop_waiting(timeout=continuations_timeout)
        except Exception as exc:  # noqa: BLE001 - the stop goes on
            worker_print(f"goal continuations not stopped: {exc}")


def _utility_host(step: str) -> None:
    """Take ``step`` of ending the Utility host, when this process has loaded it."""
    service = sys.modules.get("openprogram.operations.utility_host.service")
    if service is None:
        return
    try:
        getattr(service, step)()
    except Exception as exc:  # noqa: BLE001 - the stop goes on
        worker_print(f"utility host {step}: {exc}")


#: Once the worker has saved everything and let the profile go, what is
#: still running in its threads gets this long before the process ends anyway.
EXIT_GRACE_SECONDS = 2.0
#: An item that must not be cut in half (``host/_platform/stopping``: one
#: imported conversation, created, written and recorded) gets this long more.
ITEM_GRACE_SECONDS = 1.0


def _run_parallel_shutdown_steps(
    steps: list[tuple[str, Any]],
    *,
    timeout_s: float = 2.5,
) -> None:
    """Run independent daemon/watcher teardown hooks concurrently under one shared deadline."""
    if not steps:
        return
    threads: list[tuple[str, threading.Thread]] = []
    for label, fn in steps:
        def _target(_label: str = label, _fn: Any = fn) -> None:
            try:
                _fn()
            except Exception as exc:  # noqa: BLE001
                worker_print(f"shutdown step {_label} failed: {exc}")

        t = threading.Thread(target=_target, daemon=True, name=f"shutdown-{label}")
        t.start()
        threads.append((label, t))
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    for _label, t in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        t.join(timeout=remaining)


def _stop_web_server_and_wait_port_free(port: int, *, timeout: float = 6.0) -> bool:
    """Stop uvicorn and ensure its listening TCP socket is closed before releasing worker.lock."""
    from openprogram.host.worker.ports import port_bindable
    from openprogram.interfaces.server import server as server_mod

    had_server = (
        getattr(server_mod, "_server_thread", None) is not None
        or getattr(server_mod, "_uvicorn_server", None) is not None
    )
    bind_host = (
        getattr(getattr(server_mod, "_owner_auth_state", None), "bind_host", None)
        or "127.0.0.1"
    )
    stopped = server_mod.stop_server(timeout=timeout)
    if not had_server:
        return True
    if not stopped:
        uv_srv = getattr(server_mod, "_uvicorn_server", None)
        uv_loop = getattr(server_mod, "_loop", None)
        if uv_srv is not None:
            uv_srv.force_exit = True
            if uv_loop is not None and not uv_loop.is_closed():
                def _close_listeners() -> None:
                    import logging as _logging

                    for srv in list(getattr(uv_srv, "servers", None) or ()):
                        try:
                            srv.close()
                        except Exception:
                            _logging.getLogger(__name__).debug("listener socket close failed", exc_info=True)

                try:
                    uv_loop.call_soon_threadsafe(_close_listeners)
                except RuntimeError:
                    pass
        thread = getattr(server_mod, "_server_thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    check_host = "127.0.0.1" if bind_host in ("0.0.0.0", "::", "") else str(bind_host)
    port_deadline = time.monotonic() + 3.0
    while time.monotonic() < port_deadline:
        if port_bindable(port, host=check_host):
            return True
        time.sleep(0.05)
    thread = getattr(server_mod, "_server_thread", None)
    if thread is None or not thread.is_alive():
        return True
    return port_bindable(port, host=check_host)


def _flush_durable_state_before_unlock() -> None:
    """Close the conversations' records and end the event log's queue while worker.lock is held.

    A record that is closed is on disk, its row in the catalog is current, and
    the next start has nothing to look at.
    """
    try:
        from openprogram.state.store.record import close_all

        close_all()
    except Exception as exc:  # noqa: BLE001
        worker_print(f"closing the conversations skipped: {exc}")
    try:
        from openprogram.runtime.events.event_log import stop_async_writer

        stop_async_writer(timeout=2.0)
    except Exception as exc:  # noqa: BLE001
        worker_print(f"event log flush skipped: {exc}")


def _exit_holding_wedged_port(lock: WorkerLock) -> None:
    """Terminate when a wedged server thread still holds the TCP port so kernel closes port and lock together."""
    fh = getattr(lock, "_fh", None)
    if fh is not None:
        try:
            fh.seek(0)
            fh.truncate()
            fh.flush()
        except OSError:
            pass
    worker_print("server socket still held after shutdown timeout; exiting so kernel releases port and lock together")
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        os._exit(0)


def _bound_exit(grace: float | None = None, *, item_grace: float | None = None,
                exit=os._exit) -> threading.Thread:
    """End the process ``grace`` seconds from now if it has not ended by then.

    Python joins every pool thread (``asyncio.to_thread``) before it exits,
    so a pass still running in one held a stopped worker for minutes, until
    whoever stopped it killed it. Passes stop at their next item once the
    worker stops (``stopping.requested``); this is the backstop for what
    did not. It waits up to ``item_grace`` for an item in progress: an
    import cut off is made whole again by the next pass (each conversation is one
    transaction), but one that is done is not written again. What is
    still running is named in the log with what it is doing.
    """
    grace = EXIT_GRACE_SECONDS if grace is None else grace
    item_grace = ITEM_GRACE_SECONDS if item_grace is None else item_grace

    def end() -> None:
        from concurrent.futures import thread as _pool

        from openprogram.host._platform import stopping

        time.sleep(grace)
        unfinished = stopping.wait_for_items(item_grace)
        me = threading.current_thread()
        joined_at_exit = set(getattr(_pool, "_threads_queues", {}))  # the pool threads Python waits for
        frames = sys._current_frames()
        left = []
        for t in threading.enumerate():
            if t is me or t is threading.main_thread() or not t.is_alive():
                continue
            if t.daemon and t not in joined_at_exit:
                continue
            doing = unfinished.get(t.ident or 0)
            if doing is None:
                frame = frames.get(t.ident or 0)
                doing = (f"in {frame.f_code.co_name} ({Path(frame.f_code.co_filename).name}:{frame.f_lineno})"
                         if frame is not None else "unknown")
            left.append(f"{t.name} {doing}")
        worker_print(f"stopped; ending threads still running: {'; '.join(left) or 'none'}")
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            exit(0)

    thread = threading.Thread(target=end, daemon=True, name="worker-exit-bound")
    thread.start()
    return thread


def _restore_if_requested() -> None:
    """Restore the backup the App asked for, before this worker opens anything it replaces."""
    from openprogram.state.paths import get_state_dir

    state = get_state_dir()
    if not any((state / name).exists()
               for name in (".restore-request.json", ".restore-running.json", ".restore-journal.json")):
        return
    from openprogram.operations.backup_requests import apply_requested_restore

    try:
        result = apply_requested_restore()
    except Exception as exc:  # noqa: BLE001 - the worker starts with the state that is there
        worker_print(f"backup restore failed: {type(exc).__name__}: {exc}")
        return
    if result is not None:
        worker_print(f"backup {result.get('archive')}: "
                     + ("restored" if result["ok"] else f"not restored ({result.get('error')})"))


def _before_bind():
    """What runs between taking the profile and binding the port; the execution store, or None.

    Only what a first answer needs: the self-update gate turns are admitted
    through, the store of running sessions a first page reads, the session
    migration (stores are read in their current format) and file events.
    The provider runtime, the chat channels' links and the Job runner start
    after the bind (:func:`_after_bind`). This function is an entry of the
    import boundary check: what it imports loads before the port answers.
    """
    from openprogram.operations.self_update import runtime_gate

    # The runtime asks self-update before it admits turns and claims Jobs.
    runtime_gate.register()
    _remember_worker_environment()
    _register_install()
    _refresh_login_item()
    # A request left for an earlier worker with this PID is not for this one.
    from .lifecycle import clear_stop_request
    clear_stop_request()

    from openprogram.state.paths import get_state_dir
    if (get_state_dir() / "projects" / "projects.json").exists():     # of an earlier version
        try:
            from openprogram.operations.convert_records import convert_projects
            worker_print(f"projects: {convert_projects(get_state_dir())} have a file of their own")
        except Exception as exc:  # noqa: BLE001 - tried again with the first conversation that is converted
            worker_print(f"projects not converted: {type(exc).__name__}: {exc}")

    # This process now owns the profile: read the sessions that were still
    # running before anything can ask about them.
    try:
        from openprogram.operations.self_update.versions.store import migration_progress
        from openprogram.runtime.execution.store import default_store
        with migration_progress():
            execution_store = default_store()
        worker_print("execution store: ready")
    except Exception as exc:  # noqa: BLE001
        execution_store = None
        worker_print(f"execution store unavailable: {type(exc).__name__}: {exc}")

    # File events from the operating system, for every loop that waits on
    # a change instead of looking every few seconds (host/_platform/changes).
    from openprogram.host._platform import changes as _changes
    _changes.start_watching()
    return execution_store


def _after_bind() -> None:
    """Start the services a first page does not need, once the port answers.

    The provider runtime, the links the chat channels and speech register on
    import, and the Job runner (functions run in child processes that may
    enqueue Jobs only this worker claims). WebSocket actions other than the
    first page's wait for :mod:`services_ready` until this returns; the
    channels, scheduler and daemons start after it.
    """
    from openprogram.interfaces.server.server_runtime import first_page
    from openprogram.operations.worker import services_ready

    try:
        from openprogram.models.providers.catalog.initialization import initialize_provider_runtime

        initialize_provider_runtime()
        # Jobs, reminders and always-on delivery reach the chat channels and
        # speech to text through the core links these packages register on
        # import; register them before the dispatcher can run anything.
        import openprogram.interfaces.channels  # noqa: F401
        import openprogram.interfaces.speech  # noqa: F401
        from openprogram.runtime.jobs import get_runner

        # Its start reads the log of every conversation that ran a Job, which
        # takes the interpreter and the run tables' lock from the page.
        first_page.wait(timeout=first_page.SERVICES_UNOPENED_SECONDS,
                        settle=first_page.SERVICES_SETTLE_SECONDS)
        get_runner()
        # Before anything looks for a moved project.
        from openprogram.operations.utility_host import service as utility_host
        utility_host.install()
        from openprogram.operations.worker import subsystems as _subsystems
        _subsystems.record("job_runner", _subsystems.RUNNING)
        worker_print("job dispatcher: running")
    finally:
        services_ready.mark_ready()


def _keep_storage_limits() -> None:
    from openprogram.operations.storage import limits

    limits.apply()


def _start_programs_watcher() -> None:
    """Watch for installed harnesses once the first page has loaded.

    Importing the watcher loads the Programs packages (about 430 modules),
    which would hold the interpreter from that page's requests.
    """
    from openprogram.interfaces.server.server_runtime import first_page

    first_page.wait(settle=first_page.WARM_SETTLE_SECONDS)
    try:
        from openprogram.programs._host.watcher import start_in_worker as _start_programs_watch
        if _start_programs_watch() is not None:
            worker_print("programs watcher running (auto-detect installs)")
    except Exception as exc:  # noqa: BLE001
        worker_print(f"programs watcher failed to start: {exc}")


def run_foreground() -> int:
    """Run the worker in the current process. Blocks until SIGTERM / Ctrl-C."""
    from openprogram.host.process_logging import configure_process_logging, date_every_line
    from openprogram.operations.worker.lifecycle import rotate_worker_log

    trial = trial_mode()
    rotated = rotate_worker_log()  # before this start's lines: the log stays bounded
    date_every_line()
    configure_process_logging("INFO")  # records join the worker log beside its status lines
    if rotated:
        worker_print("worker log rotated (previous contents in worker.log.1)")
    _raise_open_file_limit()
    _shorten_thread_switch_interval()
    from openprogram.operations.worker import subsystems as _boot_subsystems
    _boot_subsystems.clear()
    os.environ["OPENPROGRAM_WORKER_PROCESS_PID"] = str(os.getpid())
    lock = WorkerLock()
    owns_profile = lock.try_acquire()
    _start_reached_the_lock()
    if not owns_profile and not handover.take_over(lock, _import_what_serving_needs):
        holder = lock.holder_pid
        worker_print(
            "another worker is already running"
            + (f" (PID {holder})" if holder is not None else "")
            + ". Exiting."
        )
        # A login job that finds the App's worker already running has
        # nothing to do: exiting cleanly keeps launchd from retrying it.
        from openprogram.operations.worker.services.launchd import started_by_launchd
        return 0 if started_by_launchd() else 1

    if not trial:
        _restore_if_requested()
    web_port = _settle_web_port()
    if web_port is None:
        lock.release()
        return 1
    _serving_begins()

    from openprogram.host.backend.local import offer_bundled_programs
    offer_bundled_programs()  # Third-party agents and the terminal take this process's PATH.
    _execution_store_ready = _before_bind()
    from .lifecycle import clear_stop_request
    from openprogram.runtime.jobs import get_runner as get_job_runner
    from openprogram.runtime.jobs.runner import shutdown_runner as shutdown_job_runner
    from openprogram.operations.worker import services_ready
    services_ready.begin()

    # Bring up the webui first — that's the worker's primary job. Single
    # port: this process serves the API, /ws AND the frontend export.
    from openprogram.interfaces.server import start_web
    port = web_port
    start_web(port=port, open_browser=False)
    write_port_file(port)
    write_pid_file()
    worker_print(f"webui WS at ws://127.0.0.1:{port}/ws")
    _clear_boot_attempts_while_serving()

    from openprogram.interfaces.server.server import wait_for_server_ready
    # The channels, scheduler and daemons below start once the server
    # answers. Starting them while it is still coming up (an 8 s wait ran
    # out on every loaded start) only slowed the server's own start further.
    wait_for_server_ready(timeout=60.0)
    try:
        _after_bind()
    except BaseException:
        lock.release()
        raise

    subscription_refresh_stop = None
    subscription_refresh_thread = None
    if not trial:
        try:
            from openprogram.models.listing.subscription_refresh import (
                start_subscription_catalog_refresher,
            )

            subscription_refresh_stop, subscription_refresh_thread = (
                start_subscription_catalog_refresher()
            )
            worker_print("subscription catalog refresh running")
        except Exception as exc:  # noqa: BLE001
            worker_print(f"subscription catalog refresh failed to start: {exc}")

    # Frontend build gate — the static export (apps/web/out/) is served by
    # this same process; just make sure it's fresh. Synchronous: the UI
    # isn't usable before it exists anyway. Failure is non-fatal (the
    # API/TUI still work; / returns 503 with a hint).
    if os.environ.get("OPENPROGRAM_NO_WEB", "").strip() not in ("1", "true", "yes"):
        try:
            from openprogram.interfaces.server.frontend import ensure_frontend_built
            worker_print("web: checking frontend export…")
            ensure_frontend_built()
        except Exception as exc:  # noqa: BLE001
            worker_print(f"web: frontend build failed: {exc}")

    if trial:
        worker_print("trial: background services and outside connections stay off")
    recovery_ready = False
    if not trial:
        try:
            from openprogram.operations.self_update.control.recovery import recover_pending_updates
            recovery_ready = recover_pending_updates()
        except Exception as exc:
            worker_print(f"self-update recovery failed: {type(exc).__name__}")
    if recovery_ready:
        try:
            _clean_finished_updates()
        except Exception as exc:  # noqa: BLE001
            worker_print(f"self-update payload cleanup failed: {type(exc).__name__}")
    update_watchdog_stop: threading.Event | None = None
    if not trial:
        try:
            from openprogram.operations.self_update.control.watchdog import start as start_update_watchdog
            update_watchdog_stop = start_update_watchdog()
        except Exception as exc:  # noqa: BLE001
            worker_print(f"self-update watchdog failed to start: {type(exc).__name__}")

    if not trial:
        # Old whole outputs of runs outside any conversation go once a day.
        try:
            from openprogram.state.store.session.files.tool_output_collection import start_daily
            from openprogram.operations.convert_records import any_left
            start_daily(any_left, also=_keep_storage_limits)
        except Exception as exc:  # noqa: BLE001
            worker_print(f"tool output collection failed to start: {type(exc).__name__}")

    if not trial:
        try:
            from openprogram.operations.backup_requests import start_automatic
            start_automatic()
        except Exception as exc:  # noqa: BLE001
            worker_print(f"automatic backups failed to start: {type(exc).__name__}")

    threading.Thread(
        target=_settle_managed_version, args=(port,), daemon=True, name="version-settle",
    ).start()

    channels = _ChannelSupervisor()
    from openprogram.operations.worker import subsystems
    if not trial:
        started_channels = channels.sync()
        channels.start_watcher()
        for channel_name in started_channels:
            subsystems.record(f"channel:{channel_name}", subsystems.RUNNING)
        if started_channels:
            worker_print(f"channels: {', '.join(started_channels)}")
        else:
            worker_print("channels: none configured (worker still running; "
                         "accounts linked later start on their own)")

    scheduler_stop = None
    scheduler_thread = None
    if not trial:
        try:
            from openprogram.runtime.scheduler.worker import start_in_worker

            if recovery_ready:
                scheduler_stop, scheduler_thread = start_in_worker()
                subsystems.record("scheduler", subsystems.RUNNING)
                worker_print("scheduler: running")
            else:
                subsystems.record("scheduler", subsystems.DEFERRED)
                worker_print("scheduler: deferred by self-update recovery failure")
        except Exception as exc:  # noqa: BLE001
            subsystems.record("scheduler", subsystems.FAILED, f"{type(exc).__name__}: {exc}")
            worker_print(f"scheduler failed to start: {exc}")

        # Always-on Agents — wake each enabled Agent when its next wake is due.
        try:
            from openprogram.runtime.conversation.always_on.ticker import start_in_worker as _start_always_on

            if recovery_ready:
                _start_always_on()
                subsystems.record("always_on", subsystems.RUNNING)
                worker_print("always-on Agents: running")
            else:
                subsystems.record("always_on", subsystems.DEFERRED)
                worker_print("always-on Agents: deferred by self-update recovery failure")
        except Exception as exc:  # noqa: BLE001
            subsystems.record("always_on", subsystems.FAILED, f"{type(exc).__name__}: {exc}")
            worker_print(f"always-on Agents failed to start: {exc}")

        # Memory subsystem — nightly reorganisation + session-end writer.
        try:
            from openprogram.state.memory.scheduler import start_nightly_reorganizer
            from openprogram.state.memory.session_watcher import start_idle_session_watcher
            start_nightly_reorganizer()
            start_idle_session_watcher()
            worker_print("memory: nightly reorganisation + session-end writer running")
        except Exception as exc:  # noqa: BLE001
            worker_print(f"memory subsystem failed to start: {exc}")

    # 事件层 B 类桥 — auth 的 subscribe/_emit 信号翻译进统一总线
    # (docs/design/proactive/event-layer.md §3)。
    try:
        from openprogram.runtime.events.bridges import install_event_bridges
        if install_event_bridges():
            worker_print("event bridges installed (auth → bus)")
    except Exception as exc:  # noqa: BLE001
        worker_print(f"event bridges failed to install: {exc}")

    # Local WAL trace analytics (always on) + optional OpenTelemetry export.
    try:
        from openprogram.operations.telemetry import install_telemetry, install_trace_analytics
        if install_trace_analytics():
            worker_print("local trace analytics running")
        if install_telemetry():
            worker_print("OpenTelemetry export running")
    except Exception as exc:  # noqa: BLE001
        worker_print(f"OpenTelemetry export failed to start: {exc}")

    # 用户 shell 订阅者 — config.json 顶层 "hooks" 注册到总线（gate 型
    # 事件挂同步闸门，notify 型挂后台命令）。改配置重启生效。
    if not trial:
        try:
            from openprogram.runtime.events import install_config_hooks
            _n_hooks = install_config_hooks()
            if _n_hooks:
                worker_print(f"{_n_hooks} config hook subscriber(s) registered")
        except Exception as exc:  # noqa: BLE001
            worker_print(f"config hooks failed to install: {exc}")

    # Channel question bridge — push runtime.ask/form questions from a
    # channel session into that chat so the user can /answer them.
    try:
        from openprogram.interfaces.channels.inbound._question_bridge import install_question_bridge
        install_question_bridge()
        worker_print("channel question bridge installed")
    except Exception as exc:  # noqa: BLE001
        worker_print(f"channel question bridge failed to install: {exc}")

    fleet_worker_id: str | None = None  # a trial joins no fleet, and its stop path still asks

    # Programs watcher — auto-detect agentic harnesses installed at
    # runtime (clone into agentics/ or `programs install`) so their
    # functions go live + the UI refreshes without a restart.
    if not trial:
        threading.Thread(target=_start_programs_watcher, daemon=True, name="programs-watcher-start").start()
        try:
            from openprogram.operations.worker.idle_reaper import start_idle_reaper
            from openprogram.runtime.permissions.approvals.escalation import (
                install_approval_wait_hooks,
            )

            install_approval_wait_hooks()
            start_idle_reaper()
            subsystems.record("idle_reaper", subsystems.RUNNING)
            worker_print("idle reaper running (LSP/MCP/Docker/worktrees)")
        except Exception as exc:  # noqa: BLE001
            subsystems.record("idle_reaper", subsystems.FAILED, f"{type(exc).__name__}: {exc}")
            worker_print(f"idle reaper failed to start: {exc}")

        try:
            from openprogram.runtime.events.webhooks import install_webhook_bus_bridge

            install_webhook_bus_bridge()
            start_webhook_worker()
            subsystems.record("webhook_worker", subsystems.RUNNING)
            worker_print("webhook delivery worker running")
        except Exception as exc:  # noqa: BLE001
            subsystems.record("webhook_worker", subsystems.FAILED, f"{type(exc).__name__}: {exc}")
            worker_print(f"webhook delivery worker failed to start: {exc}")

        try:
            from openprogram.operations.worker.config_reloader import get_config_reloader

            _reloader = get_config_reloader()
            _reloader.reload()
            _reloader.start_watcher(interval_s=5.0)
            if hasattr(_signal, "SIGHUP"):
                def _on_sighup(_signum, _frame):
                    threading.Thread(
                        target=get_config_reloader().reload,
                        daemon=True,
                        name="openprogram-sighup-reload",
                    ).start()

                try:
                    _signal.signal(_signal.SIGHUP, _on_sighup)
                except (ValueError, OSError):
                    pass
            subsystems.record("config_reloader", subsystems.RUNNING)
            worker_print("config reloader running")
        except Exception as exc:  # noqa: BLE001
            subsystems.record("config_reloader", subsystems.FAILED, f"{type(exc).__name__}: {exc}")
            worker_print(f"config reloader failed to start: {exc}")

        try:
            from openprogram.interfaces.server.server_runtime.broadcasts import (
                install_cross_worker_broadcast_bridge,
            )
            from openprogram.state.backend_adapter import distributed_coordination_enabled

            if distributed_coordination_enabled():
                install_cross_worker_broadcast_bridge()
                subsystems.record("broadcast_bridge", subsystems.RUNNING)
                worker_print("cross-worker broadcast bridge running")
        except Exception as exc:  # noqa: BLE001
            subsystems.record("broadcast_bridge", subsystems.FAILED, f"{type(exc).__name__}: {exc}")
            worker_print(f"cross-worker broadcast bridge failed to start: {exc}")

        cp_daemons: Any = None
        try:
            from openprogram.operations.worker.fleet import get_worker_registry

            fleet_reg = get_worker_registry()
            node = fleet_reg.register(
                worker_id=f"worker-{os.getpid()}",
                capabilities=("workflows", "swarms", "sessions", "webhooks"),
            )
            fleet_worker_id = node.worker_id
            with _DRAIN_STATE_LOCK:
                _ACTIVE_FLEET_WORKER_ID = fleet_worker_id

            def _live_active_jobs() -> int:
                total = cp_daemons.active_jobs_count() if cp_daemons is not None else 0
                try:
                    jr = get_job_runner()
                    total += len(getattr(jr, "_jobs", ()))
                except Exception:
                    import logging

                    logging.getLogger(__name__).debug("active job count probe failed", exc_info=True)
                return total

            from openprogram.state.backend_adapter import distributed_coordination_enabled

            if distributed_coordination_enabled():
                fleet_reg.start_heartbeat_loop(fleet_worker_id, interval_s=10.0, active_jobs_fn=_live_active_jobs)
            else:
                fleet_reg.keep(fleet_worker_id, active_jobs_fn=_live_active_jobs)
            subsystems.record("worker_fleet", subsystems.RUNNING)
        except Exception as exc:  # noqa: BLE001
            subsystems.record("worker_fleet", subsystems.FAILED, f"{type(exc).__name__}: {exc}")

        try:
            from openprogram.interfaces.server.routes.openai_files_batches import (
                _make_default_batch_executor,
            )
            from openprogram.operations.worker.control_plane_daemons import (
                start_control_plane_daemons,
            )

            def _batch_exec_factory(batch: dict[str, Any]):
                from openprogram.state.authority import build_worker_authority

                auth = build_worker_authority(
                    batch.get("authority") if isinstance(batch.get("authority"), dict) else None,
                    workspace_id=batch.get("workspace_id") or "default",
                    org_id=batch.get("org_id"),
                    fallback_principal="system:batch_worker",
                )
                return _make_default_batch_executor(auth)

            try:
                _install_prompt_rollout_port()
            except Exception as _pr_exc:  # noqa: BLE001
                worker_print(f"prompt rollout port registration skipped: {_pr_exc}")

            async def _swarm_task_executor(spec: Any, ctx: dict[str, Any]):
                return await execute_swarm_task_with_context(spec, ctx)

            cp_daemons = start_control_plane_daemons(
                worker_id=fleet_worker_id or f"worker-{os.getpid()}",
                swarm_executor=_swarm_task_executor,
                batch_executor_factory=_batch_exec_factory,
            )
            subsystems.record("control_plane_daemons", subsystems.RUNNING)
            worker_print("control-plane daemons running (workflows/timers/swarms/batches/router)")
        except Exception as exc:  # noqa: BLE001
            subsystems.record("control_plane_daemons", subsystems.FAILED, f"{type(exc).__name__}: {exc}")
            worker_print(f"control-plane daemons failed to start: {exc}")
    from openprogram.operations.worker import subsystems as _boot_subsystems
    _boot_subsystems.mark_boot_complete()
    if sys.platform == "win32":
        from openprogram.host.sandbox import windows_write_limit
        windows_write_limit.clear_after_restart()

    # Start provider warm-up after all worker boot imports finish so it does not
    # contend on the global import lock while subsystems come up, and after
    # the first page has loaded so its imports do not take the interpreter
    # from that page's requests (server_runtime/first_page.py).
    def _warm_providers() -> None:
        from openprogram.interfaces.server.server_runtime import first_page
        from openprogram.operations.worker import library_readiness
        first_page.wait(settle=first_page.WARM_SETTLE_SECONDS)
        if not trial:
            # In its own process: inside this one, loading a new base's
            # libraries for the first time holds the interpreter for seconds.
            library_readiness.run_reported(library_readiness.NATIVE)
        try:
            from openprogram.interfaces.server import runtime_management as rm
            rm._init_providers()
        except Exception as exc:  # noqa: BLE001
            worker_print(f"provider warm-up failed: {exc}")
        else:
            from openprogram.interfaces.server import prewarm
            prewarm.run()
        if not trial:
            library_readiness.run_reported(library_readiness.BYTECODE)

    threading.Thread(target=_warm_providers, daemon=True, name="provider-warmup").start()

    _stop_on_signals()

    try:
        # Block until asked to stop — webui server runs on its own
        # threads/loop, so we just need to keep the main thread alive. If
        # channels are running, we also want to react when they all die
        # (worker can keep running with just webui though, so don't exit).
        _wait_for_stop()
    except KeyboardInterrupt:
        _ignore_stop_signals()  # a stop request file raises this with no signal sent yet
        print()
        worker_print("stopping...")
        _announce_stop()
        drain_summary = drain_active_work(default_timeout_s=3.0, fleet_worker_id=fleet_worker_id)
        if float(drain_summary.get("elapsed_s") or 0.0) > 0.0:
            worker_print(
                f"drain finished ({drain_summary['elapsed_s']}s): "
                f"turns={drain_summary['remaining_turns']} "
                f"tunnels={drain_summary['remaining_tunnels']} "
                f"ptys={drain_summary['remaining_ptys']}"
            )
        from openprogram.runtime.execution.recovery.restart import prepare_shutdown
        try:
            prepare_shutdown(get_job_runner())
        except Exception:
            import logging
            logging.getLogger(__name__).exception("could not prepare restart checkpoints")
        if update_watchdog_stop is not None:
            update_watchdog_stop.set()
        channels.shutdown()
        if scheduler_stop is not None:
            scheduler_stop.set()
        if subscription_refresh_stop is not None:
            subscription_refresh_stop.set()
        # Shared join budget across channel adapters, scheduler, and catalog refresher.
        _join_deadline = time.monotonic() + 2.0
        for label, t in channels.threads_holding_work():
            t.join(timeout=max(0.05, _join_deadline - time.monotonic()))
            if t.is_alive():
                print(f"[{label}] still running; drops on process exit")
        if scheduler_thread is not None:
            scheduler_thread.join(timeout=max(0.05, _join_deadline - time.monotonic()))
        if subscription_refresh_thread is not None:
            subscription_refresh_thread.join(
                timeout=max(0.05, _join_deadline - time.monotonic())
            )
    finally:
        if update_watchdog_stop is not None:
            update_watchdog_stop.set()
        from openprogram.interfaces.server.server_runtime.broadcasts import (
            uninstall_cross_worker_broadcast_bridge,
        )
        from openprogram.operations.worker.config_reloader import get_config_reloader
        from openprogram.operations.worker.control_plane_daemons import stop_control_plane_daemons
        from openprogram.operations.worker.idle_reaper import stop_idle_reaper
        from openprogram.runtime.conversation.run_control import begin_worker_shutdown
        from openprogram.runtime.events.webhooks import uninstall_webhook_bus_bridge

        begin_worker_shutdown()
        uninstall_cross_worker_broadcast_bridge()
        uninstall_webhook_bus_bridge()

        def _deregister_fleet() -> None:
            if fleet_worker_id is None:
                return
            try:
                from openprogram.operations.worker.fleet import get_worker_registry

                reg = get_worker_registry()
                reg.stop_heartbeat_loop()
                reg.deregister(fleet_worker_id)
            except Exception as exc:  # noqa: BLE001
                worker_print(f"worker fleet deregister failed: {exc}")

        def _restore_gateway_agents() -> None:
            if trial:
                return
            # the gateway goes with the Worker: with Settings › Third-Party
            # Harnesses › Put agents back when quitting on, connected agents
            # get their own settings back, and the next start connects them again
            try:
                from openprogram.models.gateway.agents.lifecycle import restore_on_quit
                restore_on_quit()
            except Exception as exc:  # noqa: BLE001
                worker_print(f"agents not put back on quit: {exc}")

        def _stop_web_previews() -> None:
            if trial:
                return
            from openprogram.host.web_preview import stop_all
            stop_all()

        _run_parallel_shutdown_steps(
            [
                ("web-previews", _stop_web_previews),
                ("config-reloader", lambda: get_config_reloader().stop_watcher(timeout_s=1.0)),
                ("control-plane", lambda: stop_control_plane_daemons(timeout_s=1.5)),
                ("idle-reaper", lambda: stop_idle_reaper(timeout_s=1.0)),
                ("fleet-deregister", _deregister_fleet),
                ("webhook-worker", lambda: stop_webhook_worker(timeout_s=1.0)),
                ("gateway-restore", _restore_gateway_agents),
            ],
            timeout_s=2.0,
        )
        server_port_free = _stop_web_server_and_wait_port_free(port, timeout=6.0)
        shutdown_job_runner()
        _flush_durable_state_before_unlock()
        from openprogram.operations.telemetry import (
            shutdown_telemetry,
            shutdown_trace_analytics,
        )
        shutdown_telemetry()
        shutdown_trace_analytics()
        from openprogram.host._platform.changes import stop_watching
        stop_watching()
        _utility_host("stop")
        _clear_boot_attempts()
        # The lock goes last: whoever holds it next writes these files again.
        clear_pid_file()
        clear_port_file()
        clear_stop_request()
        if not server_port_free:
            _exit_holding_wedged_port(lock)
        lock.release()
        _bound_exit()
    return 0


class _PromptRolloutPortAdapter:
    """Adapter exposing ``PromptRolloutManager`` through runtime's ``PromptRolloutPort`` protocol."""

    def __init__(self, manager: Any) -> None:
        self._manager = manager

    def resolve_variant(
        self,
        prompt_name: str,
        *,
        workspace_id: str | None = None,
        sticky_key: str | None = None,
    ) -> dict[str, Any] | None:
        return self._manager.resolve_version(
            prompt_name,
            workspace_id=workspace_id,
            sticky_key=sticky_key,
        )

    def record_outcome(
        self,
        prompt_name: str,
        version: int,
        *,
        ok: bool,
        latency_ms: float = 0.0,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        return self._manager.record_outcome(
            prompt_name,
            version,
            ok=ok,
            latency_ms=latency_ms,
            workspace_id=workspace_id,
        )


def _install_prompt_rollout_port(manager: Any | None = None) -> _PromptRolloutPortAdapter:
    """Wire operations ``PromptRolloutManager`` into runtime's ``PromptRolloutPort`` registry."""
    from openprogram.operations.telemetry.prompt_rollouts import get_prompt_rollout_manager
    from openprogram.runtime.context.prompt_assembly.rollout_port import register_prompt_rollout_port

    adapter = _PromptRolloutPortAdapter(manager or get_prompt_rollout_manager())
    register_prompt_rollout_port(adapter)
    return adapter


async def execute_swarm_task_with_context(spec: Any, ctx: dict[str, Any]):
    """Execute one distributed swarm DAG task with worktree isolation, budget caps, and cancellation."""
    import asyncio as _asyncio
    import json as _json
    from openprogram.interfaces.server.routes.openai_compatible import (
        TurnRun,
        _agent_ids,
        _new_conversation,
        _start,
        resolve_target,
        usage,
    )
    from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import SwarmTaskOutcome
    from openprogram.runtime.conversation.run_control.active_runtimes import kill_active_runtime
    from openprogram.state.authority import build_worker_authority
    from openprogram.state.store.session.conversation_work import run_for_conversation

    worker_id = str(ctx.get("worker_id") or "")
    is_cancelled = ctx.get("is_cancelled")
    if callable(is_cancelled) and is_cancelled():
        return SwarmTaskOutcome(
            task_id=spec.task_id,
            status="cancelled",
            error="swarm cancelled before task start",
            worker_id=worker_id,
        )

    worktree_branch = getattr(spec, "worktree_branch", None)
    max_budget = getattr(spec, "max_budget_usd", None)
    if max_budget is not None and float(max_budget) <= 0.0:
        return SwarmTaskOutcome(
            task_id=spec.task_id,
            status="failed",
            error="task max_budget_usd <= 0",
            worker_id=worker_id,
            worktree_branch=worktree_branch,
        )

    auth = build_worker_authority(
        ctx.get("authority") if isinstance(ctx.get("authority"), dict) else None,
        workspace_id=ctx.get("workspace_id") or "default",
        org_id=ctx.get("org_id"),
        fallback_principal=f"system:swarm:{ctx.get('swarm_id') or 'worker'}",
    )

    placement_dec = ctx.get("placement_decision")
    if isinstance(placement_dec, dict) and not placement_dec.get("is_local", True):
        target_nid = str(placement_dec.get("node_id") or "").strip()
        if target_nid:
            import logging as _logging
            from pathlib import Path as _Path
            from openprogram.operations.mesh.coordinator import get_mesh_coordinator
            from openprogram.operations.mesh.turn_stream import get_mesh_turn_stream_broker
            from openprogram.operations.mesh.workspace_sync import reconcile_sync_pair_remote
            from openprogram.state.authority import LOCAL_OWNER_SPEAKER, SCOPED_SPEAKER_KINDS

            raw_auth = ctx.get("authority")
            if isinstance(raw_auth, dict):
                a_tier = str(raw_auth.get("authority_tier") or "").strip().lower()
                a_kind = str(raw_auth.get("speaker_kind") or "").strip().lower()
                a_spid = str(raw_auth.get("speaker_id") or "").strip()
                if (
                    a_tier != "owner"
                    or a_kind in SCOPED_SPEAKER_KINDS
                    or (a_spid and a_spid != LOCAL_OWNER_SPEAKER and not a_spid.startswith("system:swarm:"))
                ):
                    return SwarmTaskOutcome(
                        task_id=spec.task_id,
                        status="failed",
                        error=f"authority denied remote swarm execution on {target_nid!r}",
                        worker_id=worker_id,
                        worktree_branch=None,
                    )

            _swarm_log = _logging.getLogger(__name__)
            coord = get_mesh_coordinator()
            st = coord.store()
            peer = await _asyncio.to_thread(st.get_peer, target_nid)
            if peer is None or peer.status == "revoked" or await _asyncio.to_thread(st.is_revoked, target_nid):
                return SwarmTaskOutcome(
                    task_id=spec.task_id,
                    status="failed",
                    error=f"remote swarm target peer unavailable or revoked: {target_nid!r}",
                    worker_id=worker_id,
                    worktree_branch=None,
                )
            if "send_messages" not in peer.permissions:
                return SwarmTaskOutcome(
                    task_id=spec.task_id,
                    status="failed",
                    error=f"remote swarm peer {target_nid!r} lacks send_messages permission",
                    worker_id=worker_id,
                    worktree_branch=None,
                )

            proj_id = str(ctx.get("project_id") or "default")
            source_repo = str(ctx.get("source_repo") or "").strip()
            pair = await _asyncio.to_thread(st.get_sync_pair_for_peer_project, proj_id, target_nid)
            if pair is not None and source_repo:
                pair_root = str(pair.get("local_root") or "").strip()
                if pair_root and await _asyncio.to_thread(
                    lambda: _Path(pair_root).resolve() != _Path(source_repo).resolve()
                ):
                    pair = None
            if worktree_branch and source_repo and (pair is None or not pair.get("pair_id")):
                return SwarmTaskOutcome(
                    task_id=spec.task_id,
                    status="failed",
                    error=f"remote swarm task requires active workspace sync pair for source_repo on {target_nid!r}",
                    worker_id=worker_id,
                    worktree_branch=None,
                )
            if pair is not None and pair.get("pair_id"):
                try:
                    await reconcile_sync_pair_remote(coord, str(pair["pair_id"]))
                except Exception as _sync_exc:  # noqa: BLE001
                    _swarm_log.debug("pre-task swarm workspace push skipped: %s", _sync_exc)

            role = str(getattr(spec, "role", "worker") or "worker")
            skills = tuple(getattr(spec, "required_skills", ()) or ())
            deps_json = _json.dumps(ctx.get("dependency_outputs") or {}, default=str)
            header_lines = [f"[Swarm Role: {role}]", f"[Remote Target Node: {target_nid}]"]
            if skills:
                header_lines.append(f"[Required Skills: {', '.join(str(s) for s in skills)}]")
            if max_budget is not None:
                header_lines.append(f"[Task Budget Cap USD: {float(max_budget):.4f}]")
            remote_prompt = "\n".join(header_lines) + f"\n\n{spec.prompt}\n\nDependency outputs: {deps_json}"
            remote_sid = f"swarm_{ctx.get('swarm_id') or 'run'}_{spec.task_id}"

            remote_tokens = 0
            remote_cost = 0.0

            def _on_remote_frame(_doc: dict[str, Any]) -> None:
                nonlocal remote_tokens, remote_cost
                if callable(is_cancelled) and is_cancelled():
                    raise RuntimeError("swarm cancelled during remote task execution")
                if isinstance(_doc, dict) and _doc.get("frame_type") == "done":
                    pl = _doc.get("payload") or {}
                    us = pl.get("usage") if isinstance(pl, dict) else None
                    if isinstance(us, dict):
                        remote_tokens = max(remote_tokens, int(us.get("total_tokens") or 0))
                        remote_cost = max(remote_cost, float(us.get("cost_usd") or 0.0))

            try:
                turn_res = await get_mesh_turn_stream_broker().dispatch_streaming_turn(
                    coord,
                    session_id=remote_sid,
                    content=remote_prompt,
                    target_node_id=target_nid,
                    project_id=proj_id,
                    on_frame=_on_remote_frame,
                )
            except Exception as exc:  # noqa: BLE001
                if callable(is_cancelled) and is_cancelled():
                    return SwarmTaskOutcome(
                        task_id=spec.task_id,
                        status="cancelled",
                        error="swarm cancelled during remote task execution",
                        worker_id=f"mesh:{target_nid}",
                        worktree_branch=None,
                    )
                return SwarmTaskOutcome(
                    task_id=spec.task_id,
                    status="failed",
                    error=f"remote_swarm_exec_failed ({target_nid}): {type(exc).__name__}: {exc}",
                    worker_id=f"mesh:{target_nid}",
                    worktree_branch=None,
                )

            synced_worktree_branch: str | None = None
            if pair is not None and pair.get("pair_id"):
                try:
                    await reconcile_sync_pair_remote(coord, str(pair["pair_id"]))
                except Exception as _pull_exc:  # noqa: BLE001
                    _swarm_log.debug("post-task swarm workspace pull skipped: %s", _pull_exc)
                if worktree_branch:
                    try:
                        bundle_res = await coord.sync_project_git_bundle(
                            peer_node_id=target_nid,
                            remote_project_id=str(pair.get("remote_project_id") or proj_id),
                            local_project_id=proj_id,
                            target_branch=str(worktree_branch),
                            timeout_s=20.0,
                        )
                        if isinstance(bundle_res, dict) and (
                            bundle_res.get("imported") or bundle_res.get("branch") or bundle_res.get("target_branch")
                        ):
                            synced_worktree_branch = str(
                                bundle_res.get("target_branch") or bundle_res.get("branch") or worktree_branch
                            )
                    except Exception as _bundle_exc:  # noqa: BLE001
                        _swarm_log.debug("post-task swarm git-bundle sync skipped: %s", _bundle_exc)

            reply_out = str(turn_res.get("reply_text") or "")
            if remote_tokens <= 0:
                us_res = turn_res.get("usage") if isinstance(turn_res, dict) else None
                if isinstance(us_res, dict):
                    remote_tokens = int(us_res.get("total_tokens") or 0)
                    remote_cost = max(remote_cost, float(us_res.get("cost_usd") or 0.0))
                if remote_tokens <= 0:
                    remote_tokens = max(1, (len(remote_prompt) + len(reply_out)) // 4)
            if remote_cost <= 0.0 and remote_tokens > 0:
                remote_cost = round(remote_tokens * 0.000005, 6)

            return SwarmTaskOutcome(
                task_id=spec.task_id,
                status="completed",
                output=reply_out,
                tokens_used=remote_tokens,
                cost_usd=remote_cost,
                worker_id=f"mesh:{target_nid}",
                worktree_branch=synced_worktree_branch,
            )

    requested_model = getattr(spec, "agent_id", None) or getattr(spec, "model", None)
    if not requested_model:
        try:
            avail_agents = await _asyncio.to_thread(_agent_ids)
        except Exception:  # noqa: BLE001
            avail_agents = []
        requested_model = avail_agents[0] if avail_agents else None

    agent_id, conv_id = await run_for_conversation(
        None, lambda m, c: resolve_target(m, c, actor=auth), requested_model, None
    )
    sid = conv_id or await _asyncio.to_thread(lambda: _new_conversation(agent_id, authority=auth))

    worktree_path: str | None = None
    created_wt_id: str | None = None
    source_repo = ctx.get("source_repo")
    if source_repo:
        try:
            from openprogram.state.worktree.manager import get_manager as _get_worktree_manager

            wt = await _asyncio.to_thread(
                _get_worktree_manager().create_worktree,
                str(source_repo),
                branch_name=worktree_branch,
                base_ref=str(ctx.get("base_ref") or "HEAD"),
                label=f"swarm-{ctx.get('swarm_id') or 'run'}-{spec.task_id}",
                parent_session=sid,
            )
            worktree_branch = wt.branch_name
            worktree_path = str(wt.worktree_path)
            created_wt_id = wt.id
        except Exception as exc:  # noqa: BLE001
            return SwarmTaskOutcome(
                task_id=spec.task_id,
                status="failed",
                error=f"worktree_setup_failed: {exc}",
                worker_id=worker_id,
                worktree_branch=worktree_branch,
            )

    def _cleanup_unused_worktree() -> None:
        if not created_wt_id:
            return
        try:
            from openprogram.state.worktree.manager import get_manager as _get_worktree_manager

            _get_worktree_manager().discard_worktree(created_wt_id)
        except Exception as _wt_exc:  # noqa: BLE001
            import logging as _logging

            _logging.getLogger(__name__).debug("unused worktree cleanup skipped: %s", _wt_exc)

    role = str(getattr(spec, "role", "worker") or "worker")
    skills = tuple(getattr(spec, "required_skills", ()) or ())
    deps_json = _json.dumps(ctx.get("dependency_outputs") or {}, default=str)
    header_lines = [f"[Swarm Role: {role}]"]
    if skills:
        header_lines.append(f"[Required Skills: {', '.join(str(s) for s in skills)}]")
    if worktree_path:
        header_lines.append(f"[Isolated Worktree: {worktree_path} (branch {worktree_branch})]")
    if max_budget is not None:
        header_lines.append(f"[Task Budget Cap USD: {float(max_budget):.4f}]")
    prompt_text = "\n".join(header_lines) + f"\n\n{spec.prompt}\n\nDependency outputs: {deps_json}"

    run = TurnRun(sid)
    try:
        if callable(is_cancelled) and is_cancelled():
            await _asyncio.to_thread(_cleanup_unused_worktree)
            return SwarmTaskOutcome(
                task_id=spec.task_id,
                status="cancelled",
                error="swarm cancelled before execution",
                worker_id=worker_id,
                worktree_branch=worktree_branch,
            )
        try:
            run.execution_id = await run_for_conversation(
                sid,
                lambda r, a, t, au: _start(r, a, t, au),
                run,
                agent_id,
                prompt_text,
                auth,
            )
        except Exception:
            await _asyncio.to_thread(_cleanup_unused_worktree)
            raise
        result = None
        async for kind, val in run.events():
            if callable(is_cancelled) and is_cancelled():
                try:
                    kill_active_runtime(sid)
                except Exception as _cancel_exc:  # noqa: BLE001
                    import logging as _logging

                    _logging.getLogger(__name__).debug(
                        "kill_active_runtime failed for %s: %s", sid, _cancel_exc
                    )
                return SwarmTaskOutcome(
                    task_id=spec.task_id,
                    status="cancelled",
                    error="swarm cancelled during task execution",
                    worker_id=worker_id,
                    worktree_branch=worktree_branch,
                )
            if kind == "done":
                result = val
        u = usage(result)
        raw_usage = getattr(result, "usage", None)
        raw_cost = 0.0
        if isinstance(raw_usage, dict):
            raw_cost = float(
                raw_usage.get("cost_usd")
                or raw_usage.get("cost_total")
                or raw_usage.get("total_cost_usd")
                or 0.0
            )
        cost_usd = raw_cost if raw_cost > 0.0 else float(u.get("cost_usd", 0.0) or 0.0)
        tokens_used = int(u.get("total_tokens", 0) or 0)
        err = getattr(result, "error", None)
        if err is None and max_budget is not None and cost_usd > float(max_budget):
            return SwarmTaskOutcome(
                task_id=spec.task_id,
                status="failed",
                output=getattr(result, "final_text", "") or "",
                error=f"task budget exceeded: ${cost_usd:.4f} > ${float(max_budget):.4f}",
                cost_usd=cost_usd,
                tokens_used=tokens_used,
                worker_id=worker_id,
                worktree_branch=worktree_branch,
            )
        return SwarmTaskOutcome(
            task_id=spec.task_id,
            status="completed" if err is None else "failed",
            output=getattr(result, "final_text", "") or "",
            error=str(err) if err is not None else None,
            cost_usd=cost_usd,
            tokens_used=tokens_used,
            worker_id=worker_id,
            worktree_branch=worktree_branch,
        )
    finally:
        run.leave()


_WH_WORKER_LOCK = threading.Lock()
_WH_WORKER = None


def get_webhook_worker_status() -> dict[str, object]:
    """Return status of the background webhook delivery worker."""
    with _WH_WORKER_LOCK:
        if _WH_WORKER is None:
            return {"running": False, "cycles": 0, "delivered_total": 0}
        return _WH_WORKER.status()


def start_webhook_worker(*, poll_interval_s: float = 5.0, lock_adapter=None):
    """Start (or return existing) background WebhookDeliveryWorker."""
    from openprogram.runtime.events.webhooks import (
        WebhookDeliveryWorker,
        WebhookDispatcher,
        get_webhook_store,
    )

    global _WH_WORKER
    with _WH_WORKER_LOCK:
        if _WH_WORKER is None:
            store = get_webhook_store()
            _WH_WORKER = WebhookDeliveryWorker(
                store,
                WebhookDispatcher(store),
                poll_interval_s=poll_interval_s,
                lock_adapter=lock_adapter,
            )
        _WH_WORKER.start()
        return _WH_WORKER


def stop_webhook_worker(*, timeout_s: float = 1.0) -> None:
    global _WH_WORKER
    with _WH_WORKER_LOCK:
        worker = _WH_WORKER
        _WH_WORKER = None
    if worker is not None:
        worker.stop(timeout_s=timeout_s)
