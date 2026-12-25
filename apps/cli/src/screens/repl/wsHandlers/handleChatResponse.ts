/**
 * chat_response WS envelope handler.
 *
 * The dispatcher emits chat_response for every step of an agent turn
 * — text deltas, tool start/end, status, the final result, and
 * context_stats. We split routing into two paths:
 *
 *   1. Foreign conv (data.session_id !== current TUI conv): redirect
 *      the activity into setChannelActivityByConv so the bottom
 *      ChannelActivityFeed shows live "wechat:bot42 → main:
 *      streaming…" updates without polluting the user's current
 *      transcript.
 *
 *   2. Current conv: the rows come as transcript updates; here a text
 *      delta joins its row (`showText`), and the frames drive the
 *      activity line and the end of the turn.
 */
import { stripProviderPrefix } from '../helpers.js';
import { backendBase, backendFetch } from '../../../utils/backend.js';
import { streamText } from './streamingHelpers.js';
import { replyIdOf } from '../shownTurn.js';
import type { TranscriptRows } from '../transcriptRows.js';
import type { ChatResponseData, CompactionStep, ContextStats, StreamStep } from '../../../ws/client.js';
import type { WsEventsCtx } from '../useWsEvents.js';
import { tr } from '../../../i18n.js';

/** The branch each conversation shows, from `session_loaded` and
 *  `branch_checked_out`. Every branch can run at once and a switch never
 *  waits for a turn; only the selected branch's turn is drawn. */
const selectedBranchByConv = new Map<string, string>();

export function selectBranch(conversationId: string, branchId: unknown): void {
  if (typeof branchId === 'string' && branchId) selectedBranchByConv.set(conversationId, branchId);
}

/** A frame of a turn on another branch than the one shown. */
export function offSelectedBranch(branchId: string | undefined, conversationId: string | undefined): boolean {
  const selected = conversationId ? selectedBranchByConv.get(conversationId) : undefined;
  return !!branchId && !!selected && branchId !== selected;
}

/** The /compact running on each conversation, by its operation id, so the
 *  stop key can name it while no turn streams. */
const compactionOpByConv = new Map<string, string>();

export function compactionOperation(conversationId: string | undefined): string | undefined {
  return conversationId ? compactionOpByConv.get(conversationId) : undefined;
}

/** Forget the /compact of a conversation whose Worker reports no operation:
 *  its last frame was lost, and the stop key must not name it any more. */
export function forgetCompaction(conversationId: string): void {
  compactionOpByConv.delete(conversationId);
}

const tokens = (n: number | null | undefined): string | null =>
  typeof n === 'number' ? (n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n)) : null;

/** The line a compaction's end leaves in the transcript. */
export function compactionResultText(d: CompactionStep): string {
  if (d.type === 'compaction_failed') {
    if (d.code === 'run_active') return d.error || tr('Compaction refused: the branch is busy.', '压缩被拒绝：分支正忙。');
    if (d.cancelled) return tr('Compaction stopped; context unchanged.', '已停止压缩；上下文未更改。');
    return tr(`Compaction failed${d.error ? `: ${d.error}` : '.'}`, `压缩失败${d.error ? `: ${d.error}` : '.'}`);
  }
  if (d.no_op) return tr('Nothing to compact.', '没有可压缩的内容。');
  const before = tokens(d.tokens_before);
  const after = tokens(d.tokens_after);
  const covered = typeof d.summarised_count === 'number' ? tr(`, ${d.summarised_count} messages summarized`, `，已摘要 ${d.summarised_count} 条消息`) : '';
  return before && after
    ? tr(`Context compacted: ${before} → ${after} tokens${covered}.`, `上下文已压缩：${before} → ${after} 个 token${covered}。`)
    : tr(`Context compacted${covered}.`, `上下文已压缩${covered}。`);
}

