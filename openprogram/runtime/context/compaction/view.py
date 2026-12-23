"""Frozen DAG input and candidate rendering for context compaction."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from openprogram.state.store.session.nodes import Call, Graph
from openprogram.state.store.session.reading.one_look import one_reading
from openprogram.state.store.session.reading.visibility import render_context
from openprogram.runtime.context.session_dag.render import render_dag_messages
from openprogram.runtime.context.token_accounting.tokens import estimate_history_tokens


def _text(messages: list) -> str:
    """Keep tool arguments/results and visible text; never serialize image bytes."""
    rows = []
    for message in messages:
        blocks = message.content
        if isinstance(blocks, str):
            rows.append(f'{message.role}: {blocks}')
            continue
        for block in blocks:
            kind = getattr(block, 'type', '')
            if kind in ('text', 'thinking'):
                value = getattr(block, 'text', '') or getattr(block, 'thinking', '')
            elif kind == 'toolCall':
                value = json.dumps({'tool': block.name, 'arguments': block.arguments},
                                   ensure_ascii=False, default=str)
            elif kind in ('image', 'video', 'audio'):
                value = f'[{kind} retained in original session record]'
            else:
                value = str(block)
            rows.append(f'{message.role}: {value}')
    return '\n'.join(rows)


@dataclass
class CompactionView:
    graph: Graph
    head_id: str | None
    history: list[dict]
    messages: list
    rendered_ids: list[str]
    audience: str = 'own_prompt'
    reasoning_for: Any = None

    def candidate_messages(self, summary_text: str, cut: int, restored_state: str = '') -> list:
        from openprogram.runtime.context.compaction.persistence import covered_chain_ids, summary_content, SUMMARY_NODE_NAME
        graph = self.graph.with_node(Call(
            id='compaction_candidate', role='llm', name=SUMMARY_NODE_NAME,
            output=summary_content(summary_text, 'user'),
            predecessor=self.history[0].get('predecessor') or None,
            metadata={'covers_ids': covered_chain_ids(self.history[:cut]), 'render_role': 'user',
                      **({'restored_state': restored_state} if restored_state else {})},
        ))
        ids = render_context(graph, head_id=self.head_id, frame_entry_seq=-1)
        return render_dag_messages(
            graph, ids, audience=self.audience, reasoning_for=self.reasoning_for,
        )

    def unchanged(self, db, session_id: str) -> bool:
        """Whether the chain this view was read from still reads the same.

        The chain is the one ending at ``head_id``; where the session's head
        has moved since does not matter. Only what the model reads on that
        chain counts: a write to another branch must not throw away a
        summary that has already been paid for.
        """
        from openprogram.state.store.session.session_node_writer import SessionNodeWriter, load_unfrozen
        current = load_unfrozen(SessionNodeWriter(db, session_id))
        if self.head_id not in current.nodes:
            return False
        if render_context(current, head_id=self.head_id, frame_entry_seq=-1) != self.rendered_ids:
            return False
        return all(current.nodes[i].to_dict() == self.graph.nodes[i].to_dict()
                   for i in self.rendered_ids)


#: Rows from which a view's token counts are made on several threads.
COUNT_TOGETHER_FROM = 64
COUNT_THREADS = 4


def _count_each(rendered_rows: list[list]) -> list[int]:
    """Each row's tokens, in order.

    The tokenizer works without the interpreter lock, so a long
    conversation's rows are counted on :data:`COUNT_THREADS` threads: the
    first count after a start encodes every message (14 million tokens took
    4 s of a 6.5 s count on one thread). Later counts read the remembered
    numbers either way.
    """
    if len(rendered_rows) < COUNT_TOGETHER_FROM:
        return [estimate_history_tokens(rendered) for rendered in rendered_rows]
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=COUNT_THREADS, thread_name_prefix="openprogram-token-count") as pool:
        return list(pool.map(estimate_history_tokens, rendered_rows))


@one_reading()
def load_compaction_view(db, session_id: str, head_id: str | None = None,
                         *, audience: str = 'own_prompt',
                         reasoning_for=None, frozen: bool = True) -> CompactionView:
    """What the chain ending at ``head_id`` reads, frozen for one compaction.

    ``None`` reads the session's head once, here; the view then stays on
    that chain whatever the head does next. ``audience`` is who the render
    is for (``context.prompt_assembly.turn_context``); the context panel passes the
    conversation's, so it counts the notes its requests send.
    ``reasoning_for`` is the model the request goes to: its own replies are
    rendered with their reasoning, as the request sends them, so the panel
    counts it. A summary source passes none and reads no reasoning payload.
    ``frozen=False`` reads the store's own nodes instead of a copy of each:
    the context panel counts them once and keeps no view, so it has nothing
    to compare later.
    """
    from openprogram.runtime.context.compaction.persistence import rendered_history
    from openprogram.state.store.session.session_node_writer import SessionNodeWriter

    head_id = head_id or (db.get_session(session_id) or {}).get('head_id')
    graph = SessionNodeWriter(db, session_id).load(frozen=frozen)
    history = rendered_history(db, session_id, head_id)
    ids = render_context(graph, head_id=head_id, frame_entry_seq=-1)
    from openprogram.runtime.context.session_dag.render import latest_media_id
    media = latest_media_id(graph, ids)
    result_text_cache: dict[str, str] = {}
    messages = render_dag_messages(graph, ids, audience=audience, reasoning_for=reasoning_for,
                                   latest_media=media, _result_text_cache=result_text_cache)
    groups: dict[str, list[str]] = {m['id']: [] for m in history}
    for nid in ids:
        owner = nid
        visited = set()
        while owner and owner not in groups and owner not in visited:
            visited.add(owner)
            node = graph.nodes.get(owner)
            owner = node.caller if node else ''
        if owner in groups:
            groups[owner].append(nid)
    rendered_rows = [
        render_dag_messages(graph, groups[row['id']], audience=audience,
                            reasoning_for=reasoning_for, latest_media=media,
                            _result_text_cache=result_text_cache)
        for row in history
    ]
    enriched = [
        {**row, 'content': _text(rendered), '_context_tokens': tokens}
        for row, rendered, tokens in zip(history, rendered_rows, _count_each(rendered_rows))
    ]
    return CompactionView(
        graph, head_id, enriched, messages, ids,
        audience=audience, reasoning_for=reasoning_for,
    )
