/**
 * Per-file Keep (ack/dismiss) and Revert helpers for chat `InlineEditDiff` drawers.
 *
 * Kept strictly lazy (imported only from `inline-edit-diff.tsx`) so zero bytes
 * enter `page_code_root` or `page_code_shell`. Uses OpenProgram's existing
 * `review_scope` + `review_file_diff` + `review_revert_hunk` WS protocol for
 * surgical single-file revert (paginating scope/diff, reverting all collected
 * hunks in reverse index order with rollback on mid-file failure), falling back
 * to `revert_turn` ONLY when the target file is the sole file changed in that turn.
 */
import { useSyncExternalStore } from "react";
import { reviewHunks, type ReviewHunk } from "@/components/center-tabs/review/review-diff-rows.ts";
import { requestReviewDiff, requestRevertHunk, type UndoHunk } from "@/components/center-tabs/review/use-review-diff";
import { requestReviewScope } from "@/components/center-tabs/review/use-review-scope";
import type { ReviewFile } from "@/components/center-tabs/review/review-tab-types";
import {
  idempotencyKeyFor,
  MutationRegistryCapacityError,
  wsMutationRequest,
  wsRequest,
} from "@/lib/net/ws/ws-request";
import { useSessionStore } from "@/lib/session-store";

export type InlineFileDecision = "kept" | "reverted";

const DECISION_LIMIT = 256;
const MAX_SCOPE_PAGES = 20;
const MAX_DIFF_PAGES = 20;
const decisions = new Map<string, InlineFileDecision>();
const decisionListeners = new Set<() => void>();

function notifyDecisionListeners(): void {
  for (const listener of [...decisionListeners]) listener();
}

function subscribeInlineFileDecisions(listener: () => void): () => void {
  decisionListeners.add(listener);
  return () => { decisionListeners.delete(listener); };
}

function normalizePath(raw: string): string {
  return raw.trim().replace(/\\/g, "/").replace(/^\.\//, "");
}

export function inlineFileDecisionKey(sessionId: string, assistantMsgId: string, filePath: string): string {
  return `${sessionId}\u0000${assistantMsgId}\u0000${normalizePath(filePath)}`;
}

export function getInlineFileDecision(
  sessionId: string | undefined,
  assistantMsgId: string | undefined,
  filePath: string | undefined,
): InlineFileDecision | null {
  if (!sessionId || !assistantMsgId || !filePath) return null;
  return decisions.get(inlineFileDecisionKey(sessionId, assistantMsgId, filePath)) ?? null;
}

export function setInlineFileDecision(
  sessionId: string,
  assistantMsgId: string,
  filePath: string,
  decision: InlineFileDecision | null,
): void {
  const key = inlineFileDecisionKey(sessionId, assistantMsgId, filePath);
  const prev = decisions.get(key) ?? null;
  decisions.delete(key);
  if (decision !== null) {
    decisions.set(key, decision);
    if (decisions.size > DECISION_LIMIT) {
      const oldest = decisions.keys().next().value;
      if (oldest !== undefined) decisions.delete(oldest);
    }
  }
  if (prev !== decision) notifyDecisionListeners();
}

/** Reactive subscription so multiple edit blocks touching the same file in one
 *  turn stay synchronized when one is kept, reverted, or undone. */
export function useInlineFileDecision(
  sessionId: string | undefined,
  assistantMsgId: string | undefined,
  filePath: string | undefined,
): InlineFileDecision | null {
  return useSyncExternalStore(
    subscribeInlineFileDecisions,
    () => getInlineFileDecision(sessionId, assistantMsgId, filePath),
    () => null,
  );
}

export function clearInlineFileDecisionsForTest(): void {
  decisions.clear();
  notifyDecisionListeners();
}

/** Match an inline diff section's path (absolute or repo-relative) against the
 *  authoritative `review_scope` file list. */
export function matchReviewFile(files: readonly ReviewFile[], targetPath: string): ReviewFile | null {
  const target = normalizePath(targetPath);
  if (!target) return null;
  for (const file of files) {
    if (normalizePath(file.path) === target || normalizePath(file.rel) === target) {
      return file;
    }
  }
  const suffixMatches = files.filter((file) => {
    const p = normalizePath(file.path);
    const r = normalizePath(file.rel);
    return p.endsWith(`/${target}`) || (r.length > 0 && target.endsWith(`/${r}`));
  });
  return suffixMatches.length === 1 ? suffixMatches[0] : null;
}

export interface InlineRevertUndo {
  sessionId: string;
  assistantMsgId: string;
  path: string;
  snapshotId: string;
  hunk: UndoHunk;
}

export type InlineRevertResult =
  | { status: "reverted"; mode: "hunk" | "turn"; path: string; undos?: InlineRevertUndo[] }
  | { status: "blocked"; error?: string }
  | { status: "conflict"; error?: string }
  | { status: "multi_file_whole_op" }
  | { status: "in_progress" }
  | { status: "error"; error?: string };

const COMMITTED_TURN_STATUSES = new Set(["committed", "ok", "ready"]);

function emitHistoryChanged(sessionId: string, assistantMsgId: string): void {
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent("turn-files-history-changed", {
      detail: { sessionId, assistantMsgId },
    }));
  }
}