export function handleChatResponse(
  d: ChatResponseData,
  c: WsEventsCtx,
  markSessionLive: (convId?: string) => void,
): void {
  if (
    d.type === 'status' ||
    d.type === 'stream_event' ||
    d.type === 'result' ||
    d.type === 'context_stats'
  ) {
    markSessionLive(d.session_id ?? c.conversationId);
  }

  // Foreign conv routing.
  const dConvId = d.session_id;
  if (dConvId && c.conversationId && dConvId !== c.conversationId) {
    routeForeignConv(d, dConvId, c);
    return;
  }
  // The branch the person switched away from keeps running out of view.
  if (offSelectedBranch(d.branch_id, d.session_id ?? c.conversationId)) return;

  if (d.type === 'stream_event') {
    handleStreamEvent(d, c);
    return;
  }
  if (d.type === 'result' && typeof d.content === 'string') {
    handleResult(c);
    return;
  }
  if (d.type === 'local_command' && typeof d.content === 'string') {
    c.transcript.withdrawOutput();
    c.transcript.close();
    c.pushSystem(tr(d.content, d.content_zh || d.content));
    c.finishTurn();
    return;
  }
  if (d.type === 'error' && typeof d.content === 'string') {
    c.transcript.close();
    // A failed reply says so in its own row, now and when the conversation is opened again.
    const failed = 'error_detail' in d ? d : undefined;
    if (!failed || !c.transcript.holds(c.turn.replyId ?? replyIdOf(c.turn.messageId))) {
      const { error_headline: said, error_headline_zh: zh } = failed ?? {};
      c.pushSystem(`${tr('error:', '错误：')} ${said ? tr(said, zh || said) : d.content}`);
    }
    c.finishTurn();
    return;
  }
  if (d.type === 'status' && typeof d.content === 'string') {
    // Server sends "Thinking..." — fold into the spinner verb so the
    // committed area stays uncluttered.
    c.setActivity((a) =>
      a ? { ...a, verb: (d.content as string).replace(/\.+$/, '') } : a,
    );
    return;
  }
  if (d.type === 'context_stats') {
    handleContextStats(d, c);
    return;
  }
  if (d.type === 'compaction_started') {
    // /compact or a turn's own compaction: the spinner names the step.
    const sid = d.session_id ?? c.conversationId;
    if (d.user_initiated && d.op_id && sid) compactionOpByConv.set(sid, d.op_id);
    c.setActivity((a) => (
      a ? { ...a, verb: 'Compacting context' } : { verb: 'Compacting context', startedAt: Date.now() }
    ));
    return;
  }
  if (d.type === 'compaction_finished' || d.type === 'compaction_failed') {
    const sid = d.session_id ?? c.conversationId;
    if (d.user_initiated && sid) compactionOpByConv.delete(sid);
    // A turn's own compaction that did not go through is tried again on a
    // later request and leaves the history as it was: nothing to report.
    if (d.user_initiated || d.type === 'compaction_finished') c.pushSystem(compactionResultText(d));
    if (d.user_initiated) {
      // /compact is the branch's whole operation; a turn's own compaction
      // is a step, and the turn keeps its spinner.
      c.setActivity(null);
    } else {
      c.setActivity((a) => (a ? { ...a, verb: 'Thinking' } : a));
    }
  }
}

function routeForeignConv(
  d: ChatResponseData,
  dConvId: string,
  c: WsEventsCtx,
): void {
  if (d.type === 'stream_event') {
    const inner = d.event;
    if (inner?.type === 'structured_output_retry') {
      c.setChannelActivityByConv((m) => {
        const prev = m[dConvId];
        if (!prev) return m;
        return {
          ...m,
          [dConvId]: { ...prev, streamingText: '', lastUpdate: Date.now() },
        };
      });
      return;
    }
    if (inner?.type === 'text' && typeof inner.text === 'string') {
      const delta = streamText(inner);
      c.setChannelActivityByConv((m) => {
        const prev = m[dConvId] ?? {
          convId: dConvId,
          streamingText: '',
          streaming: true,
          lastUpdate: Date.now(),
        };
        return {
          ...m,
          [dConvId]: {
            ...prev,
            streamingText: (prev.streamingText ?? '') + delta,
            streaming: true,
            lastUpdate: Date.now(),
          },
        };
      });
    }
    return;
  }
  if (d.type === 'result' && typeof d.content === 'string') {
    const finalText = d.content;
    c.setChannelActivityByConv((m) => {
      const prev = m[dConvId] ?? {
        convId: dConvId,
        streamingText: '',
        streaming: false,
        lastUpdate: Date.now(),
      };
      return {
        ...m,
        [dConvId]: {
          ...prev,
          finalText,
          streaming: false,
          lastUpdate: Date.now(),
        },
      };
    });
    return;
  }
  if (d.type === 'local_command' && typeof d.content === 'string') {
    c.setChannelActivityByConv((m) => ({
      ...m,
      [dConvId]: {
        ...(m[dConvId] ?? { convId: dConvId }),
        finalText: tr(d.content ?? '', d.content_zh || d.content || ''),
        streaming: false,
        lastUpdate: Date.now(),
      },
    }));
    return;
  }
  // status / error for foreign convs — refresh timestamp so stale
  // entries can age out cleanly.
  if (d.type === 'status' || d.type === 'error') {
    c.setChannelActivityByConv((m) => {
      if (!m[dConvId]) return m;
      return { ...m, [dConvId]: { ...m[dConvId], lastUpdate: Date.now() } };
    });
  }
}

