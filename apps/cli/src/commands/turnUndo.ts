/**
 * /undo and /redo: single-turn file revert and reapply over the Worker's
 * turn-history WS actions (`revert_turn` / `reapply_turn` in
 * openprogram/interfaces/server/websocket_actions/turn_files/history.py).
 */
import { randomUUID } from 'node:crypto';
import { basename } from 'node:path';
import type { RewindPoint } from '../../../web/lib/chat/rewind/rewind-logic.ts';
import type { BackendClient, TurnHistoryApplyResult } from '../ws/client.js';
import { askWorker } from './controlRequests.js';
import { workerJson } from '../utils/workerApi.js';
import { tr } from '../i18n.js';

const APPLY_TIMEOUT_MS = 120_000;
const LISTED_PATHS = 5;

export interface TurnUndoContext {
  client: BackendClient;
  pushSystem: (text: string) => void;
  currentConversation?: string;
  busy?: boolean;
  lastFileTurn?: (direction: 'revert' | 'reapply') => { msgId: string; fileCount?: number; reverted?: boolean } | null;
  lastRevertedTurnId?: () => string | null;
  rememberRevertedTurn?: (msgId: string | null) => void;
  reload?: (notice?: string) => void;
}

function summarizePaths(paths: readonly string[]): string {
  const shown = paths.slice(0, LISTED_PATHS).map((p) => basename(p) || p);
  const more = paths.length - shown.length;
  return more > 0
    ? `${shown.join(', ')} ${tr(`(+${more} more)`, `（另有 ${more} 个）`)}`
    : shown.join(', ');
}

function filesWord(count: number): string {
  return count === 1 ? 'file' : 'files';
}

/** Format a Worker `revert_turn_result` / `reapply_turn_result` into a clear TUI summary. */
export function formatTurnRevertOutcome(
  direction: 'revert' | 'reapply',
  data: TurnHistoryApplyResult,
): string {
  const verb = direction === 'revert' ? tr('undo', '撤销') : tr('redo', '重做');
  const status = data.status ?? 'error';
  if (status === 'committed') {
    const paths = (direction === 'revert' ? data.reverted_paths : data.reapplied_paths) ?? [];
    const observed = data.observed ?? [];
    const lines: string[] = [];
    if (paths.length > 0) {
      const names = summarizePaths(paths);
      if (direction === 'revert') {
        lines.push(tr(
          `Reverted ${paths.length} ${filesWord(paths.length)} from the last turn: ${names}.`,
          `已撤销上一轮对 ${paths.length} 个文件的修改：${names}。`,
        ));
      } else {
        lines.push(tr(
          `Reapplied ${paths.length} ${filesWord(paths.length)}: ${names}.`,
          `已重新应用对 ${paths.length} 个文件的修改：${names}。`,
        ));
      }
    } else if (direction === 'revert') {
      lines.push(tr(
        'No file edits to revert for the last turn. Use /rewind to pick an earlier checkpoint.',
        '上一轮没有可撤销的文件修改。可用 /rewind 选择更早的检查点。',
      ));
    } else {
      lines.push(tr(
        'No file edits to reapply for that turn.',
        '该轮没有可重新应用的文件修改。',
      ));
    }
    if (observed.length > 0) {
      lines.push(tr(
        `Left untouched (changed by commands): ${summarizePaths(observed)}. Use /rewind to restore them.`,
        `未改动（由命令修改的文件）：${summarizePaths(observed)}。如需还原请使用 /rewind。`,
      ));
    }
    if (paths.length > 0) {
      lines.push(
        direction === 'revert'
          ? tr('Run /redo to reapply these edits, or /rewind for full checkpoints.', '运行 /redo 可重新应用这些修改，或用 /rewind 查看完整检查点。')
          : tr('Run /undo to revert these edits again.', '运行 /undo 可再次撤销这些修改。'),
      );
    }
    return lines.join('\n');
  }

  const errors = (data.errors ?? []).filter(Boolean);
  const firstError = errors[0] ?? '';
  if (status === 'blocked' || /run_active|owned_actor_running/i.test(firstError)) {
    return tr(
      `Cannot ${verb} while a turn or owned task is running on this branch.`,
      `当前分支有任务正在运行，无法${verb}。`,
    );
  }
  const conflicts = data.conflicts ?? [];
  if (conflicts.length > 0) {
    return tr(
      `Cannot ${verb}: files changed since that turn (${summarizePaths(conflicts)}). Use /rewind to inspect conflicts.`,
      `无法${verb}：文件在该轮之后已被修改（${summarizePaths(conflicts)}）。请用 /rewind 查看冲突。`,
    );
  }
  const unavailable = data.unavailable ?? [];
  if (unavailable.length > 0) {
    return tr(
      `Cannot ${verb}: saved backup is unavailable for ${summarizePaths(unavailable)}.`,
      `无法${verb}：缺少 ${summarizePaths(unavailable)} 的备份。`,
    );
  }
  return tr(
    `/${direction === 'revert' ? 'undo' : 'redo'} failed: ${firstError || status}.`,
    `/${direction === 'revert' ? 'undo' : 'redo'} 失败：${firstError || status}。`,
  );
}

