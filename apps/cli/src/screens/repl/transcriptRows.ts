/**
 * The transcript on screen: the Worker's rows, as the Web holds them, and what
 * the terminal draws of them.
 *
 * Reads, numbered updates and text frames change the rows through the Web's own
 * reducer (`apps/web/lib/chat/transcript/model`). Kept beside a row is only
 * what the terminal alone knows of it: since which block it was watched, when
 * its calls ran, and the words the person typed.
 */
import {
  applyLocalChange, applyTextFrame, applyTranscriptChanges, viewHoldsTurn, withFrameOnlyFields,
  type LocalRow, type TextFrame, type UpdateEffect, type ViewRows,
} from '../../../../web/lib/chat/transcript/model/apply-transcript-update.ts';
import { isCallOpen } from '../../../../web/lib/chat/transcript/model/call-state.ts';
import { isOpen, isSettled } from '../../../../web/lib/chat/transcript/model/row-status.ts';
import { positionOf, wholeTurns } from '../../../../web/lib/chat/transcript/model/resume.ts';
import type { AssistantBlock, ChatMsg } from '../../../../web/lib/chat/transcript/model/rows.ts';
import { answeredBy, autoReason, switchLine } from '../../../../web/lib/models/auto-model.ts';
import { rowsOfTurns } from '../../../../web/lib/chat/transcript/model/turn-rows.ts';
import type { Row, Since, TranscriptChange, TranscriptUpdate, Turn as WireTurn } from '../../../../web/lib/chat/transcript/model/wire-types.generated.ts';
import type { TodoItem, ToolCall, Turn, TurnBlock } from '../../components/Turn.js';
import type { TranscriptPage } from '../../ws/client.js';
import { UNSAID_FAILURE } from '../../ws/wire.generated.js';
import { toolKind } from '../../components/tools/toolView.js';
import { editStartLine } from './wsHandlers/streamingHelpers.js';
import { tr } from '../../i18n.js';

/** What only this terminal knows of one block of a watched reply. */
interface BlockNote {
  startedAt: number;
  endedAt?: number;
  startLine?: number;
  board?: TodoItem[];
  boardTitle?: string;
}

/** A reply this terminal watched. Any other row is drawn as its text. */
interface Watched {
  /** The first block that is drawn as its own; the text before it is one block. */
  from: number;
  /** Blocks before this one were withdrawn while the reply ran. */
  skip: number;
  notes: Readonly<Record<number, BlockNote>>;
  /** The run ended although the row does not say so yet. */
  over?: boolean;
  hidden?: boolean;
}

export interface Drawn {
  committed: Turn[];
  streaming: Turn | null;
  /** The last reply, when a usage limit ended it. */
  limitedReply?: string;
}

const PASSAGE = '\n\n';
const textOf = (blocks: readonly AssistantBlock[]): string =>
  blocks.flatMap((block) => (block.type === 'text' && block.text ? [block.text] : [])).join(PASSAGE);

const inputText = (input: unknown): string | undefined =>
  typeof input === 'string' ? input || undefined : input && typeof input === 'object' ? JSON.stringify(input) : undefined;

function toolCall(row: ChatMsg, block: AssistantBlock, index: number, watched: Watched): ToolCall {
  const { startedAt, endedAt, startLine, board, boardTitle } = watched.notes[index] ?? {};
  const total = (block.full_output as { total_lines?: number | null } | undefined)?.total_lines;
  return {
    id: `${row.id}-t${index}`,
    ...(block.tool_call_id ? { callId: block.tool_call_id } : {}),
    tool: block.tool ?? '',
    input: inputText(block.input),
    // How a call ended that was open when its run ended here is not told yet.
    ...(watched.over && isCallOpen(block) ? { state: 'unknown' as const }
      : { state: block.state ?? 'unknown', reason: block.reason, note: block.note }),
    result: typeof block.result === 'string' ? block.result : undefined,
    startedAt, endedAt,
    ...(typeof total === 'number' ? { totalLines: total } : {}),
    ...(startLine !== undefined ? { startLine } : {}),
    ...(board ? { board } : {}),
    ...(boardTitle ? { boardTitle } : {}),
  };
}

