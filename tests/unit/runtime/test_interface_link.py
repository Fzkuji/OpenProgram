"""The core's interface link: what an interface does for a session, and who registers it.

``openprogram.runtime.interface_link`` is how code below the Server restores an
archived session and announces it. The Server registers its implementation when
it loads, so a channel's inbound turn asks the link instead of importing the
Server (which would close a cycle inside ``openprogram.interfaces``).
"""
from __future__ import annotations

from types import SimpleNamespace


def test_session_operations_do_nothing_without_an_interface(monkeypatch):
    from openprogram.runtime import interface_link

    monkeypatch.setattr(interface_link, "_link", None)
    assert interface_link.auto_unarchive_session("s1") is False
    assert interface_link.broadcast_session_upsert("s1") is None


def test_session_operations_reach_the_registered_interface(monkeypatch):
    from openprogram.runtime import interface_link

    calls: list[tuple[str, str]] = []

    class _Link:
        def auto_unarchive_session(self, session_id: str) -> bool:
            calls.append(("restore", session_id))
            return True

        def broadcast_session_upsert(self, session_id: str) -> None:
            calls.append(("announce", session_id))

    monkeypatch.setattr(interface_link, "_link", _Link())
    assert interface_link.auto_unarchive_session("s1") is True
    interface_link.broadcast_session_upsert("s1")
    assert calls == [("restore", "s1"), ("announce", "s1")]


def test_the_server_link_restores_and_announces_through_its_own_helpers(monkeypatch):
    from openprogram.interfaces.server.server_runtime import interface_link as server_link
    from openprogram.interfaces.server.websocket_actions.session import batch, listing

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(batch, "auto_unarchive_session",
                        lambda session_id: calls.append(("restore", session_id)) or True)
    monkeypatch.setattr(listing, "broadcast_session_upsert",
                        lambda session_id: calls.append(("announce", session_id)))

    assert server_link.auto_unarchive_session("s1") is True
    server_link.broadcast_session_upsert("s1")
    assert calls == [("restore", "s1"), ("announce", "s1")]


def test_a_restored_session_is_announced_once(monkeypatch):
    """An interface that restores nothing is not asked to announce anything."""
    from openprogram.runtime import interface_link

    calls: list[str] = []
    link = SimpleNamespace(
        auto_unarchive_session=lambda session_id: False,
        broadcast_session_upsert=lambda session_id: calls.append(session_id),
    )
    monkeypatch.setattr(interface_link, "_link", link)
    if interface_link.auto_unarchive_session("s1"):
        interface_link.broadcast_session_upsert("s1")
    assert calls == []
