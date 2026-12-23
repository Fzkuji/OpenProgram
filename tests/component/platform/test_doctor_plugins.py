"""``openprogram doctor`` shows what the running worker knows about its plugins."""
from __future__ import annotations

import http.server
import json
import os
import threading
from types import SimpleNamespace

import pytest

from openprogram.extensions.plugins import loader
from openprogram.host.security import backend_endpoint
from openprogram.host.worker import process
from openprogram.operations.diagnostics import checks


@pytest.fixture
def worker(monkeypatch):
    """A server in place of the worker; ``worker.plugins`` is what it answers, ``worker.asked`` the headers it got."""
    state = SimpleNamespace(plugins=[], asked=[])

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            state.asked.append((self.path, self.headers.get("Authorization")))
            body = json.dumps({"plugins": state.plugins, "errors": {}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(process, "current_worker_pid", lambda: os.getpid() + 1)
    monkeypatch.setattr(backend_endpoint, "resolve_backend_endpoint",
                        lambda: backend_endpoint.BackendEndpoint(origin=origin, token="t"))
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def scanned(monkeypatch):
    """One plugin as this process scans it from disk: neither loaded nor failed."""
    plugin = SimpleNamespace(name="demo", loaded=False, error="", manifest=SimpleNamespace(root="/plugins/demo"))
    monkeypatch.setattr(loader, "list_plugins", lambda: [plugin])
    return plugin


def _row(**known):
    return {"name": "demo", "root": "/plugins/demo", "loaded": True, "error": "", **known}


def test_a_notice_of_the_running_worker_is_a_warning(worker, scanned):
    worker.plugins = [_row(error="command hooks do not run: no sandbox\nmore")]
    assert checks._check_plugin_loader() == (
        True, "plugins load", "1 plugin(s); 1 warning(s): demo: command hooks do not run: no sandbox")
    assert worker.asked == [("/api/plugins", "Bearer t")]


def test_a_plugin_the_worker_could_not_load_fails_the_check(worker, scanned):
    worker.plugins = [_row(loaded=False, error="RuntimeError: pin mismatch")]
    assert checks._check_plugin_loader() == (False, "plugins load", "1 error(s): demo: RuntimeError: pin mismatch")
    # Another plugin of that name, in another folder, says nothing about this one.
    worker.plugins = [_row(root="/elsewhere", error="broken")]
    assert checks._check_plugin_loader() == (True, "plugins load", "1 plugin(s)")


@pytest.mark.parametrize("pid", [None, os.getpid()], ids=["no worker", "the worker itself"])
def test_without_another_process_to_ask_the_check_reads_its_own_plugins(worker, scanned, monkeypatch, pid):
    monkeypatch.setattr(process, "current_worker_pid", lambda: pid)
    scanned.loaded, scanned.error = True, "command hooks do not run"
    assert checks._check_plugin_loader()[0] is True
    scanned.loaded = False
    assert checks._check_plugin_loader()[:2] == (False, "plugins load")
    assert worker.asked == []