async function resolveTargetTurnId(
  direction: 'revert' | 'reapply',
  explicitArg: string,
  sessionId: string,
  ctx: TurnUndoContext,
): Promise<string | null> {
  if (explicitArg) return explicitArg;
  if (direction === 'reapply') {
    const remembered = ctx.lastRevertedTurnId?.();
    if (remembered) return remembered;
  }
  const fromTranscript = ctx.lastFileTurn?.(direction);
  if (direction === 'reapply') {
    return fromTranscript?.msgId && fromTranscript.reverted === true ? fromTranscript.msgId : null;
  }
  if (fromTranscript?.msgId && (fromTranscript.fileCount ?? 0) > 0) {
    return fromTranscript.msgId;
  }
  // Transcript rows may lack embedded turnFiles (e.g. wire rows or latest turn was Q&A):
  // query /api/chat/rewind_points for the newest turn with file edits before falling back.
  try {
    const { points } = await workerJson<{ points?: RewindPoint[] }>('/api/chat/rewind_points', {
      method: 'POST',
      body: { session_id: sessionId },
      timeoutMs: 10_000,
    });
    const list = points ?? [];
    const withFiles = list.find(
      (p) => p.assistant_msg_id && ((p.file_count ?? p.files_affected?.length ?? 0) > 0),
    );
    if (withFiles?.assistant_msg_id) return withFiles.assistant_msg_id;
    if (fromTranscript?.msgId) return fromTranscript.msgId;
    const latest = list.find((p) => p.assistant_msg_id);
    if (latest?.assistant_msg_id) return latest.assistant_msg_id;
  } catch {
    /* worker unavailable — fall back to transcript below */
  }
  return fromTranscript?.msgId ?? null;
}

/** Execute `/undo` (`revert`) or `/redo` (`reapply`) over the Worker WS API. */
export async function runTurnUndo(
  direction: 'revert' | 'reapply',
  rawArg: string,
  ctx: TurnUndoContext,
): Promise<void> {
  const cmdName = direction === 'revert' ? '/undo' : '/redo';
  const sessionId = ctx.currentConversation;
  if (!sessionId) {
    ctx.pushSystem(tr(
      `${cmdName} belongs to a conversation. Send a message or /resume one first.`,
      `${cmdName} 属于某个对话。请先发送消息，或用 /resume 恢复对话。`,
    ));
    return;
  }
  if (ctx.busy) {
    ctx.pushSystem(tr(
      `Wait for the current turn to finish before running ${cmdName}.`,
      `请等待当前回复结束后再执行 ${cmdName}。`,
    ));
    return;
  }
  const targetId = await resolveTargetTurnId(direction, rawArg.trim(), sessionId, ctx);
  if (!targetId) {
    ctx.pushSystem(
      direction === 'revert'
        ? tr(
            'Nothing to undo: no assistant turn with file edits found. Use /rewind to pick a checkpoint.',
            '没有可撤销的更改：未找到包含文件修改的回复。可用 /rewind 选择检查点。',
          )
        : tr(
            'Nothing to redo: no reverted turn found. Run /undo first or use /rewind.',
            '没有可重做的更改：未找到已撤销的回复。请先运行 /undo，或使用 /rewind。',
          ),
    );
    return;
  }
  const action = direction === 'revert' ? 'revert_turn' : 'reapply_turn';
  const replyType = direction === 'revert' ? 'revert_turn_result' : 'reapply_turn_result';
  const answer = await askWorker<TurnHistoryApplyResult>(
    ctx.client,
    {
      action,
      session_id: sessionId,
      msg_id: targetId,
      idempotency_key: `tui-${direction}-${randomUUID()}`,
    },
    replyType,
    APPLY_TIMEOUT_MS,
  );
  if (!answer.ok) {
    ctx.pushSystem(tr(`${cmdName} failed: ${answer.reason}`, `${cmdName} 失败：${answer.reason}`));
    return;
  }
  const summary = formatTurnRevertOutcome(direction, answer.data);
  if (answer.data.status === 'committed') {
    const paths = (direction === 'revert' ? answer.data.reverted_paths : answer.data.reapplied_paths) ?? [];
    if (direction === 'revert' && paths.length > 0) ctx.rememberRevertedTurn?.(targetId);
    else if (direction === 'reapply') ctx.rememberRevertedTurn?.(null);
    ctx.pushSystem(summary);
    ctx.reload?.(summary);
    return;
  }
  ctx.pushSystem(summary);
}