function replyBlocks(row: ChatMsg, watched: Watched): TurnBlock[] {
  const blocks = row.blocks ?? [];
  // A finished reply may hold only what came after a withdrawn part.
  const skip = blocks.length > watched.skip ? watched.skip : isSettled(row.status) ? 0 : blocks.length;
  const from = Math.max(watched.from, skip);
  const before = textOf(blocks.slice(skip, from));
  const drawn: TurnBlock[] = before ? [{ kind: 'text', text: before }] : [];
  for (let index = from; index < blocks.length; index += 1) {
    const block = blocks[index]!;
    if (block.type === 'tool') drawn.push({ kind: 'tool', call: toolCall(row, block, index, watched) });
    else if (block.type === 'text' && block.text) drawn.push({ kind: 'text', text: block.text });
    else if (block.type === 'thinking' && block.text) {
      const { startedAt, endedAt } = watched.notes[index] ?? {};
      drawn.push({ kind: 'thinking', text: block.text, startedAt, endedAt });
    }
  }
  return drawn;
}

const isLimited = (row: ChatMsg): boolean => row.role === 'assistant' && isSettled(row.status)
  && (row.errorCause?.cause === 'quota_exhausted' || row.errorReason === 'rate_limit');


/** The model Auto chose for a finished reply and why, and what failed before it answered. */
function footnoteOf(row: ChatMsg): string | undefined {
  if (!isSettled(row.status) || !(row.autoChoice || row.modelSwitch?.length)) return undefined;
  const name = (ref: string | undefined): string => answeredBy(ref, undefined)?.name ?? ref ?? '';
  const why = row.autoChoice ? `Auto${tr(':', '：')} ${autoReason(row.autoChoice.why, tr)}` : '';
  const others = row.modelSwitch?.length
    ? switchLine(row.modelSwitch, row.status === 'error' ? null : row.modelRef ?? null, name, tr) : '';
  return [others ? '' : name(row.modelRef), why, others].filter(Boolean).join(' · ');
}

/** Why a reply failed: the Worker's sentence, or that it failed, and the raw text below. */
function failureOf(row: ChatMsg): Turn['failure'] {
  if (row.status !== 'error' || row.rowKind !== 'assistant') return undefined;
  const said = row.errorHeadline ? tr(row.errorHeadline, row.errorHeadlineZh || row.errorHeadline)
    : tr(UNSAID_FAILURE.message, UNSAID_FAILURE.message_zh);
  return { said, ...(row.errorDetail ? { detail: row.errorDetail } : {}) };
}

/** The steps of a recorded task are written for the model alone, like the card of the web interface says. */
const RECORDING_BLOCK = /<recorded-demonstration([^>]*)>[\s\S]*?<\/recorded-demonstration>/g;

export function recordingLabel(steps: number): string {
  return tr(`[Recorded demonstration · ${steps} ${steps === 1 ? 'step' : 'steps'}]`, `[录制的演示 · ${steps} 步]`);
}

export const withoutSteps = (text: string): string =>
  text.replace(RECORDING_BLOCK, (_block, facts: string) => recordingLabel(Number(/\bsteps="(\d+)"/.exec(facts)?.[1] ?? 0)));

/** The notice of a message that was given back says why in the person's language. */
const inOwnWords = (text: string, notice: ChatMsg['notice']): string => (notice ?? []).reduce(
  (shown, { line, message, message_zh }) => message ? shown.replace(line, () => tr(message, message_zh || message)) : shown, text);

/** A row as the terminal draws it; null when it has nothing to show. */
function turnOf(row: ChatMsg, watched: Watched | undefined, typed: string | undefined, streaming: boolean): Turn | null {
  if (watched?.hidden) return null;
  const said = typed ?? (row.content || textOf(row.blocks ?? []));
  const text = row.role === 'user' ? inOwnWords(withoutSteps(said), row.notice) : said;
  if (row.role !== 'assistant') return text ? { id: row.id, role: row.role === 'user' ? 'user' : 'system', text } : null;
  const blocks = watched ? replyBlocks(row, watched) : [];
  const failure = failureOf(row);
  if (!blocks.length && !failure && (!text || (watched && !isSettled(row.status)))) return null;
  const footnote = footnoteOf(row);
  return {
    id: row.id, role: 'assistant', text,
    ...(footnote ? { footnote } : {}),
    ...(failure ? { failure } : {}),
    ...(watched ? { blocks: blocks.length || !text ? blocks : [{ kind: 'text', text }] } : {}),
    ...(streaming ? { streaming } : {}),
  };
}

