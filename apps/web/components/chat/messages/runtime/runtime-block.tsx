"use client";
import { useFunctions } from "@/lib/abilities/functions-store";
import { pendingBranchSettings } from "@/lib/agents/branch-settings";

/**
 * Manual function run — renders a fn-form///run function call as the
 * same frameless execution timeline chat turns use
 * (docs/reference/design/ui/chat/chat-turn-visual-spec.html §3): TreeStep root with
 * only its direct children open by default, plus a
 * message-style footer below the tree — timestamp + Copy(result) /
 * Retry / Edit + the shared ``.message-nav`` version switcher.
 *
 * Fork semantics: Retry = sibling branch with unchanged params; Edit
 * reopens the fn-form prefilled and submits as a sibling branch with
 * edited params (fork_of_node). Old runs stay reachable via ◀ N/M ▶ —
 * nothing is ever appended at the conversation tail. Nested renders
 * (inside an assistant bubble) drop the footer.
 */
import { useEffect, useRef, useState } from "react";

import { Workflow } from "lucide-react";
import { surfaceOriginForChat } from "@/lib/desktop/desktop-bridge";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { formatUsageFooterLabel } from "@/lib/format-utils/format";
import { renderMathIn } from "@/lib/format-utils/markdown";
import { followCheckout, sendRuntimeCommand } from "@/lib/runtime-bridge/session/session-load";
import {
  selectRow,
  useSessionStore,
  type AgenticFunction,
  type ChatMsg,
} from "@/lib/session-store";
import { translateText, useTranslation } from "@/lib/i18n";
import { showToast } from "@/lib/format-utils/toast";
import { copyText } from "@/lib/clipboard";
import { startFunctionRetry } from "@/lib/runtime-bridge/actions/function-retry";
import { optimisticAction } from "@/lib/runtime-bridge/optimistic-action";
import { SECONDS, useNow } from "@/lib/clock/use-now";

import { isLive, isStopped } from "@/lib/chat/transcript/model/row-status";
import { SystemAccessRecovery } from "./system-access-recovery";
import { systemAccessRequired } from "@/lib/access/system-access-result";

import type { TNode } from "../execution/tree-types";
import { ExecutionStrip, StepRow, TreeStep, decodeEscapes } from "../execution/execution-strip";
import { StepExpansionScope } from "../execution/step-expansion";
import { ActionButton, MessageTimestamp, NavButton, SVG } from "../bubbles/message-actions";
import { renderMarkdown, useMarkdownReady } from "../bubbles/markdown";
import { runtimeAnswer, runtimeSummaryLabel } from "./runtime-summary";
import { useRowSessionId } from "../list/transcript-view-scope";

/** Commands go out as they are; a `load_session` goes through the managed
 *  session read, since the transcript applies only the reply to a read it
 *  registered. */
function wsSend(payload: unknown): boolean {
  return sendRuntimeCommand(payload);
}

/** Move HEAD to a sibling version, then reload so the transcript shows
 *  only that branch's run. Same op the chat-message ``< N/M >`` nav uses
 *  (POST /api/chat/checkout) — a pure display switch, nothing re-runs.
 *
 *  Optimistic (interaction-feedback policy): flip the CURRENT card into a
 *  spinner body + the target sibling index at 0ms so the click registers
 *  instantly. An accepted read clears the overlay even when conflict
 *  recovery returns the same run. On timeout we restore the card and toast. */
function checkoutSibling(
  sessionId: string,
  targetId: string,
  currentMsg: ChatMsg,
  targetIndex: number,
  setPosting: (pending: boolean) => void,
): void {
  const store = useSessionStore.getState();
  const id = currentMsg.id;
  const fields: Partial<ChatMsg> = { status: "running", contextTree: undefined, siblingIndex: targetIndex };
  const controller = new AbortController();
  const hasOverlay = () => useSessionStore.getState().overlaysByView[sessionId]?.[id]?.some(
    (overlay) => overlay.fields === fields,
  );
  // An unrelated read can clear the overlay while the POST is in flight.
  let posting = true;
  setPosting(true);
  const cancelTimer = optimisticAction(
    {
      apply: () => {
        store.applyLocalChange(sessionId, {
          kind: "overlay_set", rowId: id,
          fields,
          clear: ["until_read"],
        });
      },
      settled: () => !posting && !hasOverlay(),
      subscribe: useSessionStore.subscribe,
      revert: () => {
        if (posting) {
          controller.abort();
          setPosting(false);
        }
        if (hasOverlay()) {
          useSessionStore.getState().applyLocalChange(sessionId, { kind: "overlay_clear", rowId: id });
        }
      },
      onTimeoutMessage: translateText("Version switch timed out and was reverted.", "切换版本超时，已恢复原状。"),
    },
    showToast,
  );
  Promise.resolve(pendingBranchSettings(sessionId)).then(() => fetch("/api/chat/checkout", {
    method: "POST",
    signal: controller.signal,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, msg_id: targetId }),
  }))
    .then(async (response) => {
      if (response.ok) {
        const reply = await response.json().catch(() => null);
        if (!controller.signal.aborted) followCheckout(sessionId, reply);
      } else if (!controller.signal.aborted) {
        wsSend({ action: "load_session", session_id: sessionId });
      }
    })
    .catch(() => {
      /* revert is handled by the optimisticAction timeout */
    })
    .finally(() => {
      if (controller.signal.aborted) return;
      posting = false;
      setPosting(false);
      if (!hasOverlay()) cancelTimer();
    });
}