/** Stitch paginated `_page_diff_lines` chunks back into one unbroken unified diff.
 *  Pages with `continued: true` open with a synthetic `@@ ... @@` continuation
 *  header emitted by the server (`diff.py:662-666`); stripping that header joins
 *  split hunks cleanly without breaking line counts. */
export function stitchDiffPages(pages: readonly { diff: string; continued?: boolean }[]): string {
  let combined = "";
  for (let i = 0; i < pages.length; i += 1) {
    let chunk = pages[i].diff;
    if (i > 0 && pages[i].continued) {
      const nl = chunk.indexOf("\n");
      chunk = nl >= 0 ? chunk.slice(nl + 1) : "";
    }
    if (!chunk) continue;
    if (combined && !combined.endsWith("\n")) combined += "\n";
    combined += chunk;
  }
  return combined;
}

async function revertTurnSingleFile(
  sessionId: string,
  assistantMsgId: string,
  matchedPath: string,
  signal: AbortSignal,
): Promise<InlineRevertResult> {
  const payload = { session_id: sessionId, msg_id: assistantMsgId };
  let operationKey: string;
  try {
    operationKey = idempotencyKeyFor(`revert_turn:${sessionId}`, payload);
  } catch (error) {
    if (error instanceof MutationRegistryCapacityError) {
      return { status: "error", error: "too_many_pending" };
    }
    return { status: "error", error: "idempotency_failed" };
  }
  const data = await wsMutationRequest<{
    session_id?: string;
    msg_id?: string;
    status?: string;
    conflicts?: unknown[];
    unavailable?: unknown[];
    errors?: string[];
    error?: string;
    error_code?: string;
  }>(
    operationKey,
    (reqSignal) => wsRequest(
      "revert_turn",
      { ...payload, idempotency_key: operationKey },
      "revert_turn_result",
      (reply) => reply.session_id === sessionId && reply.msg_id === assistantMsgId,
      4000,
      { requestId: true, signal: reqSignal },
    ),
    { signal },
  );
  if (signal.aborted) return { status: "error", error: "aborted" };
  if (!data) return { status: "error", error: "disconnected" };
  if (data.status === "in_progress") return { status: "in_progress" };
  if (data.status === "blocked") return { status: "blocked", error: data.error };
  if (data.status === "conflict" || (Array.isArray(data.conflicts) && data.conflicts.length > 0)) {
    return { status: "conflict", error: data.error || "conflict" };
  }
  if (Array.isArray(data.unavailable) && data.unavailable.length > 0) {
    return { status: "error", error: data.error || "unavailable" };
  }
  const errors = data.errors ?? (data.error ? [data.error_code ?? data.error] : []);
  if (errors.length > 0) return { status: "error", error: errors.join("; ") };
  if (data.status && !COMMITTED_TURN_STATUSES.has(data.status)) {
    return { status: "error", error: data.error || data.status };
  }

  useSessionStore.getState().applyLocalChange(sessionId, {
    kind: "overlay_set",
    rowId: assistantMsgId,
    fields: { reverted: true },
    clear: ["until_field_matches", "until_row_gone"],
  });
  emitHistoryChanged(sessionId, assistantMsgId);
  return { status: "reverted", mode: "turn", path: matchedPath };
}