export class TranscriptRows {
  private view: ViewRows = { order: [], rows: {} };
  /** The turns this terminal holds, oldest first; `start` counts the older ones. */
  private turns: string[] = [];
  private start = 0;
  private revision: number | undefined;
  /** The stamp of the last read or update; what changes after it is asked for with it. */
  private stamp: string | undefined;
  /** A change can have been missed: `stamp` stays before it, and a read that says
   *  nothing of the turns before it (`joins`) replaces them, until the next read. */
  private isBehind = false;
  private watched = new Map<string, Watched>();
  /** The words shown for a row where they differ from the stored ones. */
  private typed = new Map<string, string>();
  /** Replies that came from a chat application: their text alone is drawn. */
  private plain = new Set<string>();
  /** The rows /clear took away: the Worker still names them. */
  private cleared = new Set<string>();
  private cache = new Map<string, { row: ChatMsg; watched?: Watched; typed?: string; streaming: boolean; turn: Turn | null }>();
  private notices = 0;
  drawn: Drawn = { committed: [], streaming: null };
  /** Counts the pages put before the first turn, for the scroll position. */
  olderPages = 0;
  private isWithheld = false;
  /** The last reply when a usage limit ended it, also after /clear. */
  private limited: string | undefined;

  constructor(private readonly changed: (drawn: Drawn) => void) {}

  get streaming(): Turn | null { return this.drawn.streaming; }
  /** The turn that older ones are asked for by; undefined when none is left. */
  get before(): string | undefined { return this.start > 0 ? this.turns[0] : undefined; }
  /** Whether updates can be applied: a read said where the rows stand. */
  get isRead(): boolean { return this.revision !== undefined; }
  /** Where this terminal stands, for the read after a lost connection; undefined
   *  when it does not hold its turns whole. */
  get position(): Since | undefined {
    const first = this.turns[0], last = this.turns.at(-1);
    if (this.revision === undefined || !this.stamp || !first || !last || this.cleared.size) return undefined;
    return positionOf(this.stamp, first, last, Object.values(this.view.rows));
  }
  /** The answer to such a read with the rows it only names; undefined when one is not held. */
  whole(page: TranscriptPage): TranscriptPage | undefined {
    const turns = wholeTurns((page.turns ?? []) as unknown as WireTurn[], this.view.rows);
    return turns && { ...page, turns: turns as unknown as TranscriptPage['turns'] };
  }
  /** The connection was lost: what changes now is not told here. */
  loseTouch(): void { this.isBehind = true; }
  holds(rowId: string | undefined): boolean { return !!rowId && !!this.view.rows[rowId]; }
  /** Whether a row is the message of this send. */
  hasRequest(requestId: string): boolean { return Object.values(this.view.rows).some((row) => row.clientRequestId === requestId); }

  /** Most recent settled assistant turn eligible for /undo (revert) or /redo (reapply). */
  lastFileTurn(direction: 'revert' | 'reapply'): { msgId: string; fileCount?: number; reverted?: boolean } | null {
    let fallback: { msgId: string; reverted?: boolean } | null = null;
    for (let i = this.view.order.length - 1; i >= 0; i -= 1) {
      const row = this.view.rows[this.view.order[i]!];
      if (!row || row.role !== 'assistant' || !isSettled(row.status)) continue;
      const reverted = Boolean(row.reverted);
      if ((direction === 'revert') === reverted) continue;
      const fileCount = row.turnFiles?.file_count ?? row.turnFiles?.files?.length ?? 0;
      if (fileCount > 0) return { msgId: row.id, fileCount, reverted };
      if (!fallback) fallback = { msgId: row.id, reverted };
    }
    return fallback;
  }

  /** While withheld, changes are taken in and shown together at the end. */
  withhold(isWithheld: boolean): void {
    this.isWithheld = isWithheld;
    if (!isWithheld) this.changed(this.drawn);
  }

