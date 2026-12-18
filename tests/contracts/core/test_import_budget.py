"""How many modules a Worker and a plain CLI command load before they do anything.

On Windows each module a process loads costs a few milliseconds (file opens
scanned by antivirus, slower native loading), against about half a
millisecond on a Mac, so the count is what a start costs there
(docs/reference/design/runtime/operations/startup-latency.html). The budgets
hold the counts measured after the cuts with a little room; a change that
needs more should load what it adds on first use instead of raising them.
Packages a Worker may load only when a feature is used are named one by one.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

#: What ``openprogram worker run`` imports before ``start_web`` binds the
#: port: the CLI, the runner, the stores and runtime pieces it opens, and the
#: app it serves (``create_app``).
_WORKER_BEFORE_BIND = """
import json, sys
from openprogram.interfaces.cli import main  # noqa: F401
from openprogram.operations.worker import runner  # noqa: F401
import openprogram.runtime.execution.store  # noqa: F401
import openprogram.models.providers.catalog.initialization  # noqa: F401
import openprogram.runtime.jobs  # noqa: F401
import openprogram.interfaces.channels  # noqa: F401
import openprogram.interfaces.speech  # noqa: F401
import openprogram.state.store.session.files.migration  # noqa: F401
from openprogram.interfaces.server.server import create_app
create_app(port=1)
import uvicorn  # noqa: F401  (start_web)
print(json.dumps(sorted(sys.modules)))
"""

#: What the Worker loads only when the feature that needs it is used.
_NOT_BEFORE_USE = {
    # The MCP SDK: an outside MCP client's first request (mcp_server/lazy_routes.py).
    "mcp": "an MCP request",
    # httpx's own command-line client and what it imports (host/_platform/lean_imports.py).
    "rich": "a terminal UI that draws with it",
    "pygments": "a terminal UI that highlights code",
    # The Programs layer: the application service starts as the server
    # begins to answer (routes/catalog/applications.py), turns and the
    # function list load it on use.
    "openprogram.programs": "the application service's start, a turn or the function list",
    # Mesh encryption and GitHub App signing: the mesh transport's start
    # (server.py _bootstrap_mesh_relay_rpc) and a forge call that signs.
    "cryptography": "the mesh transport's start or a GitHub App token",
}

WORKER_BUDGET = 2000


def _loaded(code: str, home: Path, *args: str) -> list[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPENPROGRAM_")}
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""))
    out = subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True,
                         timeout=180, check=True, env=env, cwd=str(home))
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_the_worker_loads_no_feature_library_before_its_port_binds(tmp_path):
    loaded = _loaded(_WORKER_BEFORE_BIND, tmp_path)
    early = sorted(name for name in _NOT_BEFORE_USE if name in loaded)
    assert not early, {name: f"loads on {_NOT_BEFORE_USE[name]}" for name in early}


def test_the_worker_stays_within_its_module_budget_before_its_port_binds(tmp_path):
    loaded = _loaded(_WORKER_BEFORE_BIND, tmp_path)
    assert len(loaded) <= WORKER_BUDGET, (
        f"{len(loaded)} modules before the port binds (budget {WORKER_BUDGET}); "
        "import what you added where it is first used")


def test_the_websocket_action_index_names_the_module_that_answers_each_action():
    import importlib

    from openprogram.interfaces.server.websocket_actions import index

    owner: dict[str, str] = {}
    for name in index.MODULES:
        for action in importlib.import_module(f"openprogram.interfaces.server.websocket_actions.{name}").ACTIONS:
            owner[action] = name
    assert index.MODULE_OF == owner, "add the action to its module's line in websocket_actions/index.py"
