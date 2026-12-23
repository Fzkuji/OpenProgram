"""PKCE callback readiness through a real loopback HTTP listener."""
from __future__ import annotations

import asyncio


def test_callback_listener_is_ready_before_opening_browser():
    from openprogram.models.auth.methods.pkce_oauth import PkceConfig, _run_callback_server
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cfg = PkceConfig(authorize_url="https://example.com", token_url="https://example.com", client_id="test", callback_port=port)
    async def run():
        import aiohttp
        async def open_browser():
            async with aiohttp.ClientSession() as client:
                async with client.get(f"http://127.0.0.1:{port}/auth/callback?code=ok&state=S") as response:
                    assert response.status == 200
        return await asyncio.wait_for(_run_callback_server(cfg, "S", on_ready=open_browser), 30)
    assert asyncio.run(run()) == "ok"


def test_a_second_sign_in_on_the_same_port_is_told_which_one_holds_it():
    import socket

    import pytest

    from openprogram.host.worker.ports import describe_port_owner
    from openprogram.models.auth.methods.pkce_oauth import PkceConfig, _run_callback_server

    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        port = holder.getsockname()[1]
        cfg = PkceConfig(authorize_url="https://example.com", token_url="https://example.com",
                         client_id="test", callback_port=port)
        with pytest.raises(RuntimeError, match="Can't bind") as caught:
            asyncio.run(_run_callback_server(cfg, "S"))
        # Where the holder cannot be read, the message says how to look for it instead.
        if describe_port_owner(port) is not None:
            assert "Another sign-in in OpenProgram" in str(caught.value)