/** Join a text or thinking delta to its row. False when one before it was lost. */
export function showText({ event, row_id, item_id, item_index, offset }: StreamStep, transcript: TranscriptRows): boolean {
  if ((event?.type !== 'text' && event?.type !== 'thinking') || typeof event.text !== 'string') return true;
  if (!row_id || !item_id || item_index === undefined || offset === undefined) return true;
  return transcript.frame({
    type: event.type, text: event.text, separator: event.separator,
    rowId: row_id, itemId: item_id, itemIndex: item_index, offset,
  });
}

function handleStreamEvent(d: StreamStep, c: WsEventsCtx): void {
  const inner = d.event;
  if (!inner) return;
  if (inner.type === 'structured_output_retry') {
    c.transcript.withdrawOutput();
    return;
  }
  if (inner.type === 'tool_progress' && typeof inner.text === 'string') {
    // What a running call says of itself, on the line that names it.
    const said = tr(inner.text, inner.text_zh ?? inner.text).slice(0, 50);
    c.setActivity((a) => (a ? { ...a, verb: `Calling ${inner.tool ?? 'a tool'}`, detail: said } : a));
    return;
  }
  if (inner.type === 'thinking' && typeof inner.text === 'string') {
    c.setActivity((a) => (a ? { ...a, verb: 'Thinking' } : a));
    return;
  }
  if (inner.type === 'text' && typeof inner.text === 'string') {
    const delta = inner.text;
    c.setActivity((a) => {
      if (!a) return a;
      return {
        ...a,
        verb: 'Streaming',
        streamedChars: (a.streamedChars ?? 0) + delta.length,
        streamStartedAt: a.streamStartedAt ?? Date.now(),
      };
    });
  }
}

function handleResult(c: WsEventsCtx): void {
  // Ring terminal bell if the turn took long enough that the user
  // might have switched away. 5s threshold matches Claude Code's
  // default. Suppressed via /bell.
  c.setActivity((a) => {
    if (c.bellEnabled && a && Date.now() - a.startedAt > 5000) {
      process.stdout.write('\x07');
    }
    return null;
  });
  c.transcript.close();
}

function handleContextStats(d: ContextStats, c: WsEventsCtx): void {
  // Server tags every context_stats with the session_id it belongs to.
  // Stash by id so switching branches flips the displayed numbers
  // without losing the others.
  const cid = d.session_id ?? c.conversationId;
  if (cid && d.chat) {
    c.setTokensByConv((m) => ({
      ...m,
      [cid]: { input: d.chat!.input_tokens, output: d.chat!.output_tokens },
    }));
  }
  if (cid && 'context_window' in d) {
    // A frame that names the window field and leaves it empty says the
    // model's window is unknown: the old one is dropped, so the bar shows
    // the count alone instead of a limit that belonged to another model.
    const window = typeof d.context_window === 'number' && d.context_window > 0
      ? d.context_window
      : null;
    c.setWindowByConv((m) => {
      if (window !== null) return m[cid] === window ? m : { ...m, [cid]: window };
      if (!(cid in m)) return m;
      const { [cid]: _unknown, ...rest } = m;
      return rest;
    });
  }
  // Live model from the actual runtime. Trumps agent-default values
  // seeded by stats/agents_list — those describe what the agent is
  // configured to use, not what the runtime we're talking to right
  // now actually is.
  if (d.model && cid === c.conversationId) {
    c.setModel(stripProviderPrefix(d.model));
  }
  // Pull branch-level stats (cache hit rate, source mix) from the
  // dedicated REST endpoint. The WS context_stats doesn't carry the
  // cache_read total or the precision-disclosure source_mix, so we
  // round-trip once per turn. Cheap (single-digit ms) and only fires
  // when a turn lands — idle sessions don't poll.
  if (cid) {
    void fetchBranchTokenStats(cid).then((stats) => {
      if (!stats) return;
      c.setTokenStatsByConv((m) => ({ ...m, [cid]: stats }));
    });
  }
}

interface BranchTokenStats {
  current_tokens: number;
  context_window: number;
  cache_hit_rate: number;
  cache_read_total: number;
  source_mix: Record<string, number>;
}

async function fetchBranchTokenStats(
  sessionId: string,
): Promise<BranchTokenStats | null> {
  try {
    const r = await backendFetch(
      `${backendBase()}/api/sessions/${encodeURIComponent(sessionId)}/tokens`,
    );
    if (!r.ok) return null;
    const d = (await r.json()) as Partial<BranchTokenStats>;
    return {
      current_tokens: d.current_tokens || 0,
      context_window: d.context_window || 0,
      cache_hit_rate: d.cache_hit_rate || 0,
      cache_read_total: d.cache_read_total || 0,
      source_mix: d.source_mix || {},
    };
  } catch {
    return null;
  }
}
