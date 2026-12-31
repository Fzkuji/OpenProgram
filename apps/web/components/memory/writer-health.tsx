"use client";

/**
 * The background memory writer's health, said in words, plus compact workspace
 * diagnostics and immediate Write / Organize controls.
 *
 * The writer runs out of sight; when it stops, conversations quietly stop
 * reaching memory. `/api/memory/status` carries its last outcome and the
 * worker announces a failure nothing will retry as a `memory_writer_failed`
 * frame. Both surfaces read the reason through `writerFailureText`.
 */
import { useEffect, useState } from "react";
import { ChevronRight, CircleAlert, Play, Sparkles } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { showToast } from "@/lib/format-utils/toast";
import { translateText, useTranslation } from "@/lib/i18n";
import { agoText } from "@/lib/i18n/format";
import { errorDetailText } from "@/lib/net/error-text";
import { cn } from "@/lib/utils";
import styles from "./memory-page.module.css";

/** Complete mapping for all 30 `MemoryWriteFailureCode` values (`backend.py`). */
const REASONS: Record<string, [string, string]> = {
  MISSING_SESSION_ID: ["the background write had no conversation ID to read from", "后台写入缺少对话 ID"],
  SESSION_NODES_UNAVAILABLE: ["the conversation history could not be read for writing", "无法读取对话历史以写入记忆"],
  WRITER_NO_PROGRESS: ["the writer's edits kept failing the memory checks", "写入的内容一直没通过记忆格式检查"],
  WRITER_PRECONDITION_FAILED: ["the memory workspace was not ready for the writer to start", "记忆工作区未满足写入前置条件"],
  MEMORY_PROVIDER_RESOLUTION_FAILED: ["no model is available for writing memory", "没有可用于写记忆的模型"],
  MODEL_TRANSPORT: ["the writer model could not be reached", "连不上写入用的模型"],
  MODEL_RATE_LIMIT: ["the writer model's usage limit was reached", "写入用的模型达到用量上限"],
  MODEL_PROVIDER_INTERNAL: ["the writer model's service failed", "写入用的模型服务出错"],
  MODEL_AUTHENTICATION: ["the writer model's sign-in is no longer valid, and no other model worked", "写入用的模型登录已失效，换别的模型也没成功"],
  MODEL_AUTHORIZATION: ["the writer model refused this account, and no other model worked", "写入用的模型拒绝了这个账号，换别的模型也没成功"],
  MODEL_INVALID_REQUEST: ["the writer model rejected the request, and no other model worked", "写入用的模型拒绝了请求，换别的模型也没成功"],
  MODEL_CONTEXT_LENGTH: ["the conversation is too long for the writer model", "对话超出了写入模型的上下文长度"],
  MODEL_CONTENT_POLICY: ["the writer model declined the content", "写入用的模型拒绝处理这段内容"],
  MODEL_TIMEOUT: ["the writer model timed out", "写入用的模型超时"],
  MODEL_FAILURE_UNKNOWN: ["the writer model returned an unrecognized error", "写入用的模型返回了未分类错误"],
  APPEND_ONLY_REQUIRED: ["only creating or appending records is permitted for this caller", "当前调用仅允许新增或追加记录"],
  COMMIT_REJECTED: ["the writer's edits still failed the memory checks after it was sent back to fix them", "写入的内容退回修改后仍没通过记忆格式检查"],
  CONCURRENT_UPDATE: ["memory was being changed elsewhere; it retries on its own", "记忆正被别处修改，会自动重试"],
  EMBEDDING_UNAVAILABLE: ["local semantic embeddings are not installed or unavailable", "本机语义向量模型未安装或不可用"],
  GIT_COMMIT_FAILED: ["memory changed but its history could not be saved", "记忆已修改，但历史记录保存失败"],
  INVALID_ARGUMENT: ["the memory change request had invalid arguments", "记忆修改请求包含无效参数"],
  INVALID_TOPIC_FORMAT: ["the writer's edits broke the memory format", "写入的内容不符合记忆格式"],
  MISSING_SOURCE: ["the writer added a paragraph that cites no conversation", "写入的段落没有引用对话"],
  OUTSIDE_FILE_READ_ONLY: ["the writer tried to change a file written outside OpenProgram", "写入试图修改 OpenProgram 之外写的文件"],
  SOURCE_NOT_ALLOWED: ["the writer cited a conversation it may not use", "写入引用了不能使用的对话"],
  PATCH_CONFLICT: ["a memory patch conflicted with newer edits on disk", "记忆补丁与磁盘上的最新修改冲突"],
  PATH_OUTSIDE_WORKSPACE: ["a memory edit pointed outside the memory workspace", "记忆修改指向了工作区之外的路径"],
  READ_ONLY_PATH: ["the writer tried to modify a derived or read-only memory file", "写入试图修改只读或派生的记忆文件"],
  TRANSACTION_FAILURE_UNKNOWN: ["the memory write transaction failed unexpectedly", "记忆写入事务发生未知失败"],
  WRITER_FAILURE_UNKNOWN: ["the background memory writer hit an unexpected error", "后台记忆写入器发生未知错误"],
};

