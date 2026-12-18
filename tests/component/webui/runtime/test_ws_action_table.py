"""``server.WS_ACTIONS`` imports an action's module on its first use, off the event loop."""
from __future__ import annotations

import asyncio
import threading

from openprogram.interfaces.server import server  # noqa: F401 - websocket_dispatch is read through it
from openprogram.interfaces.server.server_runtime import websocket_dispatch
from openprogram.interfaces.server.server_runtime.websocket_dispatch import ActionTable, ready_handler
from openprogram.interfaces.server.websocket_actions import user_error


def test_an_action_is_imported_on_a_worker_thread_and_answered_by_its_module():
    table = ActionTable({name: "user_error" for name in user_error.ACTIONS})
    action = next(iter(user_error.ACTIONS))
    assert action in table and not table.ready(action)
    loaded_on: list[threading.Thread] = []
    load = table.load

    def recording_load(name):
        loaded_on.append(threading.current_thread())
        load(name)

    table.load = recording_load  # type: ignore[method-assign]

    async def first_use():
        return threading.current_thread(), await ready_handler(table, action)

    loop_thread, handler = asyncio.run(first_use())
    assert handler is user_error.ACTIONS[action]
    assert loaded_on and loaded_on[0] is not loop_thread
    assert table.ready(action)


def test_the_table_behaves_as_a_dict_and_a_handler_set_on_it_wins():
    table = ActionTable({name: "user_error" for name in user_error.ACTIONS})
    action = next(iter(user_error.ACTIONS))

    async def mine(ws, cmd):
        return None

    table[action] = mine
    assert table[action] is mine and table.get(action) is mine
    assert set(table) == set(user_error.ACTIONS) and len(table) == len(user_error.ACTIONS)
    del table[action]
    assert action not in table and table.get(action) is None
    assert dict(table.items()) == {k: v for k, v in user_error.ACTIONS.items() if k != action}


def test_the_server_table_has_every_action_the_eager_registry_has():
    assert isinstance(server.WS_ACTIONS, ActionTable)
    assert set(server.WS_ACTIONS) == set(websocket_dispatch._build_ws_action_registry())
