"""Computers for tests: each a process with its own home, its own data and the routes of ``own_computers``.

``Computer.call(function, *arguments)`` runs a function of the test's own
module over there and returns its JSON. ``pair`` gives one the credential of
another, as pairing in Settings does.
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]


class Computer:
    def __init__(self, name: str, home: Path) -> None:
        self.name, self.home, self.process = name, home, None
        home.mkdir(parents=True, exist_ok=True)
        (home / ".gitconfig").write_text("[user]\n\tname = A\n\temail = a@example.com\n", encoding="utf-8")
        self.port = 0
        self.start()

    def start(self) -> None:
        said = self.home / "port.txt"
        said.unlink(missing_ok=True)
        environment = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home), "OPENPROGRAM_STATE_DIR": str(self.home / "state"),
                       "PYTHONPATH": str(ROOT), "PYTHONUTF8": "1", "TEST_COMPUTER_NAME": self.name}
        # As for a person: what a new folder brings is asked about.
        environment.pop("OPENPROGRAM_TRUST_FOLDERS", None)
        self.log = open(self.home / "log.txt", "ab")
        self.process = subprocess.Popen([sys.executable, __file__, str(said), str(self.port)], env=environment, cwd=self.home,
                                        stdout=self.log, stderr=self.log, stdin=subprocess.DEVNULL)
        until = time.monotonic() + 90
        while not (said.is_file() and said.read_text()):
            assert self.process.poll() is None and time.monotonic() < until, (self.home / "log.txt").read_text(encoding="utf-8")[-3000:]
            time.sleep(0.05)
        self.port = int(said.read_text())

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.process.kill()
        self.process.wait(30)
        self.log.close()

    def ask(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        answer = httpx.request(method, f"{self.url}/api/own-computers{path}", json=body, headers={"Authorization": "Bearer secret"},
                               timeout=120, trust_env=False)
        return answer.status_code, answer.json()

    def call(self, function: Callable[..., Any], *arguments: Any) -> Any:
        answer = httpx.post(f"{self.url}/call", json={"file": inspect.getfile(function), "name": function.__name__, "arguments": arguments},
                            timeout=120, trust_env=False)
        assert answer.status_code == 200, answer.text
        return answer.json()["value"]


def pair_here(name: str, url: str) -> str:
    from openprogram.host import machines
    return machines.save_machine({"name": name, "connection": {"kind": "openprogram", "url": url, "token": "secret"}}).id


def pair(one: Computer, other: Computer) -> str:
    """``one`` can reach ``other`` from now on; its id for it."""
    return one.call(pair_here, other.name, other.url)


@contextmanager
def computers(folder: Path, *names: str) -> Iterator[list[Computer]]:
    made: list[Computer] = []
    try:
        for name in names:
            made.append(Computer(name, folder / name))
        yield made
    finally:
        for computer in made:
            if computer.process.poll() is None:
                computer.stop()


def _serve(said: Path, port: int) -> None:
    import socket

    import uvicorn
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse

    from openprogram.host.machines import here
    from openprogram.interfaces.server.routes.identity import own_computers
    from openprogram.runtime.permissions.authority import owner_authority

    here.own_name = lambda: os.environ["TEST_COMPUTER_NAME"]
    app = FastAPI()

    @app.middleware("http")
    async def signed_in(request: Request, call_next: Any) -> Any:
        if request.headers.get("authorization") == "Bearer secret":
            request.scope.setdefault("state", {})["authority"] = owner_authority("owner/install/0123456789abcdef")
        return await call_next(request)

    @app.post("/call")
    def call(body: dict[str, Any]) -> Any:
        import traceback
        try:
            spec = importlib.util.spec_from_file_location("called", body["file"])
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return {"value": getattr(module, body["name"])(*body["arguments"])}
        except Exception:
            return JSONResponse({"error": traceback.format_exc()}, status_code=500)

    own_computers._register_own(app)
    own_computers._register_setup(app)
    own_computers._register_conversations(app)
    listener = socket.socket()
    listener.bind(("127.0.0.1", port))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    said.write_text(str(listener.getsockname()[1]))
    server.run(sockets=[listener])


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    _serve(Path(sys.argv[1]), int(sys.argv[2]))