  /** Another conversation, or none. */
  reset(): void {
    this.view = { order: [], rows: {} };
    this.turns = [];
    this.start = 0;
    this.revision = undefined;
    this.watched.clear();
    this.typed.clear();
    this.plain.clear();
    this.cleared.clear();
    this.draw();
  }

  /** The rows stay until the next read, but none of them runs here any more. */
  leave(): void {
    this.revision = undefined;
    this.turns = [];
    this.start = 0;
    this.note(this.openReply()?.id, { hidden: true });
    this.draw();
  }

  /** /clear: what is shown goes, the running reply stays. */
  clear(): void {
    const reply = this.openReply();
    for (const id of this.view.order) if (id !== reply?.id) this.cleared.add(id);
    this.view = reply ? { order: [reply.id], rows: { [reply.id]: reply } } : { order: [], rows: {} };
    this.start = 0;
    this.draw();
  }

  /** The read of a conversation takes the place of what was shown, except for
   *  older pages of the same branch. The reply that was being written keeps its
   *  steps; one the read does not have stays. `own` says that its run goes on,
   *  `running` that any run does. */
  load({ turns = [], window }: TranscriptPage, own: boolean, running = own): void {
    const shown = this.openReply();
    const kept = shown && this.watched.get(shown.id);
    const rows = rowsOfTurns(turns);
    const older = this.place(turns, window).filter((row) => !row.localAnchor);
    this.cleared.clear();
    this.watched.clear();
    this.plain.clear();
    const answered = new Set(rows.map((row) => row.clientRequestId));
    const unsent = this.view.order.map((id) => this.view.rows[id]!)
      .filter((row) => row.localAnchor === 'tail' && row.status === 'pending' && !answered.has(row.clientRequestId));
    this.typed.clear();
    for (const row of unsent) this.typed.set(row.clientRequestId ?? row.id, row.content);
    const all = [...older, ...rows, ...unsent];
    if (shown && this.drawn.streaming && !all.some((row) => row.id === shown.id)) {
      const next = all.findIndex((row) => row.role === 'assistant' && isOpen(row.status));
      all.splice(next < 0 ? all.length : next, 0, { ...shown, localAnchor: 'tail' });
    }
    this.view = { order: all.map((row) => row.id), rows: Object.fromEntries(all.map((row) => [row.id, row])) };
    if (shown && kept) this.watched.set(shown.id, { ...kept, over: !own });
    const reply = this.openReply();
    if (reply && !this.watched.has(reply.id)) this.watch(reply.id, reply.blocks?.length ?? 0);
    if (!running) this.close();
    else this.draw();
  }

  /** The newest page replaces the rows of its turns and of all after them.
   *  Rows drawn here only keep the row before them, and a watched reply its steps. */
  merge({ turns = [], window }: TranscriptPage): void {
    // An acknowledgement that came late holds an older read.
    if (window && this.revision !== undefined && window.revision < this.revision) return;
    if (this.turns.length && turns.length && !turns.some((turn) => this.turns.includes(turn.id))) {
      // More turns came than one page holds: the page is what is shown now.
      this.load({ turns, window }, true);
      return;
    }
    const held = this.view;
    // The page can reach further back than the read before it.
    if (turns.findIndex((turn) => turn.id === this.turns[0]) > 0) this.olderPages += 1;
    const older = this.place(turns, window);
    // What /clear took away stays away: its rows, and the turns before them.
    const since = turns.findLastIndex((turn) => this.cleared.has(turn.id));
    const page = rowsOfTurns(turns.slice(Math.max(since, 0))).filter((row) => !this.cleared.has(row.id))
      .map((row) => withFrameOnlyFields(row, held.rows[row.id]));
    const rows: Record<string, ChatMsg> = Object.fromEntries([...older, ...page].map((row) => [row.id, row]));
    const order = Object.keys(rows);
    let before: string | undefined;
    for (const id of held.order) {
      const row = held.rows[id]!;
      if (row.localAnchor && !rows[id]) {
        const answer = row.clientRequestId && page.find((stored) => stored.clientRequestId === row.clientRequestId);
        if (answer) {
          before = answer.id;
          continue;
        }
        rows[id] = row;
        order.splice(row.localAnchor === 'tail' ? order.length : before === undefined ? 0 : order.indexOf(before) + 1, 0, id);
      }
      if (rows[id]) before = id;
    }
    this.view = { order, rows };
    this.follow(held.rows, true);
    this.draw();
  }

