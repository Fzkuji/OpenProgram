"use client";

import type { ReactElement, ReactNode } from "react";
import { Button } from "@/components/ui/button";
import type { DocumentNotice } from "@/lib/files/document/document-notice";
import { changedText } from "@/lib/files/document/document-types";
import { useTranslation } from "@/lib/i18n";
import styles from "./document-window.module.css";

export interface DocumentNoticeActions {
  refresh: () => void;
  retry: () => void;
  saveCopy: () => void;
  showDisk: () => void;
  exportDraft: () => void;
  discard: () => void;
  /** Reads the file again and marks what differs; Office and PDF files have it. */
  showExternal?: () => void;
  /** For the change that was asked for: whether it is marked, and `undo` where this window can take it back. */
  change: { shown: boolean; show: () => void; keep: () => void; undo?: () => void; undoing: boolean };
}

/** The one bar that says something about the state of the file. A kind of notice without a bar fails the type check. */
export function DocumentNoticeBar({ notice, actions }: { notice: DocumentNotice; actions: DocumentNoticeActions }): ReactElement {
  const { text } = useTranslation();
  const button = (label: string, run: () => void, disabled = false) =>
    <Button type="button" variant="elevated" size="sm" disabled={disabled} onClick={run}>{label}</Button>;
  const bar = (sentence: string, buttons?: ReactNode) => <div className={styles.updateNotice} data-document-notice={notice.kind} role={notice.kind === "failed" ? "alert" : "status"}>
    <span className={notice.kind === "failed" ? "text-(--error-document)" : undefined}>{sentence}</span>
    {buttons}
  </div>;
  const draftButtons = <>
    {button(text("View disk version", "查看磁盘版本"), actions.showDisk)}
    {button(text("Export draft", "导出草稿"), actions.exportDraft)}
    {button(text("Discard draft", "丢弃草稿"), actions.discard)}
  </>;
  switch (notice.kind) {
    case "changed":
      return bar(changedText(text, notice.draft), notice.draft
        ? <>{button(text("Save a copy", "另存副本"), actions.saveCopy)}{draftButtons}</>
        : <>{button(text("Refresh", "刷新"), actions.refresh)}{actions.showExternal && button(text("Show what changed", "显示修改之处"), actions.showExternal)}</>);
    case "failed":
      return bar(notice.message, <>{button(text("Retry", "重试"), actions.retry)}{notice.draft && draftButtons}</>);
    case "unknown-encoding":
      return bar(text("The encoding of this file is not known, so it is read-only here.", "无法确定此文件的编码，因此在这里为只读。"));
    case "read-change": {
      const { shown, show, keep, undo, undoing } = actions.change;
      return bar(undo ? text("This document was changed.", "此文档已被修改。")
        : text("This document was changed. To undo it, use Undo below the reply that made the change.", "此文档已被修改。如需撤销，请在作出修改的回复下方点击“撤回”。"),
      <>{!shown && button(text("Show what changed", "显示修改之处"), show)}
        {undo && button(text("Undo", "撤销"), undo, undoing)}
        {button(text("Keep", "保留"), keep)}</>);
    }
  }
}
