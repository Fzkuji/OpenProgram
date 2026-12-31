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
import type { JobDoing } from "../../../lib/chat/transcript/job-doing.ts";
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

/** Admitted and not started yet: it waits for one that runs to end. */
export const isQueued = (agent: Pick<ActiveSubAgent, "status">): boolean =>
  agent.status === "queued" || agent.status === "pending";

/** What one sub-agent does, for its row in the fleet strip: from its reply
 *  when its transcript is open, else from its Job's latest frame, else the
 *  first line of the task it was given. */
export function subAgentFleetStatusText(
  agent: Pick<ActiveSubAgent, "status" | "prompt">,
  {
    job,
    blocks = [],
    retry,
    preparing = [],
    text,
  }: {
    job?: JobDoing;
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
  if (isQueued(agent)) return text("Queued", "排队中");
  if (job) return doingWords(job, text);
  return agent.prompt.split("\n").map((line) => line.trim()).find(Boolean) || text("Running…", "运行中…");
}
