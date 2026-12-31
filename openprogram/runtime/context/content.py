"""What the runtime does with a Context on a model request.

A :class:`~openprogram.runtime.context.model.Context` is the user's object:
named content, providers and a history selection. These functions are the
runtime's side of it: they resolve and render the content into a request,
narrow the history the request sees, and record a ``history="thread"`` turn.
They are not part of the Context API.
"""
from __future__ import annotations

import inspect
import json
from copy import deepcopy
from typing import Any

from openprogram.runtime.context.model import Context, resolve_provider


def resolve_blocks(context: Context) -> dict[str, Any]:
    """Resolve and freeze the named content for one request."""
    result = deepcopy(context._blocks)
    with context.bind():
        for name, provider in context._providers.items():
            result[name] = resolve_provider(context, name, provider)
    return result


def render_blocks(context: Context) -> list:
    """Resolve the named content once, as text blocks for a provider request."""
    from openprogram.models.providers.types import TextContent
    blocks = []
    for name, value in resolve_blocks(context).items():
        if value is None or value == '':
            continue
        value = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        blocks.append(TextContent(text=f'{name}:\n{value}'))
    return blocks


def add_to_messages(context: Context, messages, *, blocks=None, carrier: list | None = None):
    """Add the named content to the last user message, never to system authority.

    A runtime note after that message does not take the content from it.

    ``carrier`` is the caller's place for the message that carries it: the
    same content on the same message is the same object in its next request.
    """
    from openprogram.models.providers.shared.message_history import history, is_from_someone
    from openprogram.models.providers.types import TextContent
    blocks = render_blocks(context) if blocks is None else blocks
    result = list(messages)
    users = history(result).where(is_from_someone)[0] if blocks else []
    if users:
        message = result[users[-1]]
        if not (carrier and carrier[0] is message and carrier[1] == blocks):
            content = list(message.content) if isinstance(message.content, list) else [TextContent(text=message.content)]
            carrier = [] if carrier is None else carrier
            carrier[:] = message, blocks, message.model_copy(update={'content': blocks + content})
        result[users[-1]] = carrier[2]
    return result


def filter_history(context: Context, history):
    """Narrow an already authorized branch before model preparation."""
    if context.history in (None, "thread"):
        return []
    if context.store is None or (context.history == "chat" and not context.excluded_call_ids):
        return list(history)
    graph = context.store.load()
    ids = [row['id'] for row in history if row.get('id') in graph.nodes]
    selected = set(select_history(context, graph, ids))
    return [row for row in history if row.get('id') in selected]


def validate_history_selector(selector) -> None:
    """Reject known async selectors even when the visible graph is empty."""
    if callable(selector):
        for target in (selector, type(selector).__call__):
            if inspect.iscoroutinefunction(target) or inspect.isasyncgenfunction(target):
                raise TypeError("History selector must return a synchronous value.")


def select_history(context: Context, graph, read_ids: list[str], *,
                   call_id: str | None = None) -> list[str]:
    """Filter IDs already selected by the DAG visibility policy.

    It cannot restore IDs excluded by DAG authority, branch, or
    render-range rules.
    """
    validate_history_selector(context.history)
    scope_id = context.call_id or call_id
    excluded = set(context.excluded_call_ids)
    scope_node = graph.nodes.get(scope_id)
    task_id = (scope_node.metadata or {}).get("task_id") if scope_node is not None else None
    if task_id:
        branch = scope_node
        visited = set()
        while branch.caller and branch.caller not in visited:
            visited.add(branch.id)
            parent = graph.nodes.get(branch.caller)
            if parent is None or (parent.metadata or {}).get("task_id") != task_id:
                break
            branch = parent
        ancestors = set()
        current = branch.caller
        while current and current not in ancestors:
            ancestors.add(current)
            node = graph.nodes.get(current)
            current = node.caller if node is not None else None
        # A sibling task can start after this branch entered. Include
        # those new sibling roots in the exclusion snapshot at read time.
        for node in graph.backwards():
            if node.seq < branch.seq:
                break
            other_task = (node.metadata or {}).get("task_id")
            if other_task and other_task != task_id and node.caller in ancestors:
                excluded.add(node.id)

    def selected(node_id: str) -> bool:
        current = node_id
        seen = set()
        while current and current not in seen:
            if current in excluded:
                return False
            seen.add(current)
            node = graph.nodes.get(current)
            current = node.caller if node is not None else None
        if callable(context.history):
            value = context.history(graph.nodes[node_id], context)
            if inspect.isawaitable(value) or inspect.isasyncgen(value):
                if inspect.iscoroutine(value):
                    value.close()
                raise TypeError("History selector must return a synchronous value.")
            return bool(value)
        return context.history == "chat"

    deduped = list(dict.fromkeys(node_id for node_id in read_ids if selected(node_id)))
    if callable(context.history) or excluded:
        from openprogram.state.store.session.reading.visibility import close_causal_ids

        return close_causal_ids(graph, list(read_ids), set(deduped), excluded=excluded)
    return deduped


def record_turn(context: Context, prompt: Any, reply: Any) -> None:
    """Add one call's prompt and reply to the context's thread (``history="thread"``)."""
    if context.history != "thread":
        return
    context._thread.append({"role": "user", "text": _turn_text(prompt)})
    context._thread.append({"role": "assistant", "text": _turn_text(reply)})


def _turn_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(str(block.get("text", "")) for block in value
                         if isinstance(block, dict) and block.get("type") == "text")
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return str(value)


__all__ = [
    "add_to_messages",
    "filter_history",
    "record_turn",
    "render_blocks",
    "resolve_blocks",
    "select_history",
]
