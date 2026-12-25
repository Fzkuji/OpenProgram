import { translateText } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { isWindowsPlatform } from "@/lib/shortcut-keys";
import type { LiveControlConfirmation, LiveControlSnapshot } from "./live-control-application";

export interface ConfirmationNotice {
  sessionId: string;
  confirmId: string;
  pending: boolean;
  text: string;
}

export function noticeForPrompt(snapshot: LiveControlSnapshot | null, notice: ConfirmationNotice | null) {
  return notice && snapshot?.id === notice.sessionId && snapshot.pending_confirmations?.[0]?.id === notice.confirmId
    ? notice : null;
}

function failureText(error: unknown): string {
  if (error instanceof HttpError) {
    if (error.code === "physical_input_required") {
      return translateText("Please click to confirm with your mouse.", "请用鼠标点击确认。");
    }
    if (error.code === "physical_check_unavailable") {
      return isWindowsPlatform()
        ? translateText("OpenProgram cannot detect the mouse and keyboard. Restart it, then try again.",
          "OpenProgram 无法检测鼠标和键盘输入，请重启后再试。")
        : translateText(
          "Grant Accessibility permission in System Settings to approve confirmations.",
          "请在系统设置中开启辅助功能权限后再确认。",
        );
    }
  }
  return errorDetailText(error, translateText("Confirmation failed.", "确认操作失败。"));
}

/** A stalled event stream must not leave an expired decision on screen.
 * The caller only refreshes the same snapshot if it still owns the prompt. */
export function scheduleConfirmationExpiry<S extends LiveControlSnapshot>(
  snapshot: S | null, refresh: (current: S) => void,
) {
  const deadline = snapshot?.pending_confirmations?.[0]?.deadline_at;
  if (!snapshot || !deadline || !Number.isFinite(deadline)) return;
  const timer = setTimeout(() => refresh(snapshot), Math.max(0, Math.ceil(deadline * 1000 - Date.now())));
  return () => clearTimeout(timer);
}

/** Each surface owns its submissions. POST acknowledges a decision, while
 * SSE publishes snapshots independently, including ones queued before POST. */
export function createLiveConfirmations<S extends LiveControlSnapshot>() {
  let session: string | null = null;
  let sending: ConfirmationNotice | null = null;
  const retired = new Map<string, number>();

  function selectSession(id: string) {
    if (session !== id) {
      session = id;
      sending = null;
      retired.clear();
    }
    const now = Date.now() / 1000;
    for (const [key, deadline] of retired) if (deadline <= now) retired.delete(key);
  }

  function retire(prompt: LiveControlConfirmation) {
    retired.set(prompt.id, prompt.deadline_at);
  }

  function receive(snapshot: S, previous: S | null, resolvedId?: string): S {
    selectSession(snapshot.id);
    const prompts = snapshot.pending_confirmations ?? [];
    const prior = previous?.id === snapshot.id ? previous.pending_confirmations ?? [] : [];
    const now = Date.now() / 1000;
    const stopped = snapshot.state === "paused" || snapshot.state === "stopped" || snapshot.state === "error";
    const active = (p: LiveControlConfirmation) =>
      p.id !== resolvedId && !retired.has(p.id) && Number.isFinite(p.deadline_at) && p.deadline_at > now;
    let pending = stopped ? [] : prompts.filter(active);
    let keepPrevious = false;
    // A late confirmation.resolved(A) may carry an empty snapshot from
    // before B was requested. It settles A alone. A full session shutdown
    // or a newer snapshot without that event still clears all prompts.
    if (!stopped && !pending.length && (resolvedId || prompts.some(p => retired.has(p.id)))) {
      pending = prior.filter(active);
      keepPrevious = pending.length > 0;
    }
    for (const prompt of prior) {
      if (!pending.some(p => p.id === prompt.id)) retire(prompt);
    }
    const source = keepPrevious && previous ? previous : snapshot;
    return pending.length === source.pending_confirmations?.length
      ? source : { ...source, pending_confirmations: pending };
  }

  async function respond(sessionId: string, confirmId: string, approved: boolean, owner: {
    current: () => S | null;
    publish: (notice: ConfirmationNotice | null, snapshot?: S) => void;
  }, always = false) {
    const snapshot = owner.current();
    const prompt = snapshot?.pending_confirmations?.[0];
    if (!sessionId || !confirmId || snapshot?.id !== sessionId || prompt?.id !== confirmId) return;
    selectSession(sessionId);
    if (sending?.confirmId === confirmId || retired.has(confirmId)) return;
    if (!Number.isFinite(prompt.deadline_at) || prompt.deadline_at <= Date.now() / 1000) return;

    const attempt = { sessionId, confirmId, pending: true, text: "" };
    sending = attempt;
    owner.publish(attempt);
    let failure = "";
    try {
      const reply = await jsonFetch<{ ok?: unknown; approved?: unknown }>(
        `/api/live-control/sessions/${encodeURIComponent(sessionId)}/confirm/${encodeURIComponent(confirmId)}`,
        { method: "POST", body: JSON.stringify({ approved, ...(approved && always && { always }) }) },
      );
      if (reply?.ok !== true || reply.approved !== approved) failure = failureText(null);
    } catch (error) {
      // Missing or expired prompts are no longer actionable, even when
      // another client answered first. A refused physical click can retry.
      if (!(error instanceof HttpError && error.status === 404)) failure = failureText(error);
    }
    if (sending !== attempt) return;
    sending = null;
    const current = owner.current();
    if (current?.id !== sessionId || current.pending_confirmations?.[0]?.id !== confirmId) {
      owner.publish(null);
      return;
    }
    if (failure) {
      owner.publish({ sessionId, confirmId, pending: false, text: failure });
      return;
    }
    retire(prompt);
    owner.publish(null, { ...current, pending_confirmations: current.pending_confirmations.slice(1) });
  }

  return { receive, respond };
}
