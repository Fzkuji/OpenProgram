"""One computer: a real Worker in a process of its own, ``python -m tests.support.computer_worker FOLDER NAME PORT [PROFILE]``.

The list of my devices, the connections and the state folder belong to a
process, so several computers are several processes. The others reach this one
at addresses of a home network (10.254.254.*), which lead to the loopback address in
these processes; they are in its ``web.allowed_origins``, as an owner's own
address is. Only that, the computer's name and hardware id, the model and the
waiting times are made up. ``tests/support/computers.py`` starts it, and says
new addresses on its standard input. It runs with older versions as well.
"""
from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

# The connections are made through ``socket``, as below, and not in a library of their own.
sys.modules["uvloop"] = None  # type: ignore[assignment]

folder, name, port, profile = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), "".join(sys.argv[4:])


class _Socket(socket.socket):
    def connect(self, address):
        if self.family == socket.AF_INET and address[0].startswith("10.254.254."):
            address = "127.0.0.1", *address[1:]
        return super().connect(address)


socket.socket = _Socket

from openprogram.state import paths  # noqa: E402

paths.get_active_profile = lambda: profile or None

from openprogram.host.machines import here  # noqa: E402

here.is_this_computer = lambda _host: False
here.own_name = lambda: name
here._system_id = lambda: f"hardware of {name}"

# No program of another maker is started or read, no model is asked for a title, and no documentation is built.
from openprogram.interfaces.server.routes import docs  # noqa: E402
from openprogram.models.providers.streaming import background_llm  # noqa: E402
from openprogram.runtime.harnesses import models as harness_models  # noqa: E402

background_llm.background_model = lambda: None
docs._maybe_rebuild = lambda: None
for one in harness_models._READERS:
    harness_models._READERS[one] = lambda *_a, **_k: {}

from openprogram.interfaces.server.owner_auth import OwnerAuthState  # noqa: E402
from tests.support import live_worker as live  # noqa: E402

live._free_port = lambda: port
_start = OwnerAuthState.start


def _start_with_addresses(**settings):
    config = json.loads((folder / "state" / "config.json").read_text())
    return _start(**{**settings, "allowed_origins": config["web"]["allowed_origins"]})


OwnerAuthState.start = _start_with_addresses


def move(urls: list[str]) -> None:
    from openprogram.state.user.config import update_config

    update_config(lambda config: config.update(web={**(config.get("web") or {}), "allowed_origins": urls}))


def _of_the_list() -> None:
    try:
        from openprogram.host.security import ways_in
        from openprogram.interfaces.server import my_devices_exchange
        from openprogram.interfaces.server.routes.identity import remote_access
    except ImportError:
        return  # A version without the list.
    # A phone reaches it at the loopback address (``Computer``), which is on no card otherwise.
    ways_in.is_loopback_host = lambda _host: False
    my_devices_exchange.RETRY_SECONDS = (0.5, 1.0)
    remote_access.WATCH = 0.3


def main() -> None:
    _of_the_list()
    with live.live_worker(folder) as worker:
        print(json.dumps({"url": worker.url, "token": worker.token}), flush=True)
        for line in sys.stdin:
            move(json.loads(line))


if __name__ == "__main__":
    main()
