"""The core's interface link: what an interface does for a session, and who registers it.

``openprogram.runtime.interface_link`` is how code below the Server restores an
archived session. The Server registers its implementation when
it loads, so a channel's inbound turn asks the link instead of importing the
Server (which would close a cycle inside ``openprogram.interfaces``).
"""
from __future__ import annotations


def test_session_operations_do_nothing_without_an_interface(monkeypatch):
    from openprogram.runtime import interface_link

    monkeypatch.setattr(interface_link, "_link", None)
    assert interface_link.auto_unarchive_session("s1") is False


def test_session_operations_reach_the_registered_interface(monkeypatch):
    from openprogram.runtime import interface_link

    calls: list[tuple[str, str]] = []

    class _Link:
        def auto_unarchive_session(self, session_id: str) -> bool:
            calls.append(("restore", session_id))
            return True

    monkeypatch.setattr(interface_link, "_link", _Link())
    assert interface_link.auto_unarchive_session("s1") is True
    assert calls == [("restore", "s1")]


def test_the_server_link_restores_through_its_own_helper(monkeypatch):
    from openprogram.interfaces.server.server_runtime import interface_link as server_link
    from openprogram.interfaces.server.websocket_actions.session import batch

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(batch, "auto_unarchive_session",
                        lambda session_id: calls.append(("restore", session_id)) or True)

    assert server_link.auto_unarchive_session("s1") is True
    assert calls == [("restore", "s1")]