export function writerFailureText(reasonCode: string | null | undefined): string {
  const pair = reasonCode ? REASONS[reasonCode] : undefined;
  return pair ? translateText(pair[0], pair[1]) : translateText("an unexpected error", "未知错误");
}

interface RetrySummary {
  waiting?: number;
  stopped?: number;
  next_attempt_at?: string | null;
  max_attempts?: number;
  reason_codes?: string[];
}

interface VerificationSummary {
  last?: { at?: string; outcome?: string } | null;
  passed?: number;
  repaired?: number;
  unrepaired?: number;
  error?: number;
}

interface WriterStatus {
  last_outcome: "success" | "failure" | null;
  last_success_at: string | null;
  last_failure: { at: string; reason_code: string; retryable: boolean } | null;
  /** Null until every conversation has been counted once. */
  pending_turns?: number | null;
  /** Conversations `pending_turns` leaves out because theirs is not known. */
  pending_turns_unknown?: number;
  /** Topic files whose bytes are not text: each stays out of memory on its own. */
  not_text?: string[];
  /** Why writing into this memory is paused for every conversation. */
  paused?: { scope: "workspace" | "credential"; reason_code: string; reason: string } | null;
  retries?: RetrySummary | null;
}

interface FullMemoryStatus {
  revision?: string;
  topic_files?: number;
  blocks?: number;
  embedding_available?: boolean;
  writer?: WriterStatus | null;
  verification?: VerificationSummary | null;
}

/**
 * Announces writer failures, paused state, and non-text files (`role="alert"`),
 * and provides a compact collapsible Workspace Health & Actions strip when
 * action endpoints are supplied.
 */
