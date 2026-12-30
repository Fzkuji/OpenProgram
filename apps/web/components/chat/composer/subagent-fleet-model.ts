/**
 * Pure active sub-agent fleet selectors and status derivation.
 *
 * Scans a session's transcript rows (`sub_agent_step` rows and nested
 * `attachCards`) for actively running or cancelling sub-agents and background
 * agent jobs (`isAgentLive`). Designed for O(N) zero-allocation boolean
 * polling in `ComposerCards` so idle sessions incur 0 extra React commits.
 */
import type { Text } from "../../../lib/i18n/format.ts";
import { filterUnreconciledPreparing, type ToolPreparingEntry } from "../../../lib/chat/tool-preparing.ts";
import type { AssistantBlock, ChatMsg, RetryStatus } from "../../../lib/chat/transcript/model/rows.ts";
import { doingOf, doingWords } from "../messages/execution/doing.ts";
import { hasActiveSubAgents, isLiveSubAgentCard } from "./subagent-fleet-check.ts";

export { hasActiveSubAgents };

export interface ActiveSubAgent {
  /** Stable identifier: job_id, else head_id, else card row id. */
  key: string;
  /** Transcript row id of the sub-agent card itself. */
  cardId: string;
  /** Owning parent turn row id (or cardId when standalone). */
  anchorId: string;
  /** Display role or agent name (e.g. explorer, verifier). */
  name: string;
  /** Live agent lifecycle status (`pending`, `queued`, `running`, `cancelling`). */
  status: NonNullable<NonNullable<ChatMsg["attach"]>["status"]>;
  /** Session hosting the sub-agent's own transcript branch. */
  targetSessionId: string;
  headId: string;
  jobId: string;
  executionId: string;
  statusVersion?: number;
  startedAtMs: number | null;
  prompt: string;
}

function normalizeTimestampMs(raw: unknown): number | null {
  if (typeof raw !== "number" || !Number.isFinite(raw) || raw <= 0) return null;
  return raw > 1e12 ? raw : raw * 1000;
}

function startedAtOf(card: ChatMsg): number | null {
  const attachStarted = normalizeTimestampMs((card.attach as { started_at?: unknown } | undefined)?.started_at);
  if (attachStarted !== null) return attachStarted;
  return normalizeTimestampMs(card.timestamp);
}

/** Collect all actively running / cancelling sub-agents in `sessionId`,
 *  deduplicated by `job_id || head_id || card.id` in transcript order. */
export function collectActiveSubAgents(
  order: readonly string[] | undefined,
  rows: Readonly<Record<string, ChatMsg>> | undefined,
  sessionId: string,
): ActiveSubAgent[] {
  if (!order?.length || !rows || !sessionId) return [];
  const byKey = new Map<string, ActiveSubAgent>();

  const record = (card: ChatMsg, anchorId: string) => {
    if (!isLiveSubAgentCard(card)) return;
    const attach = card.attach;
    const key = attach.job_id || attach.head_id || card.id;
    const name = (attach.label || "").trim()
      || (attach.head_id || "").slice(0, 8)
      || "Sub-agent";
    byKey.set(key, {
      key,
      cardId: card.id,
      anchorId,
      name,
      status: attach.status,
      targetSessionId: attach.session_id || sessionId,
      headId: attach.head_id || "",
      jobId: attach.job_id || "",
      executionId: attach.execution_id || "",
      statusVersion: typeof attach.status_version === "number" ? attach.status_version : undefined,
      startedAtMs: startedAtOf(card),
      prompt: attach.prompt || "",
    });
  };

  for (const id of order) {
    const row = rows[id];
    if (!row) continue;
    if (isLiveSubAgentCard(row)) {
      record(row, row.id);
    }
    if (row.attachCards?.length) {
      for (const card of row.attachCards) {
        if (isLiveSubAgentCard(card)) {
          record(card, row.id);
        }
      }
    }
  }

  return [...byKey.values()];
}

/** Live human-readable activity phrase for one sub-agent row in the fleet strip. */
export function subAgentFleetStatusText(
  agent: Pick<ActiveSubAgent, "status">,
  {
    blocks = [],
    retry,
    preparing = [],
    text,
  }: {
    blocks?: readonly AssistantBlock[];
    retry?: RetryStatus;
    preparing?: readonly ToolPreparingEntry[];
    text: Text;
  },
): string {
  if (agent.status === "cancelling") return text("Cancelling…", "正在取消…");
  const unreconciled = filterUnreconciledPreparing(preparing, blocks);
  if (blocks.length > 0 || retry || unreconciled.length > 0) {
    return doingWords(doingOf(blocks, { retry, preparing: unreconciled }), text);
  }
  return text("Running…", "运行中…");
}