/** Roll back previously applied hunk reverts in LIFO order so a mid-file
 *  failure never leaves a multi-hunk file half-reverted. */
async function rollbackAppliedUndos(undos: readonly InlineRevertUndo[]): Promise<{ status?: string; error?: string } | null> {
  let last: { status?: string; error?: string } | null = { status: "ready" };
  for (let i = undos.length - 1; i >= 0; i -= 1) {
    const undo = undos[i];
    last = await requestRevertHunk({
      sessionId: undo.sessionId,
      assistantMsgId: undo.assistantMsgId,
      scope: "turn",
      category: "All",
      query: "",
      sort: "path",
      path: undo.path,
      snapshotId: undo.snapshotId,
      hunk: undo.hunk,
    });
    if (last?.status !== "ready") return last;
  }
  return last;
}

/** Revert one file's changes from a completed turn using OpenProgram's existing
 *  `review_revert_hunk` API (or `revert_turn` for sole-file create/delete turns). */
export async function revertInlineDiffFile({
  sessionId,
  assistantMsgId,
  filePath,
  signal,
}: {
  sessionId: string;
  assistantMsgId: string;
  filePath: string;
  signal: AbortSignal;
}): Promise<InlineRevertResult> {
  const scopeBase = {
    sessionId,
    assistantMsgId,
    scope: "turn" as const,
    category: "All" as const,
    query: "",
    sort: "path" as const,
  };

  // Step 1: Paginate `review_scope` to locate the target file even past file #100.
  let currentSnapshot: string | undefined;
  let totalFiles = 0;
  let matched: ReviewFile | null = null;
  let scopeCursor: string | null = null;
  for (let page = 0; page < MAX_SCOPE_PAGES; page += 1) {
    const scopeData = await requestReviewScope({
      ...scopeBase,
      cursor: scopeCursor,
      snapshotId: currentSnapshot,
      signal,
    });
    if (signal.aborted) return { status: "error", error: "aborted" };
    if (!scopeData) return { status: "error", error: "disconnected" };
    if (scopeData.status !== "ready" || !scopeData.snapshot_id) {
      return { status: "error", error: scopeData.error || scopeData.reason || "unavailable" };
    }
    const files = scopeData.files ?? [];
    if (page === 0) {
      currentSnapshot = scopeData.snapshot_id;
      totalFiles = scopeData.file_count ?? files.length;
    }
    matched = matchReviewFile(files, filePath);
    if (matched) break;
    if (!scopeData.next_cursor) break;
    scopeCursor = scopeData.next_cursor;
  }
  if (!matched || !currentSnapshot) return { status: "conflict", error: "not_in_scope" };

  const soleFileInTurn = totalFiles === 1;
  const wholeFileOp = matched.op === "add" || matched.op === "delete";
  if (wholeFileOp) {
    return soleFileInTurn
      ? revertTurnSingleFile(sessionId, assistantMsgId, matched.path, signal)
      : { status: "multi_file_whole_op" };
  }

  // Step 2: Paginate `review_file_diff` ONCE to collect the file's complete diff.
  // Turn diffs compare immutable `before` -> `after` snapshots (`diff.py:689-717`),
  // so collecting all hunks up front avoids re-reading and re-applying the same hunk.
  const diffPages: Array<{ diff: string; continued?: boolean }> = [];
  let diffCursor: string | null = null;
  let diffComplete = false;
  for (let page = 0; page < MAX_DIFF_PAGES; page += 1) {
    if (signal.aborted) return { status: "error", error: "aborted" };
    const diffData = await requestReviewDiff({
      ...scopeBase,
      path: matched.path,
      cursor: diffCursor,
      snapshotId: currentSnapshot,
      signal,
    });
    if (signal.aborted) return { status: "error", error: "aborted" };
    if (!diffData) return { status: "error", error: "disconnected" };
    if (diffData.error === "STALE_SNAPSHOT") {
      return { status: "conflict", error: "STALE_SNAPSHOT" };
    }
    if (
      diffData.error
      || ["large", "large_line", "binary", "submodule"].includes(diffData.diff_state ?? "")
      || typeof diffData.diff !== "string"
      || !diffData.diff
    ) {
      return soleFileInTurn
        ? revertTurnSingleFile(sessionId, assistantMsgId, matched.path, signal)
        : { status: "conflict", error: diffData.error || diffData.diff_state || "no_diff" };
    }
    diffPages.push({ diff: diffData.diff, continued: diffData.continued });
    if (diffData.next_cursor == null) {
      diffComplete = true;
      break;
    }
    diffCursor = String(diffData.next_cursor);
  }
  if (!diffComplete) {
    return soleFileInTurn
      ? revertTurnSingleFile(sessionId, assistantMsgId, matched.path, signal)
      : { status: "conflict", error: "diff_truncated" };
  }

  const fullDiff = stitchDiffPages(diffPages);
  const hunks: ReviewHunk[] = reviewHunks(fullDiff, matched.op, false);
  // Never half-revert a file if any hunk is non-revertible.
  if (hunks.length === 0 || hunks.some((h) => !h.revertible)) {
    return soleFileInTurn
      ? revertTurnSingleFile(sessionId, assistantMsgId, matched.path, signal)
      : { status: "conflict", error: "not_revertible" };
  }

  // Step 3: Revert collected hunks in reverse index order (`len - 1 -> 0`) so
  // earlier hunk line numbers stay valid, rolling back via `reply.undo` if a
  // later hunk conflicts or fails.
  const appliedUndos: InlineRevertUndo[] = [];
  for (let i = hunks.length - 1; i >= 0; i -= 1) {
    if (signal.aborted) {
      if (appliedUndos.length > 0) await rollbackAppliedUndos(appliedUndos);
      return { status: "error", error: "aborted" };
    }
    let reply = await requestRevertHunk({
      ...scopeBase,
      path: matched.path,
      snapshotId: currentSnapshot,
      hunk: hunks[i],
    });
    if (reply?.error_code === "STALE_SNAPSHOT" && !signal.aborted) {
      const refreshed = await requestReviewScope({ ...scopeBase, cursor: null, signal });
      if (refreshed?.status === "ready" && refreshed.snapshot_id) {
        currentSnapshot = refreshed.snapshot_id;
        reply = await requestRevertHunk({
          ...scopeBase,
          path: matched.path,
          snapshotId: currentSnapshot,
          hunk: hunks[i],
        });
      }
    }
    if (signal.aborted) {
      if (appliedUndos.length > 0) await rollbackAppliedUndos(appliedUndos);
      return { status: "error", error: "aborted" };
    }
    if (!reply || reply.status !== "ready") {
      if (appliedUndos.length > 0) {
        await rollbackAppliedUndos(appliedUndos);
        emitHistoryChanged(sessionId, assistantMsgId);
      }
      if (!reply) return { status: "error", error: "disconnected" };
      if (reply.status === "blocked") return { status: "blocked", error: reply.error };
      if (reply.status === "conflict") return { status: "conflict", error: reply.error };
      return { status: "error", error: reply.error || reply.error_code || "revert_failed" };
    }
    if (reply.undo) {
      appliedUndos.push({
        sessionId,
        assistantMsgId,
        path: matched.path,
        snapshotId: currentSnapshot,
        hunk: reply.undo,
      });
    }
  }

  emitHistoryChanged(sessionId, assistantMsgId);
  return {
    status: "reverted",
    mode: "hunk",
    path: matched.path,
    undos: appliedUndos.length === hunks.length ? appliedUndos : undefined,
  };
}

/** Undo a single- or multi-hunk inline revert in LIFO order using the server undo hunks. */
export async function undoInlineRevert(
  undos: InlineRevertUndo | readonly InlineRevertUndo[],
): Promise<{ status?: string; error?: string } | null> {
  const list = Array.isArray(undos) ? undos : [undos];
  if (list.length === 0) return { status: "error", error: "nothing_to_undo" };
  const result = await rollbackAppliedUndos(list);
  emitHistoryChanged(list[0].sessionId, list[0].assistantMsgId);
  return result;
}
