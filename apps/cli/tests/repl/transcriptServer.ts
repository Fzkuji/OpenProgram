/**
 * The Worker's side of a transcript, for tests that name only what happens in
 * a turn. A read written as `messages` is sent as turns with their window; the
 * text, calls and end of a reply change its row by numbered updates, in the
 * order the Worker sends them (the recordings under
 * `apps/web/tests/chat/transcript/recordings`).
 */
type Frame = Record<string, any>;
interface Reply { rowId: string; turnId: string; blocks: Frame[]; content: string }
interface View { revision: number; rows: Map<string, string>; replies: Map<string, Reply>; last: string | null }

export class TranscriptServer {
  private views = new Map<string, View>();
  private sent = new Map<string, string>();
  /** The replies as they stood on any connection: a read holds their steps. */
  private known = new Map<string, Reply>();

  /** A message arrived, whose text the row of it will have. */
  received(chat: Frame): void {
    if (chat.client_request_id) this.sent.set(chat.client_request_id, chat.text);
  }

  /** The connection, or one of its conversations, was left. */
  leave(sessionId?: string): void {
    if (sessionId) this.views.delete(sessionId);
    else this.views.clear();
  }

  frames(frame: Frame): Frame[] {
    const data = frame.data ?? {};
    if (frame.type === 'session_loaded' && data.messages) return [this.read(frame)];
    if (frame.type === 'chat_ack') return this.acknowledge(frame);
    const view = this.views.get(data.session_id);
    if (frame.type !== 'chat_response' || !view || !data.msg_id) return [frame];
    const event = data.event ?? {};
    if (data.type === 'stream_event' && (event.type === 'text' || event.type === 'thinking')) {
      const { reply, frames } = this.replyOf(view, data);
      if (event.type === 'text') reply.content += (event.separator ?? '') + event.text;
      let index = reply.blocks.length - 1;
      if (reply.blocks[index]?.type !== event.type) {
        index += 1;
        reply.blocks.push({ id: `${event.type}:${index}`, type: event.type, text: '' });
      }
      const block = reply.blocks[index]!;
      const offset = block.text.length;
      block.text += event.text;
      return [...frames, { ...frame, data: { ...data, row_id: reply.rowId, item_id: block.id, item_index: index, offset } }];
    }
    if (data.type === 'stream_event' && (event.type === 'tool_use' || event.type === 'tool_result')) {
      const { reply, frames } = this.replyOf(view, data);
      const { type, tool, input, result, is_error, tool_call_id, full_output } = event;
      let index = reply.blocks.findLastIndex((block) => block.type === 'tool' && result !== undefined
        && (tool_call_id ? block.tool_call_id === tool_call_id : block.tool === tool && block.result === undefined));
      if (type === 'tool_use') {
        index = reply.blocks.length;
        reply.blocks.push({ id: `tool:${index}`, type: 'tool', tool, input, tool_call_id, state: 'running' });
      } else if (index >= 0) Object.assign(reply.blocks[index]!, { result: result ?? '', is_error, full_output, state: is_error ? 'failed' : 'done' });
      return [...frames, this.update(view, data.session_id, [{
        kind: 'item_upsert', turnId: reply.turnId, rowId: reply.rowId, list: 'blocks', index, item: { ...reply.blocks[index] },
      }])];
    }
    // A result of a turn that is not in this conversation changes no row.
    if ((data.type === 'result' && view.rows.has(data.msg_id)) || (data.type === 'error' && view.replies.has(data.msg_id))) {
      const { reply, frames } = this.replyOf(view, data);
      if (data.type === 'result') reply.content = data.content;
      if (!reply.blocks.length && reply.content) reply.blocks = [{ type: 'text', text: reply.content }];
      view.replies.delete(data.msg_id);
      return [...frames, this.row(view, data.session_id, reply, data.type === 'result' ? 'done' : 'error'), frame];
    }
    return [frame];
  }