  /** Note which turns a read of the newest page leaves held; the rows before it that stay. */
  private place(turns: NonNullable<TranscriptPage['turns']>, window: TranscriptPage['window']): ChatMsg[] {
    const at = turns[0] ? this.turns.indexOf(turns[0].id) : -1;
    const first = turns[0] ? this.view.order.indexOf(turns[0].id) : -1;
    const isJoined = at > 0 && first > 0 && !!window && this.start + at === window.start && (!!window.joins || !this.isBehind);
    this.turns = [...(isJoined ? this.turns.slice(0, at) : []), ...turns.map((turn) => turn.id)];
    // Nothing before what /clear took away is read again.
    if (!isJoined) this.start = this.cleared.size ? 0 : window?.start ?? 0;
    this.revision = window?.revision;
    this.stamp = window?.stamp;
    this.isBehind = false;
    return isJoined ? this.view.order.slice(0, first).map((id) => this.view.rows[id]!) : [];
  }

  /** An older page goes before everything shown. */
  prepend({ turns = [], window }: TranscriptPage): void {
    // What it was asked to go before is no longer the first turn held.
    if (window && window.end !== this.start) return;
    const rows = rowsOfTurns(turns).filter((row) => !this.view.rows[row.id]);
    this.view = {
      ...this.view, order: [...rows.map((row) => row.id), ...this.view.order],
      rows: { ...Object.fromEntries(rows.map((row) => [row.id, row])), ...this.view.rows },
    };
    this.turns = [...turns.map((turn) => turn.id).filter((id) => !this.turns.includes(id)), ...this.turns];
    this.start = window?.start ?? 0;
    this.olderPages += 1;
    this.draw();
  }

  /** A numbered update. `read` names the read it asks for: the newest page
   *  after a gap, or the whole conversation when its branch changed.
   *  `calls` are the tool calls it started. */
  update({ previous, revision, stamp, changes }: TranscriptUpdate): { read?: 'page' | 'conversation'; calls: AssistantBlock[] } {
    // Nothing is held before the first read, and a read can be newer than an update.
    if (this.revision === undefined || revision <= this.revision) return { calls: [] };
    // Said also when an update before it was lost: only a whole read brings another branch.
    const stale = changes.find((change) => change.kind === 'window_stale');
    if (stale || previous !== this.revision) this.isBehind = true;
    if (stale) return { read: stale.reason === 'branch' ? 'conversation' : 'page', calls: [] };
    if (previous !== this.revision) return { read: 'page', calls: [] };
    const { effects, calls } = this.change(changes.filter((change) => !this.isCleared(change)));
    this.revision = revision;
    const isWhole = !effects.some((effect) => effect.kind === 'read_turn');
    // What is still to be read counts as not received, also when later changes are.
    if (!isWhole) this.isBehind = true;
    if (!this.isBehind) this.stamp = stamp;
    this.draw();
    return { read: isWhole ? undefined : 'page', calls };
  }

  /** A text frame of the running reply. False when one before it was lost. */
  frame(frame: TextFrame): boolean {
    const { gap, ...view } = applyTextFrame(this.view, frame);
    if (view.rows === this.view.rows) {
      this.view = view;
      return !gap;
    }
    this.view = view;
    this.timeBlocks(frame.rowId);
    this.draw();
    return !gap;
  }

  /** A line of the terminal itself. It stands after what is shown, above a reply that still runs. */
  notice(text: string): void {
    this.notices += 1;
    const row: LocalRow = { id: `s-${Date.now()}-${this.notices}`, role: 'system', rowKind: 'system_text', content: text };
    const reply = this.openReply()?.id;
    const { order } = this.view;
    const anchor = order[(reply === undefined ? order.length : order.indexOf(reply)) - 1];
    // A row without one before it stands first.
    this.view = anchor === undefined
      ? { ...this.view, order: [row.id, ...order], rows: { ...this.view.rows, [row.id]: { ...row, localAnchor: { afterRowId: '' } } } }
      : applyLocalChange(this.view, { kind: 'local_append', row, afterRowId: anchor });
    this.draw();
  }

