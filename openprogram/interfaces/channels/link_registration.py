"""The channels interface's implementation of the core's channel link.

``openprogram.runtime.channel_link`` is how core code sends to a channel
conversation, reads an Agent's channel bindings and posts into the running
channel turn's chat without importing this interface. This module implements
it with :mod:`.outbound`, :mod:`._transport`, :mod:`.accounts`,
:mod:`.bindings`, :mod:`._active_turns` and :mod:`.bound_reply`, and registers it when
``openprogram.interfaces.channels`` is imported.

Every operation looks its implementation up when it runs, so a test that
patches one of those modules is seen.
"""
from __future__ import annotations

from typing import Any

from openprogram.runtime import channel_link


class Channels:
    """Outbound sends, account and binding lookups, the running channel turn,
    and bound chats' replies."""

    def send_message(self, channel: str, account_id: str, peer_id: str, text: str) -> Any:
        from openprogram.interfaces.channels import outbound
        return outbound.send_full(channel, account_id, peer_id, text)

    def post_message(self, channel: str, account_id: str, peer_id: str, text: str,
                     *, thread_id: str = "") -> Any:
        from openprogram.interfaces.channels.delivery import _transport
        if thread_id:
            return _transport.post_message(channel, account_id, peer_id, text,
                                           thread_id=thread_id)
        return _transport.post_message(channel, account_id, peer_id, text)

    def account_ids(self, channel: str) -> list[str]:
        from openprogram.interfaces.channels import accounts
        return [account.account_id for account in accounts.list_accounts(channel)]

    def peer_bindings(self, agent_id: str) -> list[dict[str, Any]]:
        from openprogram.interfaces.channels import bindings
        return bindings.list_for_agent(agent_id)

    def remove_agent_bindings(self, agent_id: str) -> int:
        from openprogram.interfaces.channels import bindings
        return bindings.remove_for_agent(agent_id)

    def active_turn(self, session_id: str) -> Any:
        from openprogram.interfaces.channels.inbound import _active_turns
        return _active_turns.get(session_id)

    def take_send(self, session_id: str) -> bool:
        from openprogram.interfaces.channels.inbound import _active_turns
        return _active_turns.take_send(session_id)

    def sends_per_turn(self) -> int:
        from openprogram.interfaces.channels.inbound import _active_turns
        return _active_turns.MAX_SENDS_PER_TURN

    def owner_peer(self, channel: str, account_id: str) -> str:
        from openprogram.interfaces.channels import accounts
        return accounts.owner_peer_id(channel, account_id)

    def upload_marked_files(self, channel: str, account_id: str, peer_id: str, text: str,
                            attached_files: Any) -> str:
        from openprogram.interfaces.channels.inbound._conversation import _deliver_outbound_files
        return _deliver_outbound_files(channel, account_id, peer_id, text, attached_files=attached_files)

    def open_reply(self, channel: str, account_id: str, peer_id: str, *, flatten: bool = False,
                   thread_id: str = "") -> Any:
        from openprogram.interfaces.channels.delivery import bound_reply
        return bound_reply.open_reply(channel, account_id, peer_id, flatten=flatten,
                                      thread_id=thread_id)

    def limit_line(self, view: dict[str, Any], chat: tuple[str, str, str]) -> str:
        from openprogram.host._platform.language import speaking
        from openprogram.interfaces.channels.inbound import _language
        from openprogram.interfaces.channels.inbound._limits import limit_line
        with speaking(_language.of_chat(*chat)):
            return limit_line(view)

    def flatten_tables(self, text: str) -> str:
        from openprogram.interfaces.channels.delivery import _format
        return _format.flatten_tables(text)


channel_link.register(Channels())
