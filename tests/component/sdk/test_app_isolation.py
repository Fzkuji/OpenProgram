"""Import isolation and SIGINT cooperative cancellation tests for ``App``."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

#: Starts the command in its arguments in this console and presses Ctrl+C there once it said READY.
#: Windows has no signal for one process: Ctrl+C reaches every process of a console, and the console here
#: is one without a window that only the two processes share.
_PRESS_CTRL_C = """
import ctypes, signal, subprocess, sys
signal.signal(signal.SIGINT, lambda *_: None)
ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
child = subprocess.Popen(sys.argv[1:], stdout=subprocess.PIPE, text=True)
print(child.stdout.readline(), end="", flush=True)
assert ctypes.windll.kernel32.GenerateConsoleCtrlEvent(0, 0)
sys.exit(child.wait())
"""


def _run_python(code: str, *, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
    )


def test_agent_import_does_not_import_mcp_or_server() -> None:
    proc = _run_python(
        "import sys\n"
        "from openprogram import Agent, Context\n"
        "blocked = ('mcp', 'fastapi', 'uvicorn', 'textual', 'openprogram.interfaces.server', 'openprogram.operations.worker')\n"
        "loaded = [m for m in sys.modules if any(m == b or m.startswith(b + '.') for b in blocked)]\n"
        "assert not loaded, loaded\n"
        "print('ok')\n"
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "ok" in proc.stdout


def test_sdk_worker_client_does_not_import_mcp_or_app() -> None:
    proc = _run_python(
        "import sys\n"
        "from openprogram.interfaces.sdk import OpenProgram, AsyncOpenProgram\n"
        "blocked = ('mcp', 'openprogram.interfaces.sdk.app', 'fastapi', 'uvicorn', 'textual', 'openprogram.interfaces.server', 'openprogram.operations.worker', 'openprogram.programs')\n"
        "loaded = [m for m in sys.modules if any(m == b or m.startswith(b + '.') for b in blocked)]\n"
        "assert not loaded, loaded\n"
        "print('ok')\n"
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "ok" in proc.stdout


def test_app_cli_and_mcp_builder_import_isolation() -> None:
    proc = _run_python(
        "import io, sys\n"
        "from openprogram.interfaces.sdk import App\n"
        "app = App('iso', description='Isolation check')\n"
        "@app.command\n"
        "def echo(msg: str) -> dict:\n"
        "    '''Echo message.'''\n"
        "    return {'msg': msg}\n"
        "buf = io.StringIO()\n"
        "assert app.main(['echo', '--msg', 'hi', '--json'], stdout=buf, stderr=io.StringIO()) == 0\n"
        "cli_blocked = ('mcp', 'fastapi', 'uvicorn', 'textual', 'openprogram.interfaces.server', 'openprogram.operations.worker', 'openprogram.programs')\n"
        "cli_loaded = [m for m in sys.modules if any(m == b or m.startswith(b + '.') for b in cli_blocked)]\n"
        "assert not cli_loaded, cli_loaded\n"
        "srv = app.build_mcp_server()\n"
        "assert srv is not None\n"
        "mcp_blocked = ('fastapi', 'textual', 'openprogram.interfaces.server', 'openprogram.operations.worker', 'openprogram.programs')\n"
        "mcp_loaded = [m for m in sys.modules if any(m == b or m.startswith(b + '.') for b in mcp_blocked)]\n"
        "assert not mcp_loaded, mcp_loaded\n"
        "print('ok')\n"
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "ok" in proc.stdout


def test_cli_sigint_triggers_check_cancelled_clean_exit(tmp_path: Path) -> None:
    script = tmp_path / "sigint_app.py"
    script.write_text(
        "import time\n"
        "from openprogram import check_cancelled\n"
        "from openprogram.interfaces.sdk import App\n"
        "app = App('sigint_demo')\n"
        "@app.command\n"
        "def spin() -> str:\n"
        "    '''Wait until cancelled.'''\n"
        "    print('READY', flush=True)\n"
        "    while True:\n"
        "        check_cancelled()\n"
        "        time.sleep(0.01)\n"
        "if __name__ == '__main__':\n"
        "    app.run()\n",
        encoding="utf-8",
    )

    command = [sys.executable, str(script), "spin"]
    if sys.platform == "win32":
        command = [sys.executable, "-c", _PRESS_CTRL_C, *command]
    proc = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        ready = proc.stdout.readline().strip() if proc.stdout else ""
        assert ready == "READY"
        if sys.platform != "win32":
            proc.send_signal(signal.SIGINT)
        _, stderr = proc.communicate(timeout=20 if sys.platform == "win32" else 5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    assert proc.returncode == 130
    assert "Cancelled." in stderr
    assert "Traceback" not in stderr