/** Extract the function name from a ``run fn(args)`` / ``run fn arg1``
 *  command — RuntimeBlock no longer renders the params in its header,
 *  so we don't need to parse them out. */
function parseRun(cmd: string): { fn: string } {
  const text = cmd.replace(/^(run|create|fix)\s+/i, "").trim();
  const paren = text.match(/^([\w.-]+)\s*\(/);
  if (paren) return { fn: paren[1] };
  const sp = text.indexOf(" ");
  return { fn: sp < 0 ? text : text.slice(0, sp) };
}

/** Tree for this run. Each Retry is a separate sibling node with its
 *  OWN contextTree (only the active branch's node renders), so we read
 *  the node's tree directly — no per-message attempts array anymore. */
function displayTree(msg: ChatMsg): TNode | null {
  return (msg.contextTree as TNode | undefined) || null;
}

export function RuntimeBlock({
  msg,
  nested,
  sessionIdOverride,
}: {
  msg: ChatMsg;
  /** True when rendered inside an assistant bubble (i.e. the call was
   *  initiated by the LLM itself, not by the user via fn-form). The
   *  user can't usefully "retry" a call the model made on its own —
   *  hide the Retry button in that mode, keep Copy JSON. */
  nested?: boolean;
  sessionIdOverride?: string;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const { text } = useTranslation();
  const [copied, setCopied] = useState(false);
  useMarkdownReady();

  const sessionId = useRowSessionId(sessionIdOverride || undefined);
  const running = isLive(msg.status);
  const { fn } = parseRun(msg.function || msg.content || "");
  const fnName = msg.function || fn;
  const tree = displayTree(msg);
  const systemAccessPaused = msg.status === "paused";
  const needsAccess = systemAccessPaused
    || (fnName === "gui_agent" && systemAccessRequired(tree?.output).length > 0);
  const accessRecovery = fnName === "gui_agent"
    && !systemAccessPaused
    && !running
    && systemAccessRequired(tree?.output).length > 0
    ? <SystemAccessRecovery output={tree?.output} autoOpen={false} /> : null;
  const streaming = running && !systemAccessPaused;

  // The summary's "mm:ss" counts whole seconds from the call's start.
  const startedMs = typeof msg.timestamp === "number" && msg.timestamp > 0
    ? (msg.timestamp > 1e12 ? msg.timestamp : msg.timestamp * 1000) : 0;
  const now = useNow(!nested && streaming && startedMs ? SECONDS : null, startedMs);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    try {
      renderMathIn(el);
    } catch {
      /* ignore */
    }
  }, [tree]);

  // Version navigation: a Retry forks the call as a SIBLING branch, so
  // the runs are DAG siblings (same predecessor) — navigated with the
  // same < N/M > switcher chat messages use, via HEAD checkout. Only the
  // active sibling is on the current branch, so the transcript renders
  // exactly one run; the switcher (and the Branches panel) reach the rest.
  const siblingIdx = msg.siblingIndex ?? 0; // 1-based
  const siblingTotal = msg.siblingTotal ?? 0;
  const hasSiblings = siblingTotal > 1;
  const [posting, setPosting] = useState(false);
  const branchPending = useSessionStore((s) =>
    Boolean(!nested && hasSiblings && sessionId && s.composerSettingsBySession?.[sessionId]?.branchSettingsPending),
  );
  const versionBusy = posting || branchPending;
  const usageHtml = !streaming
    ? formatUsageFooterLabel(
        (msg.usage as Parameters<typeof formatUsageFooterLabel>[0]) || null, text,
      )
    : "";

  // Fallback for malformed legacy runs without a stored function name.
  const headerLabel = text("Function call", "函数调用");
  const summaryLabel = runtimeSummaryLabel({
    fnName: fnName || headerLabel,
    status: msg.status,
    timestamp: msg.timestamp,
    now,
    tree,
    text,
  });
  const answer = nested ? null : runtimeAnswer({ fnName, status: msg.status, tree });

  // Re-run this exact code node with its persisted kwargs in the same
  // session. The backend validates id + function name before dispatching
  // a fresh sibling run through the forced-tool path.
  function doRetry() {
    if (!sessionId) return;
    // 0ms feedback (interaction-feedback policy): flip THIS card into the
    // new-version pending state right now; the new row
    // replaces it. Stuck retry reverts.
    const store = useSessionStore.getState();
    const rid = msg.id;
    const total = (msg.siblingTotal ?? 0) + 1;
    const requestId = crypto.randomUUID();
    const retryPayload: Record<string, unknown> = {
      action: "retry_function", session_id: sessionId, function: fnName,
      node_id: msg.id, retry_request_id: requestId, client_request_id: requestId,
    };
    const surface = surfaceOriginForChat(sessionId);
    if (surface) retryPayload.surface_ref = surface;
    startFunctionRetry({
      sessionId, requestId,
      apply: () => {
        store.applyLocalChange(sessionId, {
          kind: "overlay_set", rowId: rid,
          fields: { status: "running", contextTree: undefined, siblingIndex: total, siblingTotal: total },
          clear: ["until_row_gone"],
        });
        // Stop works from the click: it names this request until the
        // server's answer names the execution.
        if (!store.runningTasks[sessionId]) {
          store.setRunningTaskFor(sessionId, {
            session_id: sessionId, msg_id: rid, func_name: fnName,
            started_at: Date.now() / 1000, client_request_id: requestId,
          });
        }
      },
      settled: () => !selectRow(sessionId, rid)(useSessionStore.getState()),
      subscribe: useSessionStore.subscribe,
      restore: () => {
        const current = useSessionStore.getState();
        current.applyLocalChange(sessionId, { kind: "overlay_clear", rowId: rid });
        if (current.runningTasks[sessionId]?.client_request_id === requestId) {
          current.setRunningTaskFor(sessionId, null);
        }
      },
      send: () => wsSend(retryPayload), toast: showToast,
      timeoutMessage: text(
        "Retry could not be confirmed. Reload before trying again.",
        "尚未确认重试是否已开始，请刷新后再操作。",
      ),
    });
  }

  // 复制 = 根调用的返回值（用户关心的是结果，不是内部树结构）；
  // 还没有输出时退回 "函数名 + 入参"。
  function copyResult() {
    const root = tree;
    const out = root?.error ?? root?.output;
    const payload = out !== undefined && out !== null && String(out).trim() !== ""
      ? decodeEscapes(String(out))
      : JSON.stringify({ function: fnName, params: root?.params }, null, 2);
    void copyText(payload).then((ok) => {
      if (!ok) {
        showToast(text("Could not copy the result", "未能复制结果"), { tone: "error" });
        return;
      }
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    });
  }

  // 修改：重新弹出 fn-form，预填上次的参数；提交时以本次运行为锚点
  // fork 兄弟分支（旧运行保留在 ◀ N/M ▶ 里），语义 = 可改参数的重试。
  function editCall() {
    const root = tree;
    const fn = useFunctions.getState().functions.find(
      (f) => f.name === fnName,
    );
    if (!fn) {
      showToast(text(
        `Function ${fnName} not found.`, `找不到函数 ${fnName}。`,
      ), { tone: "error" });
      return;
    }
    const prefill: Record<string, string> = {};
    for (const [k, v] of Object.entries(root?.params || {})) {
      if (k === "runtime" || k === "callback") continue;
      prefill[k] = typeof v === "boolean"
        ? (v ? "True" : "False")
        : typeof v === "string" ? v : JSON.stringify(v);
    }
    useSessionStore.getState().openFnFormEdit(fn, prefill, msg.id);
  }

  // 底部行始终提供开始时间；顶层手动运行另外提供
  // 复制/重试/修改和版本切换，嵌套调用不暴露这些操作。
  const footer = (
    <div className="message-actions-footer runtime-actions-footer">
      <div className="message-actions">
        <MessageTimestamp timestamp={msg.timestamp} />
        {!nested ? (
          <ActionButton
            icon={copied ? SVG.check : SVG.copy}
            title={text("Copy result", "复制结果")}
            extraClass={copied ? "is-copied" : undefined}
            onClick={copyResult}
          />
        ) : null}
        {!nested && sessionId ? (
          <ActionButton
            icon={<Workflow aria-hidden />}
            title={text("Open run graph", "打开运行图")}
            onClick={() => useCenterTabs.getState().openRunTab(sessionId, { rootNodeId: msg.id, label: fnName || headerLabel })}
          />
        ) : null}
        {!nested && !streaming && !systemAccessPaused && fnName ? (
          <>
            <ActionButton
              icon={SVG.retry}
              title={text("Retry", "重试")}
              onClick={doRetry}
            />
            <ActionButton
              icon={SVG.pencil}
              title={text("Edit and re-run", "修改后重新运行")}
              onClick={editCall}
            />
          </>
        ) : null}
        {!nested && hasSiblings ? (
          <div className="message-nav">
            <NavButton
              dir="prev"
              label={text("Previous version", "上一个版本")}
              disabled={versionBusy || siblingIdx <= 1 || !sessionId || !msg.prevSiblingId}
              onClick={() =>
                sessionId &&
                msg.prevSiblingId &&
                checkoutSibling(sessionId, msg.prevSiblingId, msg, siblingIdx - 1, setPosting)
              }
            />
            <span className="message-nav-label">
              {siblingIdx} / {siblingTotal}
            </span>
            <NavButton
              dir="next"
              label={text("Next version", "下一个版本")}
              disabled={
                versionBusy || siblingIdx >= siblingTotal || !sessionId || !msg.nextSiblingId
              }
              onClick={() =>
                sessionId &&
                msg.nextSiblingId &&
                checkoutSibling(sessionId, msg.nextSiblingId, msg, siblingIdx + 1, setPosting)
              }
            />
          </div>
        ) : null}
      </div>
    </div>
  );

  const body = tree ? (
    <TreeStep node={tree} defaultKidsOpen sessionId={sessionId || undefined} ended={!running} />
  ) : (
    <StepRow
      icon="function"
      title={fnName || headerLabel}
      note={streaming ? text("Running…", "运行中…")
        : systemAccessPaused ? text("Paused", "已暂停")
        : isStopped(msg.status) ? text("Interrupted", "已中断")
        : undefined}
      running={streaming}
      error={msg.status === "error" || isStopped(msg.status)}
    />
  );
  const runtimeAfter = (
    usageHtml ? (
      <div
        className="runtime-usage-footer"
        data-technical=""
        dangerouslySetInnerHTML={{ __html: usageHtml }}
      />
    ) : null
  );

  // LLM-initiated calls keep the existing frameless tree unchanged.
  if (nested) {
    return (
      <StepExpansionScope view={sessionId || undefined} row={msg.id}>
      <div
        ref={ref}
        className="tl"
        data-open="1"
        id={streaming ? "runtime_pending" : undefined}
        data-function={fnName || undefined}
        data-msg-id={msg.id}
      >
        <div className="tl-body">{body}</div>
        {accessRecovery}
        {runtimeAfter}
        {footer}
      </div>
      </StepExpansionScope>
    );
  }

  // The function marker identifies the runtime row's type; it does not turn
  // the program run into an assistant/agent message identity.
  return (
    <StepExpansionScope view={sessionId || undefined} row={msg.id}>
    <div
      ref={ref}
      className="runtime-program-run"
      id={streaming ? "runtime_pending" : undefined}
      data-function={fnName || undefined}
      data-msg-id={msg.id}
      role="article"
      aria-label={`${text("Program run", "程序运行")} ${fnName || headerLabel}`}
    >
      <div className="runtime-program-avatar" aria-hidden="true">ƒ</div>
      <div className="runtime-program-content">
        <ExecutionStrip
          expansionId="run"
          label={summaryLabel}
          streaming={streaming}
          after={runtimeAfter}
        >
          {body}
        </ExecutionStrip>
        {accessRecovery}
        {answer && !needsAccess ? (
          <section className="runtime-program-conclusion" aria-label={text("Function reply", "函数答复")} data-function-answer>
            <div className="runtime-program-conclusion-summary message-content chat-text"
              dangerouslySetInnerHTML={{ __html: renderMarkdown(answer) }} />
          </section>
        ) : null}
        {footer}
      </div>
    </div>
    </StepExpansionScope>
  );
}
