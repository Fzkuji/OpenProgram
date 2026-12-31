"""Code that a program writes runs isolated."""
from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
import sys
import time
from typing import Any

import pytest

from openprogram.host import sandbox
from openprogram.models.providers.types import AgentTool, AgentToolResult, TextContent
from openprogram.runtime.ptc.broker import PTCToolBroker
from openprogram.runtime.ptc.runner import PTCIsolationError, run_ptc_code


def test_ptc_hardened_os_sandbox_isolation_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("OPENPROGRAM_PTC_ISOLATION", raising=False)
    monkeypatch.setenv("OPENPROGRAM_PTC_TIMEOUT", "10")
    escape_file = Path("/tmp") / f"op_ptc_escape_{time.time_ns()}.txt"

    async def _echo(_call_id: str, args: dict[str, Any], _signal: Any = None, _on_update: Any = None):
        return AgentToolResult(content=[TextContent(text=str(args.get("msg", "")))], details={})

    echo = AgentTool(name="echo", label="echo", description="echo", parameters={}, execute=_echo)
    broker = PTCToolBroker({"echo": echo}, allow_unscoped=True)
    try:
        if sandbox.code_isolation() == "host":
            # Nothing here limits what a snippet reads and connects to: it runs as it is, and is refused where
            # isolation is required.
            assert sys.platform != "darwin" and not shutil.which("bwrap")
            plain = asyncio.run(run_ptc_code("return await tools.call('echo', msg='hi-ptc')", broker=broker, cwd=str(tmp_path)))
            assert plain.ok is True and plain.isolation_mode == "host" and plain.return_value["text"] == "hi-ptc"
            with pytest.raises(PTCIsolationError):
                asyncio.run(run_ptc_code("return 1", broker=broker, cwd=str(tmp_path), require_isolation=True))
            return
        code = (
            "import json, socket\n"
            "res = await tools.call('echo', msg='hi-ptc')\n"
            "outside_blocked = False\n"
            "try:\n"
            f"    open({str(escape_file)!r}, 'w').write('bad')\n"
            "except Exception:\n"
            "    outside_blocked = True\n"
            "net_blocked = False\n"
            "try:\n"
            "    s = socket.socket()\n"
            "    s.settimeout(0.2)\n"
            "    s.connect(('1.1.1.1', 80))\n"
            "    s.close()\n"
            "except Exception:\n"
            "    net_blocked = True\n"
            "return {'tool': res, 'outside_blocked': outside_blocked, 'net_blocked': net_blocked}\n"
        )
        res = asyncio.run(
            run_ptc_code(
                code,
                broker=broker,
                cwd=str(tmp_path),
            )
        )
        assert res.ok is True, res.stderr or res.error
        assert res.isolation_mode == "os_sandbox"
        payload = res.return_value
        assert isinstance(payload, dict)
        assert payload["tool"]["text"] == "hi-ptc"
        assert payload["outside_blocked"] is True
        assert payload["net_blocked"] is True
        assert not escape_file.exists()

        # Require isolation fails closed when sandbox binary is unavailable
        orig_exists = __import__("os").path.exists
        monkeypatch.setattr(
            "openprogram.runtime.ptc.runner.os.path.exists",
            lambda p: False if p == "/usr/bin/sandbox-exec" else orig_exists(p),
        )
        monkeypatch.setattr("shutil.which", lambda _name: None)
        with pytest.raises(PTCIsolationError):
            asyncio.run(run_ptc_code("return 1", broker=broker, cwd=str(tmp_path), require_isolation=True))
    finally:
        if escape_file.exists():
            escape_file.unlink()
