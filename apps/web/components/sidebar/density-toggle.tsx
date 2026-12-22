"use client";

import { LayoutGrid, List } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import { setRecentsView, useRecentsView } from "@/lib/prefs/recents-view";
import styles from "./sidebar.module.css";
import { HEADER_ACTION_BUTTON } from "./sessions/activity-header";

/** A wide sidebar's cards hold their first chats, or a square for every chat. */
export function DensityToggle() {
  const { text } = useTranslation();
  const view = useRecentsView();
  if (view.groupBy !== "project") return null;
  const choices = [["list", text("Chats as a list", "会话列成行"), List], ["squares", text("Chats as squares", "会话显示为色块"), LayoutGrid]] as const;
  return (
    <div role="radiogroup" aria-label={text("What cards show", "卡片内容")} data-flip="density" className="mr-[10px] flex shrink-0 items-center gap-[2px]">
      {choices.map(([density, label, Icon]) => (
        <button key={density} type="button" role="radio" aria-checked={view.density === density} aria-label={label} data-tip={label}
          onClick={() => setRecentsView({ density })}
          className={HEADER_ACTION_BUTTON + " isolate cursor-pointer" + (view.density === density ? " text-text-primary" : " text-text-muted")}>
          {view.density === density ? <span aria-hidden="true" data-flip="density-chosen" data-flip-size="" className={styles.chosen} /> : null}
          <Icon size={16} aria-hidden="true" />
        </button>
      ))}
    </div>
  );
}
