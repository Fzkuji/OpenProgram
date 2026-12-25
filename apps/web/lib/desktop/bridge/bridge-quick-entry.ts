// Subscribes to Quick Entry overlay submissions from the Electron main process
// (apps/desktop/main/windows/quick-entry.js) and routes them into either a
// newly-created draft under the chosen project or a selected recent session.

import { queueComposerPrompt } from "@/lib/chat/composer-inbox";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { useLiveControlStore } from "@/lib/live-control/live-control-store";
import { useSessionStore } from "@/lib/session-store";
import { openNewChat, openSession } from "@/lib/tabs/navigation/open-session";
import type { DesktopBridge, QuickEntryDeliverPayload } from "./bridge-api";
import { showCenterSurface } from "./bridge-events";

export function formatQuickEntryPrompt(payload: QuickEntryDeliverPayload): string {
  const body = (payload.text || "").trim();
  const app = payload.appContext;
  if (!app?.appName) return body;
  const label = app.windowTitle ? `${app.appName} · ${app.windowTitle}` : app.appName;
  // As a Markdown quote, so where the selection ends is clear whatever it holds.
  const selection = app.selection?.trim() ? `[Selected Text]\n${app.selection.trim().replace(/^/gm, "> ")}\n\n` : "";
  return `[Active App: ${label}]\n\n${selection}${body}`;
}

export function subscribeQuickEntry(bridge: DesktopBridge): void {
  bridge.quickEntry?.onDeliver((payload) => {
    const text = formatQuickEntryPrompt(payload);
    if (!text) return;
    const autoSend = payload.autoSend !== false;
    const files = payload.picture
      ? [new File([payload.picture.png as BlobPart], payload.picture.name, { type: "image/png" })]
      : [];
    if (payload.picture === null) {
      showToast(translateText("The picture of the window could not be taken.", "无法截取该窗口的图片。"), { tone: "error" });
    }

    if (payload.mode === "session" && payload.sessionId) {
      queueComposerPrompt(payload.sessionId, { text, autoSend, files });
      openSession(payload.sessionId);
      return;
    }

    const draftId = openNewChat({ fresh: true });
    if (payload.projectId) {
      useSessionStore.getState().setPendingProject(draftId, payload.projectId);
      if (typeof window !== "undefined") {
        window.dispatchEvent(new Event("project-changed"));
      }
    }
    queueComposerPrompt(draftId, { text, autoSend, files });
    showCenterSurface();
  });

  bridge.liveControl?.onOpenSession?.((payload) => {
    const sid = (payload?.sessionId || "").trim();
    if (!sid) return;
    openSession(sid);
    showCenterSurface();
  });

  bridge.liveControl?.onToggleInline?.(() => {
    showCenterSurface();
    const rawId = (useSessionStore.getState().currentSessionId ?? "").trim();
    const sessionId = rawId && !rawId.startsWith("local_") ? rawId : undefined;
    void useLiveControlStore.getState().toggle(sessionId);
  });

  bridge.liveControl?.onFloatingExited?.(() => {
    useLiveControlStore.getState().syncFloatingClosed();
  });
}
