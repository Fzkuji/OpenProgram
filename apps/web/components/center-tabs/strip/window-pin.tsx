"use client";

import { useEffect, useState } from "react";
import { Pin } from "lucide-react";

import { HoverTip } from "@/components/ui/tooltip";
import { isSmallWindow } from "@/lib/desktop/small-window";
import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { useTranslation } from "@/lib/i18n";
import styles from "./tab-strip.module.css";

/** Keeps this window above the other windows until it is pressed again; the App keeps the pin
 *  across a restart. Under Wayland only the desktop's own window menu can do it: a small window,
 *  which is meant to stay above, then says so. */
export function WindowPin() {
  const { text } = useTranslation();
  const bridge = useDesktopBridge();
  const pinWindow = bridge?.pinWindow;
  const [pinned, setPinned] = useState<boolean | null>(false);
  useEffect(() => {
    // The window keeps its pin when the page in it is loaded again.
    void pinWindow?.().then(setPinned).catch(() => {});
  }, [pinWindow]);
  if (!pinWindow || (pinned === null && !isSmallWindow(bridge))) return null;
  const label = pinned === null
    ? text("This desktop keeps windows on top itself: open the window's menu (Alt+Space) and choose Always on Top",
      "此桌面环境由系统置顶窗口：打开窗口菜单（Alt+Space），选择“置于顶层”")
    : pinned
    ? text("Stop keeping this window on top", "取消窗口置顶")
    : text("Keep this window on top", "窗口置顶");
  return (
    <HoverTip label={label} side="bottom">
      <button
        type="button"
        className={styles.menuBtn}
        data-window-pin=""
        aria-label={text("Keep this window on top", "窗口置顶")}
        aria-pressed={Boolean(pinned)}
        aria-disabled={pinned === null || undefined}
        onClick={() => { if (pinned !== null) void pinWindow(!pinned).then(setPinned).catch(() => {}); }}
      >
        <Pin size={16} />
      </button>
    </HoverTip>
  );
}