  private read(frame: Frame): Frame {
    const { messages, run_task: task, ...data } = frame.data;
    const view: View = { revision: (this.views.get(data.id)?.revision ?? 0) + 1, rows: new Map(), replies: new Map(), last: null };
    this.views.set(data.id, view);
    const turns: Frame[] = [];
    (messages as Frame[]).forEach((message, index) => {
      const id = message.id ?? `row-${index}`;
      if (!turns.length || message.role === 'user') turns.push({ id, rows: [] });
      const turnId = turns.at(-1)!.id;
      const running = !!task?.execution_id && message.role === 'assistant' && id === (task.reply_id ?? `${task.msg_id}_reply`);
      const known = this.known.get(id);
      const request = message.role === 'user' ? [...this.sent].find(([, text]) => text === message.content)?.[0] : undefined;
      const blocks = message.role !== 'assistant' ? undefined : [...known?.blocks ?? []].map((block) => ({ ...block }));
      if (blocks) {
        // The stored reply goes on from what was sent of it.
        const missing = message.content.startsWith(known?.content ?? '') ? message.content.slice(known?.content.length ?? 0) : message.content;
        if (blocks.at(-1)?.type === 'text') blocks.at(-1)!.text += missing;
        else if (missing) blocks.push({ id: `text:${blocks.length}`, type: 'text', text: missing });
        const reply = { rowId: id, turnId, blocks, content: message.content };
        this.known.set(id, reply);
        if (running) view.replies.set(task.msg_id, reply);
      }
      turns.at(-1)!.rows.push({
        id, role: message.role, rowKind: message.role === 'system' ? 'system_text' : message.role,
        content: message.content, status: running ? 'running' : 'done',
        ...(request ? { clientRequestId: request } : {}),
        ...(blocks ? { blocks: blocks.map((block) => ({ ...block })) } : {}),
      });
      view.rows.set(id, turnId);
      view.last = turnId;
    });
    const window = {
      head_id: view.last, revision: view.revision, stamp: `record:${view.revision}`, before: null, after: null, start: 0, end: turns.length, total: turns.length,
    };
    return { ...frame, data: { ...data, run_task: task, turns, window } };
  }

  private acknowledge(frame: Frame): Frame[] {
    const { session_id, msg_id, client_request_id } = frame.data;
    const turn = { id: msg_id, rows: [{
      id: msg_id, role: 'user', rowKind: 'user', status: 'done', clientRequestId: client_request_id,
      content: this.sent.get(client_request_id) ?? '',
    }] };
    const held = this.views.get(session_id);
    if (held) {
      if (held.rows.has(msg_id)) return [frame];
      const after = held.last;
      held.rows.set(msg_id, msg_id);
      held.last = msg_id;
      return [frame, this.update(held, session_id, [{ kind: 'turn_upsert', turn, afterTurnId: after }])];
    }
    this.views.set(session_id, { revision: 1, rows: new Map([[msg_id, msg_id]]), replies: new Map(), last: msg_id });
    const window = { head_id: msg_id, revision: 1, stamp: 'record:1', before: null, after: null, start: 0, end: 1, total: 1 };
    return [{ ...frame, data: { ...frame.data, first_read: { turns: [turn], window } } }];
  }

  /** The reply of a turn; the first thing said of one makes its row. */
  private replyOf(view: View, { session_id, msg_id, assistant_msg_id }: Frame): { reply: Reply; frames: Frame[] } {
    const held = view.replies.get(msg_id);
    if (held) return { reply: held, frames: [] };
    const reply = { rowId: assistant_msg_id ?? `${msg_id}_reply`, turnId: msg_id, blocks: [], content: '' };
    view.replies.set(msg_id, reply);
    this.known.set(reply.rowId, reply);
    return { reply, frames: [this.row(view, session_id, reply, 'running')] };
  }

  private row(view: View, sessionId: string, { rowId, turnId, blocks, content }: Reply, status: string): Frame {
    const isNew = !view.rows.has(rowId);
    const row = { id: rowId, role: 'assistant', rowKind: 'assistant', status, content, blocks: blocks.map((block) => ({ ...block })) };
    view.rows.set(rowId, turnId);
    if (isNew && !view.rows.has(turnId)) {
      // The turn of another client: its opener was never read here.
      view.rows.set(turnId, turnId);
      const after = view.last;
      view.last = turnId;
      return this.update(view, sessionId, [{ kind: 'turn_upsert', turn: { id: turnId, rows: [row] }, afterTurnId: after }]);
    }
    return this.update(view, sessionId, [{ kind: 'row_upsert', turnId, afterRowId: turnId, row }]);
  }

  private update(view: View, sessionId: string, changes: Frame[]): Frame {
    const previous = view.revision;
    view.revision += 1;
    return { type: 'transcript_update', data: {
      session_id: sessionId, view: sessionId, previous, revision: view.revision, stamp: `record:${view.revision}`, changes: structuredClone(changes),
    } };
  }
}
