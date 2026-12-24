"""A message in a connected chat channel (Telegram, WeChat, Discord, Slack).

The channel hands each message it takes to :func:`..event_tasks.chat_message`;
nothing is asked at intervals. It has passed the channel's own access list
by then, so a stranger's message starts no task. The message also gets the
channel's usual answer; the task is in addition to it.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from . import Item, Reading, SourceError, cut, fits, one_line

_TEXT = 4000


def item(message: dict[str, Any]) -> Item:
    """The event of one message: ``channel``, ``chat``, ``chat_type``, ``from``, ``text``, ``id``, ``at``, ``files``."""
    who, where = message.get("from") or message.get("from_id") or "?", message["chat"]
    lines = [f"Chat message on {message['channel']}", f"From: {who}", f"Chat: {where} ({message.get('chat_type') or 'direct'})",
             f"Time: {dt.datetime.fromtimestamp(message['at']).strftime('%Y-%m-%d %H:%M')}"]
    if message.get("files"):
        lines.append(f"Files: {', '.join(message['files'])}")
    return Item(key=f"{message['channel']}:{message['account']}:{where}:{message.get('id') or message['at']}",
                title=one_line(f"{message.get('text') or 'file'} — {who}"), at=message["at"],
                text="\n".join(lines) + "\n\n" + cut(str(message.get("text") or ""), _TEXT))


def meant(event: dict[str, Any], message: dict[str, Any]) -> bool:
    """Whether the message is from the channel and the chat the task waits for."""
    return ((not event.get("channel") or event["channel"] == message["channel"])
            and (not event.get("account") or event["account"] == message["account"])
            and (not event.get("chat") or event["chat"] == message["chat"]))


def why_not(event: dict[str, Any], message: dict[str, Any]) -> tuple[str, str] | None:
    if not fits(event.get("from") or "", f"{message.get('from') or ''}\n{message.get('from_id') or ''}"):
        return f"the sender does not fit {event['from']}", f"发送者不符合 {event['from']}"
    if not fits(event.get("contains") or "", str(message.get("text") or "")):
        return f"the text does not have {event['contains']}", f"内容中没有 {event['contains']}"
    return None


def connected(event: dict[str, Any]) -> None:
    """:class:`SourceError` when the channel the task waits for is not connected."""
    from openprogram.runtime import channel_link

    try:
        accounts = channel_link.account_ids(event["channel"]) if event.get("channel") else None
    except (channel_link.ChannelsUnavailable, KeyError, ValueError):
        return  # not the Worker's process: only it runs the channels
    if accounts is not None and not accounts:
        raise SourceError(f"{event['channel']} is not connected. Set it up on the Channels page.",
                          f"{event['channel']} 未连接。请在“聊天渠道”页面设置。")


def check(event: dict[str, Any], seen: Any, now: float) -> Reading:
    connected(event)
    return Reading(seen=True, note=("Messages arrive by themselves; nothing is checked.", "消息会自动送达，无需检查。"))


def newest(event: dict[str, Any], now: float) -> Reading:
    connected(event)
    return Reading(note=("Earlier messages cannot be read back. Create the task, then send a message that fits: "
                         "it appears in the task's list.",
                         "无法读取之前的消息。请先创建任务，再发送一条符合条件的消息，它会出现在任务的列表中。"))


__all__ = ["check", "connected", "item", "meant", "newest", "why_not"]