  /** A message written here, shown until the Worker's row of it comes. */
  sent(rowId: string, requestId: string, text: string): void {
    this.typed.set(requestId, text);
    this.view = applyLocalChange(this.view, { kind: 'local_append', row: {
      id: rowId, role: 'user', rowKind: 'user', content: text, status: 'pending', clientRequestId: requestId,
    } });
    this.draw();
  }

  withdraw(rowId: string): void {
    this.view = applyLocalChange(this.view, { kind: 'local_remove', rowId });
    this.draw();
  }

  /** A turn of a chat application: who wrote it, and a reply drawn as text. */
  fromChannel(userId: string | undefined, text: string, replyId: string | undefined): void {
    if (userId) this.typed.set(userId, text);
    if (replyId) {
      this.plain.add(replyId);
      this.watched.delete(replyId);
    }
    this.draw();
  }

  /** The steps of a task, on the newest task call of the running reply. */
  board(board: TodoItem[], title: string): void {
    const reply = this.openReply();
    const watched = reply && this.watched.get(reply.id);
    if (!reply || !watched) return;
    const at = (reply.blocks ?? []).findLastIndex((block) => block.type === 'tool' && toolKind(block.tool ?? '') === 'todo');
    if (at < watched.from) return;
    const note = { ...(watched.notes[at] ?? { startedAt: Date.now() }), board, ...(title ? { boardTitle: title } : {}) };
    this.note(reply.id, { notes: { ...watched.notes, [at]: note } });
    this.draw();
  }

  /** The output so far of the running reply is withdrawn; what follows is shown. */
  withdrawOutput(): void {
    const reply = this.openReply();
    this.note(reply?.id, { skip: reply?.blocks?.length ?? 0 });
    this.draw();
  }

  /** The run ended: its reply is no longer the one being written. */
  close(): void {
    const reply = this.openReply();
    this.note(reply?.id, { over: true });
    // A message that took no turn is a finished row; a later turn comes after it.
    for (const [at, id] of this.view.order.entries()) {
      const row = this.view.rows[id]!;
      if (row.role === 'user' && row.localAnchor === 'tail') {
        this.view = applyLocalChange(this.view, { kind: 'local_patch', rowId: id, fields: {
          status: 'done', localAnchor: { afterRowId: this.view.order[at - 1] ?? '' },
        } });
      }
    }
    this.draw();
  }

  private openReply(): ChatMsg | undefined {
    for (let at = this.view.order.length - 1; at >= 0; at -= 1) {
      const row = this.view.rows[this.view.order[at]!]!;
      if (row.role === 'assistant') {
        const watched = this.watched.get(row.id);
        return isOpen(row.status) && !watched?.over && !watched?.hidden ? row : undefined;
      }
    }
    return undefined;
  }

  private watch(rowId: string, from: number): void {
    if (!this.plain.has(rowId)) this.watched.set(rowId, { from, skip: 0, notes: {} });
  }

  private note(rowId: string | undefined, fields: Partial<Watched>): void {
    if (rowId) this.watched.set(rowId, { ...(this.watched.get(rowId) ?? { from: 0, skip: 0, notes: {} }), ...fields });
  }

  private isCleared(change: TranscriptChange): boolean {
    const id = change.kind === 'row_upsert' ? (change.row as Row).id : 'rowId' in change ? change.rowId : undefined;
    return id !== undefined && this.cleared.has(id);
  }

  private change(changes: readonly TranscriptChange[]): { effects: UpdateEffect[]; calls: AssistantBlock[] } {
    const before = this.view.rows;
    const held = viewHoldsTurn({ holdsTurn: (id) => this.turns.includes(id) }, before);
    const result = applyTranscriptChanges(this.view, changes, { holdsTurn: held, atLatest: true });
    this.view = { order: result.order, rows: result.rows, heldFrames: result.heldFrames };
    for (const turn of result.addedTurns) if (!this.turns.includes(turn.id)) this.turns.push(turn.id);
    this.placeNotices();
    return { effects: result.effects, calls: this.follow(before, false) };
  }

