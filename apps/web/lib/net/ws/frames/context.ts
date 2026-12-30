import { warmContextBreakdown, writeContextBreakdownCache } from "@/lib/chat/context-breakdown-cache";
import { appendLocalNotice } from "@/lib/chat/transcript/apply-read";
import { translateText } from "@/lib/i18n";
import { getSocket } from "@/lib/net/ws/socket";
import { refreshHistoryContextRange } from "@/lib/runtime-bridge/dag";
import { fetchBranches } from "@/lib/runtime-bridge/session/conversations";
import { requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import { useSessionStore } from "@/lib/session-store";

/** What a conversation's context holds: occupancy and compaction. */
interface ContextStatsData {
  chat?: {
    input_tokens?: number;
    output_tokens?: number;
    cache_read?: number;
    cache_create?: number;
    cache_write?: number;
    context_tokens?: number;
  };
  input_tokens?: number;
  output_tokens?: number;
  cache_read?: number;
  cache_create?: number;
  cache_write_tokens?: number;
  context_window?: number | null;
  /** Server-computed occupancy — the single number the ring AND the
   *  /context panel both render. `basis` says where it came from:
   *  "measured" (a request just reported its real prompt size) or
   *  "estimated" (the graph moved since, so it was recomputed). */
  window?: number | null;
  total_used?: number;
  basis?: string;
  estimated?: number;
  calibration?: number;
  current_tokens?: number;
  naive_sum?: number;
  cache_hit_rate?: number;
  cache_read_total?: number;
  last_assistant_usage?: number;
  last_assistant_input?: number;
  last_assistant_cache_read?: number;
  last_turn_hit_rate?: number;
  input_total?: number;
  model?: string | null;
  source_mix?: unknown;
  breakdown?: import("@/lib/chat/context-breakdown-cache").ContextBreakdown & {
    head_id?: string | null;
  };
}

function validRate(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  return Math.max(0, Math.min(1, value));
}

export function handleContextStats(data: ContextStatsData, sid: string | null): void {
  let chat = data.chat || {};
  if (!data.chat && (data.input_tokens || data.output_tokens || data.cache_read)) {
    chat = {
      input_tokens: data.input_tokens || 0,
      output_tokens: data.output_tokens || 0,
      cache_read: data.cache_read || 0,
    };
  }
  const cacheWrite = chat.cache_create || chat.cache_write || data.cache_create || data.cache_write_tokens || 0;

  if (sid) {
    // A graph-change refresh (compaction / model switch / branch move)
    // carries occupancy only — no `chat` block, since no request ran.
    // Keep the previous per-call numbers in that case instead of zeroing
    // them, and always take total_used/basis from the server.
    const prev = useSessionStore.getState().tokens[sid];
    const hasCall = !!data.chat || !!data.input_tokens || !!data.output_tokens || !!data.cache_read;
    const inputTokens = hasCall ? chat.input_tokens || 0 : prev?.input;
    const cacheRead = hasCall ? chat.cache_read || 0 : prev?.cache_read;
    const cacheCreate = hasCall ? cacheWrite : prev?.cache_create;
    const denom = (inputTokens || 0) + (cacheRead || 0) + (cacheCreate || 0);
    const derivedRate = hasCall && denom > 0 ? (cacheRead || 0) / denom : null;
    const lastTurnHitRate = validRate(data.last_turn_hit_rate)
      ?? derivedRate
      ?? (prev?.last_turn_hit_rate ?? null);
    const cacheHitRate = validRate(data.cache_hit_rate)
      ?? lastTurnHitRate
      ?? (prev?.cache_hit_rate ?? null);
    const cacheReadTotal = typeof data.cache_read_total === "number" && Number.isFinite(data.cache_read_total)
      ? Math.max(0, data.cache_read_total)
      : (prev?.cache_read_total ?? (hasCall ? cacheRead : undefined));
    useSessionStore.getState().setContextStats(
      sid,
      {
        input: inputTokens,
        output: hasCall ? chat.output_tokens || 0 : prev?.output,
        cache_read: cacheRead,
        cache_create: cacheCreate,
        cache_read_total: cacheReadTotal,
        cache_hit_rate: cacheHitRate,
        last_turn_hit_rate: lastTurnHitRate,
        context: hasCall ? chat.context_tokens || 0 : prev?.context,
        total_used: data.total_used,
        basis: data.basis || null,
        model: data.model || prev?.model || null,
        provider:
          (data as unknown as { provider?: string }).provider ||
          prev?.provider ||
          null,
      },
      // A record that names its window field but leaves it empty says the
      // window is unknown (0 clears it); an older record without one keeps it.
      data.window || data.context_window
        || ("window" in data || "context_window" in data ? 0 : null),
    );

    const headId =
      (data.breakdown && "head_id" in data.breakdown
        ? data.breakdown.head_id
        : undefined) ?? useSessionStore.getState().heads[sid] ?? null;
    if (data.breakdown) {
      writeContextBreakdownCache(sid, headId, data.breakdown);
    }
    // Occupancy just moved (turn done / graph change). Keep the panel
    // snapshot in lockstep: read again unless the whole of it came along,
    // since counting a long conversation again takes seconds.
    if (data.breakdown?.tools == null) warmContextBreakdown(sid, headId);
  }

  const targetsActive = sid !== null && sid === useSessionStore.getState().currentSessionId;
  if (targetsActive) {
    refreshHistoryContextRange(sid, { changed: true });
  }
}

/** A turn compacting its own context mid-run: the run indicator names the
 *  step while it lasts. /compact itself is the branch's operation
 *  (`op_kind: "compact"`) and needs nothing here. */
function setRunPhase(sid: string, phase: string | undefined): void {
  const store = useSessionStore.getState();
  const task = store.runningTasks[sid];
  if (!task || task.op_kind === "compact" || task.phase === phase) return;
  const next = { ...task };
  if (phase) next.phase = phase;
  else delete next.phase;
  store.setRunningTaskFor(sid, next, "never");
}

export function handleCompaction(
  data: { type?: string; no_op?: unknown },
  sid: string | null,
  targetsActive: boolean,
): void {
  const type = data.type;
  if (type === "compaction_started") {
    // The run indicator shows it: /compact is the branch's operation, a
    // turn's own compaction is a phase of that turn.
    if (sid) setRunPhase(sid, "compact");
    return;
  }
  if (type === "compaction_finished") {
    // 压缩把保留尾部重挂到摘要节点下，活跃分支的节点集合整个换了一批。
    // Context tab 的明暗靠 /context-range 的 node_ids，不刷新就停在压缩前
    // 的旧集合上 → 整图全暗。
    if (targetsActive && sid) {
      refreshHistoryContextRange(sid, { changed: true });
      if (!data.no_op) void fetchBranches(sid, { force: true });
    }
    if (sid) {
      setRunPhase(sid, undefined);
      const info = data as {
        no_op?: unknown;
        user_initiated?: unknown;
        harness?: unknown;
        harness_label?: unknown;
        summary_id?: unknown;
        tokens_before?: unknown;
        tokens_after?: unknown;
      };
      const noOp = Boolean(info.no_op);
      // A turn's own compaction that had nothing to cut leaves the history
      // as it was, which is all the person needs to see: only a /compact
      // they asked for answers that it changed nothing.
      if (noOp) {
        if (!info.user_initiated) return;
        appendLocalNotice(sid, {
          id: "compaction_finished_" + Date.now().toString(36),
          role: "system",
          rowKind: "system_event",
          kind: "compaction",
          content: translateText(
            "Context unchanged; no smaller summary was applied.",
            "上下文保持不变，本次没有应用更小的摘要",
          ),
          status: "done",
        });
      } else if (info.harness && !info.summary_id) {
        if (info.user_initiated) {
          const label = typeof info.harness_label === "string" && info.harness_label
            ? info.harness_label
            : String(info.harness);
          const before = Number(info.tokens_before ?? 0);
          const after = Number(info.tokens_after ?? 0);
          const fmtTok = (n: number) => (n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(Math.round(n)));
          const content = before > 0 && after > 0 && after < before
            ? translateText(
                `Compacted conversation context in ${label} (${fmtTok(before)} → ${fmtTok(after)} tokens).`,
                `已在 ${label} 中压缩对话上下文（${fmtTok(before)} → ${fmtTok(after)} tokens）。`,
              )
            : translateText(
                `Compacted conversation context in ${label}.`,
                `已在 ${label} 中压缩对话上下文。`,
              );
          appendLocalNotice(sid, {
            id: "compaction_finished_" + Date.now().toString(36),
            role: "system",
            rowKind: "system_event",
            kind: "compaction",
            content,
            status: "done",
          });
        }
      } else {
        // The read brings the summary card that takes this notice's place.
        const sock = getSocket();
        if (sock && sock.readyState === WebSocket.OPEN) {
          requestSessionLoad({ action: "load_session", session_id: sid }, true);
        }
      }
    }
    return;
  }
  if (type === "compaction_failed") {
    if (sid) {
      setRunPhase(sid, undefined);
      const info = data as { error?: unknown; user_initiated?: unknown; cancelled?: unknown };
      // A turn's own compaction that did not go through leaves the history
      // as it was and is tried again on a later request, so it says nothing.
      // Only a /compact the person ran reports how it ended.
      if (!info.user_initiated) return;
      const err = String(info.error ?? "");
      appendLocalNotice(sid, {
        id: "compaction_failed_" + Date.now().toString(36),
        role: "system",
        rowKind: "system_event",
        kind: "compaction",
        content: info.cancelled
          ? translateText("Compaction stopped; context unchanged.", "已停止压缩，上下文保持不变")
          : err
            ? translateText("Context compaction failed: ", "上下文压缩失败：") + err
            : translateText("Context compaction failed", "上下文压缩失败"),
        status: info.cancelled ? "done" : "error",
      });
    }
    return;
  }
}
