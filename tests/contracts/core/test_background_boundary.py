"""What the Worker starts beside its requests, read from the source, each with its reason.

Every such thread and loop shares one interpreter with the requests, so work
that reads many files or computes for long belongs to the Utility host
(``openprogram/operations/utility_host``,
docs/reference/design/runtime/operations/worker-processes.html). The lists
below name what stays in the Worker and why. They may only shrink: a start
that is not listed fails, and so does an entry that nothing starts any more.

Found in ``server.py`` and ``runner.py``: ``Thread(...)``, ``create_task`` and
``run_in_background``, the loops ``_background_loops`` returns, and calls of
functions defined elsewhere that are named ``start``, ``start_...``,
``warm...``, ``..._later`` or ``first_page_served`` (also through
``to_thread``). A start under another name in another module is not seen.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

SERVER = {
    # The server itself, and what a request or a page waits for.
    "thread openprogram-visualizer": "the server's event loop",
    "thread _open": "opens the browser once the port answers, then ends",
    "call OwnerAuthState.start": "makes the owner's authentication state; starts nothing",
    "call start_owner_turn": "a turn asked for by a queued message, not background work",
    "call start_event_effects": "delivers the execution store's events to conversations",
    "call start_async_writer": "writes the event log that every request appends to",
    "call start_following": "follows shown windows of other applications; begins with the first one",
    # Once after the start, then over.
    "thread openprogram-legacy-dag-recovery": "writes conversations, which only the Worker does",
    "thread openprogram-document-recovery": "puts back documents that an interrupted save left moved aside",
    "thread openprogram-channel-alias-restore": "fills the Worker's own routing table",
    "thread gateway-rewire": "writes this Worker's address into other agents' settings",
    "thread openprogram-tokenizer-load": "loads the encoding into this process, where turns count tokens",
    "task _warm_functions": "fills the function list this process answers from",
    "thread office-pack-verify": "verifies the pack for the routes of this process, once",
    "task _load_mcp_servers": "the MCP connections belong to the process that runs turns",
    "task _rewire_gateway_agents": "starts the two gateway threads",
    "task _reconcile_interrupted_runs": "writes conversations, which only the Worker does",
    "task _deferred_warm": "starts, one after another, what waits for the first page",
    "task _start_listeners": "opens the LAN and WSL listeners",
    "task _start_background_loops": "starts the loops below one after another",
    "task follow_ways": "opens the LAN listener, and looks once a minute whether an address changed",
    "task share_listener.apply": "opens the listener of shared links, while there is one",
    "call wsl_listener.start": "opens the WSL listener",
    "call first_page_served": "lets the Utility host's scheduled jobs begin",
    "call update_outdated_later": "installs optional features' updates in a process of their own",
    # As long as the Worker runs.
    "task _run_mesh_transport": "holds the connections to paired computers, while there is one",
    "call transcript_publisher.start": "sends the changes of open conversations to pages",
    "call sender.start": "sends the changes of the conversation list to pages",
    "call availability.start": "asks GitHub for the newest release once a day",
    "call start_watcher": "waits for changes of skill files",
    "call _au.start": "asks PyPI and npm for plugin versions over the network",
    "call _remote_access.start_anywhere_if_configured": "runs the tunnel program",
    "call exchange.start": "listens for changes of the list of the owner's devices; small files",
    "thread gateway-agents-keep": "keeps other agents' settings on this Worker's address",
    "task run_remote_machines": "holds the connections to other machines",
    "task complete_moved_conversations": "writes conversations, which only the Worker does; runs only when one was left unfinished",
    "loop run_exit_notices": "waits for processes of conversations and writes to them",
    "loop run_job_notices": "waits for Jobs and writes to conversations",
    "loop run_checkpoints": "memory passes read and write conversations and call models",
    "loop run_discovery": "reconciles projects; the search itself is a job of the Utility host",
    "loop watch_frontend": "waits for a new frontend build",
    "loop follow_app_conversations": "writes conversations, which only the Worker does",
    "loop run_auto_archive_loop": "changes conversations, which only the Worker does",
    "loop index_refresh.run": "tells the Utility host which conversations changed; reads none itself",
    "loop private_chats.run": "deletes private conversations that have ended, which only the Worker does",
    "loop run_limit_continuations": "starts turns when a usage limit resets, which are turns of this process",
    "loop conversations.run": "asks the Utility host to convert and check conversations; opens none itself",
}

RUNNER = {
    # The Worker's own life.
    "thread boot-attempts": "clears the start records of a version that keeps serving",
    "thread login-item": "brings the launchd job up to date once",
    "thread version-cleanup": "deletes old versions once",
    "thread version-settle": "confirms the version now running",
    "thread _target": "ends the services beside each other when the Worker stops",
    "thread worker-exit-bound": "bounds how long the Worker takes to stop",
    "thread openprogram-sighup-reload": "a signal handler may not reload the settings itself",
    "call start_web": "the server",
    "call _changes.start_watching": "receives the operating system's file events for every loop",
    # Channels, turns and Jobs.
    "thread _safe_run_channel": "one connection to a chat platform",
    "thread channel-supervisor": "starts and restarts the channels",
    "call channels.start_watcher": "starts the channel supervisor",
    "call start_in_worker": "starts scheduled runs, which are turns of this process",
    "call _start_always_on": "wakes always-on Agents, which are turns of this process",
    "call start_nightly_reorganizer": "memory passes read and write conversations and call models",
    "call start_idle_session_watcher": "memory passes read and write conversations and call models",
    "call _WH_WORKER.start": "delivers events over the network",
    "call start_control_plane_daemons": "runs workflows, timers and batches, which are turns",
    "call fleet_reg.start_heartbeat_loop": "reports this process to the fleet",
    # Watching.
    "call start_subscription_catalog_refresher": "asks providers for their models over the network",
    "call start_update_watchdog": "waits for the result of an update",
    "call start_daily": "deletes tool outputs that no conversation names any more",
    "call start_automatic": "asks for the automatic backup when one is due; a process of the Utility host makes it",
    "call start_idle_reaper": "ends idle helper processes that this process started",
    "call _reloader.start_watcher": "applies changed settings to this process",
    "thread programs-watcher-start": "starts the watcher below after the first page",
    "call _start_programs_watch": "registers installed Programs in this process",
    "thread provider-warmup": "loads the providers into this process; the libraries load in another",
}


def _text(node: ast.expr) -> str:
    return ast.unparse(node)


def _awaited(node: ast.expr) -> str:
    """The function whose coroutine is run; ``_timed_hook(f)`` runs ``f``, ``follow("name", f())`` counts it."""
    if isinstance(node, ast.Call):
        if _text(node.func) == "_timed_hook":
            return _text(node.args[0])
        if _text(node.func) == "follow":
            return _awaited(node.args[1])
        return _text(node.func)
    return _text(node)


def _starts_something(name: str) -> bool:
    return re.fullmatch(r"start(_.*)?|warm.*|.*_later|first_page_served", name) is not None


def background_starts(source: str) -> list[str]:
    tree = ast.parse(source)
    own = {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    imported = {alias.asname or alias.name: alias.name for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) for alias in node.names}
    # ``thread.start()`` starts the Thread(...) that is found by itself.
    threads = {_text(target) for node in ast.walk(tree) if isinstance(node, ast.Assign)
               and isinstance(node.value, ast.Call) and _text(node.value.func).endswith("Thread")
               for target in node.targets}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_background_loops":
            answer = next(n.value for n in ast.walk(node) if isinstance(n, ast.Return) and isinstance(n.value, ast.List))
            found += [f"loop {_awaited(loop.body if isinstance(loop, ast.Lambda) else loop)}" for loop in answer.elts]
        if not isinstance(node, ast.Call):
            continue
        called = _text(node.func)
        last = called.rsplit(".", 1)[-1]
        if last == "Thread":
            given = {keyword.arg: keyword.value for keyword in node.keywords}
            name = given.get("name")
            found.append(f"thread {name.value if isinstance(name, ast.Constant) else _text(given['target'])}")
        elif last in {"create_task", "ensure_future", "run_in_background"}:
            if _text(node.args[0]) != "loop()":  # an entry of _background_loops
                found.append(f"task {_awaited(node.args[0])}")
            continue
        if last == "to_thread":
            node, called = node.args[0], _text(node.args[0])
            last = called.rsplit(".", 1)[-1]
        else:
            node = node.func
        if isinstance(node, ast.Name):
            if called not in own and _starts_something(imported.get(called, called)):
                found.append(f"call {called}")
        elif _starts_something(last) and isinstance(node, ast.Attribute):
            if not isinstance(node.value, ast.Call) and _text(node.value) not in threads:
                found.append(f"call {called}")
    return found


@pytest.mark.parametrize("path, reasons", [
    ("openprogram/interfaces/server/server.py", SERVER),
    ("openprogram/operations/worker/runner.py", RUNNER),
])
def test_everything_started_beside_the_requests_has_its_reason(path, reasons):
    found = set(background_starts((ROOT / path).read_text(encoding="utf-8")))
    assert not found - set(reasons), (
        "started in the Worker without a reason; work that reads many files or computes for long "
        "is a job of openprogram/operations/utility_host")
    assert not set(reasons) - found, "no longer started: remove the entry"
    assert all(reasons.values())


def test_every_loop_of_the_server_is_counted_by_name():
    tree = ast.parse((ROOT / "openprogram/interfaces/server/server.py").read_text(encoding="utf-8"))
    loops = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "_background_loops")
    answer = next(node.value for node in ast.walk(loops) if isinstance(node, ast.Return) and isinstance(node.value, ast.List))
    for loop in answer.elts:
        assert isinstance(loop, ast.Lambda) and isinstance(loop.body, ast.Call)
        assert _text(loop.body.func) == "follow", "host/_platform/background_passes.follow: what it uses would have no name"


def test_a_new_start_is_seen_in_each_form():
    assert set(background_starts("""
from x import start_indexer as indexer, warm_cache, sync_later
import threading, asyncio, y

def later():
    threading.Thread(target=scan, name="scan").start()
    t = threading.Thread(target=walk)
    t.start()
    asyncio.create_task(_timed_hook(refresh))
    asyncio.to_thread(_start_index)
    asyncio.to_thread(first_page_served)
    indexer(); warm_cache(); sync_later(); y.start_loop(); "text".startswith("t")

def _start_index():
    pass

def _background_loops():
    return [lambda: poll(stop), follow]
""")) == {"thread scan", "thread walk", "task refresh", "loop poll", "loop follow", "call first_page_served",
          "call indexer", "call warm_cache", "call sync_later", "call y.start_loop"}