export function WriterHealthBanner({
  statusUrl,
  revision = 0,
  flushUrl,
  organizeUrl,
  onMutated,
}: {
  statusUrl: string;
  /** Changes when a topic save or delete lands; the status is read again. */
  revision?: number;
  flushUrl?: string;
  organizeUrl?: string;
  onMutated?: () => void;
}) {
  const { text } = useTranslation();
  const [status, setStatus] = useState<FullMemoryStatus | null>(null);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [flushing, setFlushing] = useState(false);
  const [organizing, setOrganizing] = useState(false);

  useEffect(() => {
    let live = true;
    fetch(statusUrl)
      .then(async (r) => (r.ok ? await r.json() as FullMemoryStatus | null : null))
      .then((data) => { if (live) setStatus(data ?? null); })
      .catch((cause) => { console.warn("[memory] writer status read failed", cause); });
    return () => { live = false; };
  }, [statusUrl, revision]);

  async function triggerFlush() {
    if (!flushUrl || flushing || organizing) return;
    setFlushing(true);
    try {
      const response = await fetch(flushUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const data = await response.json().catch(() => ({})) as {
        flushed_sessions?: string[];
        pending_found?: number;
        error?: unknown;
      };
      if (!response.ok) {
        throw new Error(errorDetailText(data.error, `HTTP ${response.status}`));
      }
      const count = data.flushed_sessions?.length ?? 0;
      showToast(
        count > 0
          ? text(`Wrote ${count} pending conversation${count === 1 ? "" : "s"} to memory.`, `已将 ${count} 段待处理对话写入记忆。`)
          : text("No pending conversations needed writing.", "当前没有待写入的对话。"),
      );
      onMutated?.();
    } catch (error) {
      showToast(text(`Write failed: ${error}`, `立即写入失败：${error}`), { tone: "error" });
    } finally {
      setFlushing(false);
    }
  }

  async function triggerOrganize() {
    if (!organizeUrl || flushing || organizing) return;
    setOrganizing(true);
    try {
      const response = await fetch(organizeUrl, { method: "POST" });
      const data = await response.json().catch(() => ({})) as {
        report?: { status?: string; changed_files?: string[] };
        error?: unknown;
      };
      if (!response.ok) {
        throw new Error(errorDetailText(data.error, `HTTP ${response.status}`));
      }
      const changed = data.report?.changed_files?.length ?? 0;
      showToast(
        changed > 0
          ? text(`Organized ${changed} topic file${changed === 1 ? "" : "s"}.`, `已整理 ${changed} 个主题文件。`)
          : text("Memory is already organized.", "记忆已是整理状态，无需修改。"),
      );
      onMutated?.();
    } catch (error) {
      showToast(text(`Organize failed: ${error}`, `整理失败：${error}`), { tone: "error" });
    } finally {
      setOrganizing(false);
    }
  }

  const writer = status?.writer ?? null;
  const notText = writer?.not_text ?? [];
  const notTextRow = notText.length > 0 && (
    <div className={styles.writerBanner} role="alert">
      <CircleAlert size={16} aria-hidden />
      <span>
        {text(
          `${notText.length === 1 ? "1 topic file is" : `${notText.length} topic files are`} not text and stay out of memory`,
          `${notText.length} 个主题文件不是文本，不进记忆`,
        )}
      </span>
      <span className={styles.writerBannerDetail}>
        {notText.slice(0, 3).map((path) => path.replace(/^topics\//, "")).join(", ")}
        {notText.length > 3 ? text(` and ${notText.length - 3} more`, ` 等 ${notText.length} 个`) : ""}
      </span>
    </div>
  );
  const paused = writer?.paused;
  const pausedRow = paused && (
    <div className={styles.writerBanner} role="alert">
      <CircleAlert size={16} aria-hidden />
      <span>
        {text("Writing paused: ", "写入暂停：")}
        {writerFailureText(paused.reason_code)}
      </span>
    </div>
  );

  const failed = writer?.last_outcome === "failure" && writer.last_failure;
  const since = writer?.last_success_at ? Date.parse(writer.last_success_at) / 1000 : 0;
  const pending = writer?.pending_turns ?? 0;
  const waitingText = (writer?.pending_turns_unknown ?? 0) > 0
    ? text(`at least ${pending} turns waiting`, `至少 ${pending} 轮对话待写入`)
    : text(`${pending} turns waiting`, `${pending} 轮对话待写入`);
  const failureDetail = [
    since
      ? text(`last written ${agoText(text, since)}`, `上次写入成功：${agoText(text, since)}`)
      : text("nothing written yet", "还没有成功写入过"),
    pending > 0 ? waitingText : "",
  ].filter(Boolean).join(" · ");

  const failureRow = failed && writer?.last_failure && (
    <div className={styles.writerBanner} role="alert">
      <CircleAlert size={16} aria-hidden />
      <span>
        {text("Conversations are not reaching memory: ", "对话没有写进记忆：")}
        {writerFailureText(writer.last_failure.reason_code)}
        {writer.last_failure.retryable ? text("; retrying on its own", "；会自动重试") : ""}
      </span>
      <span className={styles.writerBannerDetail}>{failureDetail}</span>
    </div>
  );

  const retries = writer?.retries;
  const retryCount = (retries?.waiting ?? 0) + (retries?.stopped ?? 0);
  const verification = status?.verification;
  const hasHealthStrip = Boolean(status && (flushUrl || organizeUrl));
  const healthBadgeVariant = paused || failed
    ? "destructive"
    : retryCount > 0
      ? "warning"
      : "success";
  const healthBadgeLabel = paused
    ? text("Paused", "已暂停")
    : failed
      ? text("Writer failing", "写入出错")
      : retryCount > 0
        ? text(`${retryCount} retrying`, `${retryCount} 项重试中`)
        : text("Writer healthy", "写入正常");

  return (
    <>
      {failureRow}
      {!failed && pausedRow}
      {notTextRow}
      {hasHealthStrip && (
        <div className="border-b border-border bg-bg-primary px-6 py-2">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              className="inline-flex items-center gap-1.5 rounded-md px-1.5 py-0.5 text-fs-xs text-text-muted hover:text-text-bright focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              aria-expanded={detailsOpen}
              onClick={() => setDetailsOpen((prev) => !prev)}
            >
              <ChevronRight
                size={12}
                aria-hidden="true"
                className={cn("op-disclosure-chev", detailsOpen && "rotate-90")}
              />
              <Badge variant={healthBadgeVariant} dot>{healthBadgeLabel}</Badge>
              {typeof status?.topic_files === "number" && (
                <span>
                  {text(
                    `${status.topic_files} topics · ${status.blocks ?? 0} blocks`,
                    `${status.topic_files} 个主题 · ${status.blocks ?? 0} 条记录`,
                  )}
                </span>
              )}
              {since > 0 && (
                <span>
                  · {text(`last write ${agoText(text, since)}`, `上次写入 ${agoText(text, since)}`)}
                </span>
              )}
              {pending > 0 && (
                <span>· {waitingText}</span>
              )}
            </button>
            <div className="ml-auto flex items-center gap-2">
              {flushUrl && (
                <Button
                  type="button"
                  variant="elevated"
                  size="xs"
                  disabled={flushing || organizing}
                  onClick={triggerFlush}
                >
                  <Play size={12} aria-hidden="true" />
                  {flushing ? text("Writing…", "写入中…") : text("Write now", "立即写入")}
                </Button>
              )}
              {organizeUrl && (
                <Button
                  type="button"
                  variant="elevated"
                  size="xs"
                  disabled={flushing || organizing}
                  onClick={triggerOrganize}
                >
                  <Sparkles size={12} aria-hidden="true" />
                  {organizing ? text("Organizing…", "整理中…") : text("Organize now", "立即整理")}
                </Button>
              )}
            </div>
          </div>
          <MotionDrawer open={detailsOpen}>
            <div className="mt-2 grid grid-cols-1 gap-2 rounded-md border border-border bg-bg-secondary p-3 text-fs-xs text-text-muted sm:grid-cols-3">
              <div className="flex flex-col gap-0.5">
                <span className="font-medium text-text-primary">{text("Workspace revision", "工作区版本")}</span>
                <span className="font-mono text-fs-2xs">{status?.revision ? status.revision.slice(0, 12) : "—"}</span>
              </div>
              <div className="flex flex-col gap-0.5">
                <span className="font-medium text-text-primary">{text("Retries & last error", "重试与最近错误")}</span>
                <span>
                  {retryCount > 0
                    ? text(
                      `${retries?.waiting ?? 0} waiting, ${retries?.stopped ?? 0} stopped`,
                      `${retries?.waiting ?? 0} 个等待重试，${retries?.stopped ?? 0} 个已停止`,
                    )
                    : writer?.last_failure?.reason_code
                      ? text(
                        `Last error: ${writerFailureText(writer.last_failure.reason_code)}`,
                        `上次错误：${writerFailureText(writer.last_failure.reason_code)}`,
                      )
                      : text("No active retries", "无重试任务")}
                </span>
              </div>
              <div className="flex flex-col gap-0.5">
                <span className="font-medium text-text-primary">{text("Verification", "写入校验")}</span>
                <span>
                  {verification && ((verification.passed ?? 0) + (verification.repaired ?? 0) + (verification.unrepaired ?? 0) + (verification.error ?? 0)) > 0
                    ? text(
                      `${verification.passed ?? 0} passed · ${verification.repaired ?? 0} repaired · ${verification.unrepaired ?? 0} unrepaired`,
                      `通过 ${verification.passed ?? 0} · 修复 ${verification.repaired ?? 0} · 未修复 ${verification.unrepaired ?? 0}`,
                    )
                    : text("No verification runs yet", "暂无校验记录")}
                </span>
              </div>
            </div>
          </MotionDrawer>
        </div>
      )}
    </>
  );
}
