"use client";

import { AppWindow } from "lucide-react";

import { HoverTip } from "@/components/ui/tooltip";
import { useSmallWindowAction } from "@/lib/desktop/small-window";
import styles from "./tab-strip.module.css";

/** In a small window: hands its conversation back to the main window. */
export function ToMainButton() {
  const action = useSmallWindowAction();
  if (!action?.small) return null;
  return (
    <HoverTip label={action.label} side="bottom">
      <button type="button" className={styles.menuBtn} data-to-main="" aria-label={action.label} onClick={() => action.run()}>
        <AppWindow size={16} />
      </button>
    </HoverTip>
  );
}
