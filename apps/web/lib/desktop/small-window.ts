"use client";

/** The menu row and button for the small window (desktop App). What moves the conversation is read when it is used
 *  (components/center-tabs/tab-actions/small-window.ts), since the phone shows the same menus without it. */
import { useMemo } from "react";

import { useTranslation } from "@/lib/i18n";
import type { DesktopBridge } from "./bridge/bridge-api";
import { useDesktopBridge } from "./use-desktop-bridge";

export const SMALL_WINDOW = "window-small-";

export const isSmallWindow = (bridge: DesktopBridge | null): boolean => Boolean(bridge?.windowId.startsWith(SMALL_WINDOW));

export interface SmallWindowAction {
  /** Whether this is a small window: the action then moves its conversation back. */
  small: boolean;
  label: string;
  /** For a conversation, or the open one. */
  run: (sessionId?: string | null) => void;
}

/** Null where there is no small window: a browser, or an older App. */
export function useSmallWindowAction(): SmallWindowAction | null {
  const { text } = useTranslation();
  const bridge = useDesktopBridge();
  return useMemo(() => {
    if (!bridge?.openSmallWindow) return null;
    const small = isSmallWindow(bridge);
    return {
      small,
      label: small ? text("Move to the main window", "移至主窗口") : text("Open in a small window", "在小窗口中打开"),
      run: (sessionId) => {
        void import("@/components/center-tabs/tab-actions/small-window")
          .then((module) => module.runSmallWindowAction(bridge, sessionId ?? null, text));
      },
    };
  }, [bridge, text]);
}