  /** Watch the replies that are new or changed; the calls seen first now. */
  private follow(before: Readonly<Record<string, ChatMsg>>, isRead: boolean): AssistantBlock[] {
    const calls: AssistantBlock[] = [];
    for (const id of this.view.order) {
      const row = this.view.rows[id]!;
      if (row === before[id] || row.role !== 'assistant') continue;
      if (!before[id] && !this.watched.has(id)) {
        // Rows of a read are stored ones; of an update, ones that run now.
        if (!isRead) this.watch(id, 0);
        else if (isOpen(row.status)) this.watch(id, row.blocks?.length ?? 0);
      }
      // A run that goes on after it was over is written again.
      if (isOpen(row.status) && this.watched.get(id)?.over && isRead) this.note(id, { over: false });
      calls.push(...this.timeBlocks(id));
    }
    return calls;
  }

  /** A message that got its place in the transcript takes its notices along. */
  private placeNotices(): void {
    const order = [...this.view.order];
    for (const id of this.view.order) {
      const anchor = this.view.rows[id]!.localAnchor;
      if (typeof anchor !== 'object') continue;
      const at = order.indexOf(id);
      const target = order.indexOf(anchor.afterRowId);
      if (target < at) continue;
      order.splice(target + 1, 0, id);
      order.splice(at, 1);
    }
    this.view = { ...this.view, order };
  }

  /** Note when the blocks of a watched reply began and ended; the calls seen first now. */
  private timeBlocks(rowId: string): AssistantBlock[] {
    const row = this.view.rows[rowId];
    const watched = this.watched.get(rowId);
    if (!row?.blocks || !watched) return [];
    const now = Date.now();
    const notes = { ...watched.notes };
    const calls: AssistantBlock[] = [];
    let isChanged = false;
    row.blocks.forEach((block, index) => {
      if (index < watched.from || (block.type !== 'tool' && block.type !== 'thinking')) return;
      const isTool = block.type === 'tool';
      const ended = isTool ? !isCallOpen(block) : index < row.blocks!.length - 1 || isSettled(row.status);
      const held = notes[index];
      if (held && (held.endedAt !== undefined || !ended)) return;
      if (!held && isTool) calls.push(block);
      const line = isTool && block.state === 'done' && toolKind(block.tool ?? '') === 'edit' ? editStartLine(inputText(block.input)) : undefined;
      notes[index] = {
        ...(held ?? { startedAt: now }), ...(ended ? { endedAt: now } : {}), ...(line !== undefined ? { startLine: line } : {}),
      };
      isChanged = true;
    });
    if (isChanged) this.note(rowId, { notes });
    return calls;
  }

  private draw(): void {
    const reply = this.openReply()?.id;
    const cache: typeof this.cache = new Map();
    const committed: Turn[] = [];
    let streaming: Turn | null = null;
    for (const id of this.view.order) {
      const row = this.view.rows[id]!;
      const next = {
        row, watched: this.watched.get(id), streaming: id === reply,
        typed: this.typed.get(row.clientRequestId ?? '') ?? this.typed.get(id),
      };
      const held = this.cache.get(id);
      const same = held && held.row === row && held.watched === next.watched && held.typed === next.typed && held.streaming === next.streaming;
      const entry = same ? held : { ...next, turn: turnOf(row, next.watched, next.typed, next.streaming) };
      cache.set(id, entry);
      if (id === reply) streaming = entry.turn;
      else if (entry.turn) committed.push(entry.turn);
    }
    this.cache = cache;
    const shown = this.drawn.committed;
    const isSame = shown.length === committed.length && committed.every((turn, at) => turn === shown[at]);
    const last = this.view.order.findLast((id) => this.view.rows[id]!.role !== 'system');
    if (last) this.limited = isLimited(this.view.rows[last]!) ? last : undefined;
    else if (!this.cleared.size) this.limited = undefined;
    this.drawn = { committed: isSame ? shown : committed, streaming, limitedReply: this.limited };
    if (!this.isWithheld) this.changed(this.drawn);
  }
}
