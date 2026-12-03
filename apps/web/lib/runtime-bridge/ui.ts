/**
 * UI state — run flag, status badge, and popover coordination.
 *
 * Consumers import these exports directly. Imported for side effects by AppShell.
 */

import { useSessionStore, type StatusTone } from "@/lib/session-store";
import { pushStatusBadge, setLastStatusSource } from "@/lib/tabs/top-bar-sync";
import { startChannelHealthPoll, stopChannelHealthPoll } from "./session/conversations";
import { runtimeState } from "./state";
import { channelBrand } from "@/lib/channels/channel-brands";

/* ===== Run / pause =============================================== */

export function setRunning(running: boolean): void {
  runtimeState.isRunning = running;
  if (!running) runtimeState.isPaused = false;

  // The React composer's send/stop button reads its own session scope's
  // ``running``, not this legacy flag. Bridge them via the keyed setter so
  // ``running_task`` WS events (which land in legacy handlers and call
  // ``setRunning(true)``) actually flip the button.
  const sid = runtimeState.currentSessionId || "";
  if (sid) {
    const store = useSessionStore.getState();
    if (running) {
      // 已有带 msg_id/execution_id 的真实 task 时不要用空占位覆盖——
      // 冲掉 execution_id 会让停止键发不出 execution.cancel。
      const existing = store.runningTasks[sid];
      if (!existing || (!existing.msg_id && !existing.execution_id)) {
        store.setRunningTaskFor(sid, { session_id: sid, msg_id: "" });
      }
    } else {
      store.setRunningTaskFor(sid, null);
    }
  }

  updateSendBtn();
  document.querySelectorAll<HTMLButtonElement>(".fn-form-run-btn").forEach((b) => {
    b.disabled = running;
    b.style.opacity = running ? "0.4" : "";
    b.style.cursor = running ? "not-allowed" : "";
  });
}

function renderStatusBadge(
  text: string,
  klass: string,
  dotKlass: string,
  // Hover text for the chip's HoverTip. Defaults to `text` (the short
  // label) but callers pass the fuller "connected · <source>" string.
  hoverTitle?: string,
): void {
  // The environment chip renders this from the session store; nothing
  // here writes the DOM.
  const tone: StatusTone = dotKlass.includes("--ok")
    ? "ok"
    : dotKlass.includes("--warn")
      ? "warn"
      : dotKlass.includes("--err")
        ? "err"
        : "connecting";
  pushStatusBadge({
    label: text.split(" · ")[0],
    tone,
    paused: klass.includes("paused"),
    title: hoverTitle ?? text,
  });
}

/** Record the bound channel account's health (channel status poll). */
export function setChannelHealth(state: string): void {
  const health = state === "ok" || state === "warn" || state === "err" ? state : "unknown";
  try {
    useSessionStore.getState().setChannelHealth(health);
  } catch {
    /* ignore */
  }
}

export function updateSendBtn(): void {
  // `deriveStatusBadge` already maps isPaused / isRunning → paused / running.
  pushStatusBadge();
}

export function updatePauseBtn(): void {
  updateSendBtn();
}

export function updateStatus(status: string, source?: string): void {
  setLastStatusSource(source);
  const connected = status === "connected";
  const dotKlass = connected ? "indicator-dot sm --ok" : "indicator-dot sm --err";
  const text = connected ? source || "Local" : "disconnected";
  const hoverTitle = connected
    ? source
      ? "connected · " + source
      : "connected · local worker"
    : "disconnected";
  renderStatusBadge(
    text,
    connected ? "status-badge" : "status-badge disconnected",
    dotKlass,
    hoverTitle,
  );
  // No native `title` here: it produced the OS's black tooltip on top of
  // our own HoverTip (Radix Tooltip), so the chip showed two tooltips at
  // once. The chip's hover text is supplied to the store as
  // statusBadge.title and rendered only by HoverTip.
}

/* ===== Channel / title helpers =================================== */

function channelPrefixFor(channel: string, accountId?: string): string {
  if (!channel) return "";
  const brand = channelBrand(channel);
  return accountId ? brand + " (" + accountId + ")" : brand;
}

export function refreshStatusSource(): void {
  const cid = runtimeState.currentSessionId ?? null;
  const conv = (cid ? runtimeState.conversations[cid] : null) as
    | { channel?: string; account_id?: string; source?: string }
    | null
    | undefined;

  let ch: string | null = null;
  let acct: string | null = null;
  const pending = runtimeState._pendingChannelChoice;
  if (conv && conv.channel) {
    ch = conv.channel;
    acct = conv.account_id || null;
  } else if (pending && pending.channel) {
    ch = pending.channel;
    acct = pending.account_id || null;
  }

  const parts: string[] = [];
  if (ch) {
    parts.push(channelPrefixFor(ch, acct || undefined));
  } else if (conv && conv.source) {
    parts.push(conv.source);
  }
  updateStatus("connected", parts.join(" · "));

  if (ch) {
    startChannelHealthPoll(ch, acct || "default");
  } else {
    stopChannelHealthPoll();
  }
}

export function closeAllPopovers(_except?: string): void {}
