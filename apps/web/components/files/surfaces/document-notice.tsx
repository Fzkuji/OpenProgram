"use client";

import type { ReactElement, ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { SimpleSelect } from "@/components/ui/select";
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
  saveAsUtf8: () => void;
  /** Shows a file of unknown encoding in this one, or with "" as at first. */
  readAs: (encoding: string) => void;
  /** An operation holds the document. */
  busy: boolean;
  /** Reads the file again and marks what differs; Office and PDF files have it. */
  showExternal?: () => void;
  /** For the change that was asked for: whether it is marked, and `undo` where this window can take it back. */
  change: { shown: boolean; show: () => void; keep: () => void; undo?: () => void; undoing: boolean };
}

/** The one bar that says something about the state of the file. A kind of notice without a bar fails the type check. */
export function DocumentNoticeBar({ notice, actions }: { notice: DocumentNotice; actions: DocumentNoticeActions }): ReactElement {
  const { text } = useTranslation();
  const button = (label: string, run: () => void, disabled = actions.busy) =>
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
  const saveAsUtf8 = button(text("Save as UTF-8", "保存为 UTF-8"), actions.saveAsUtf8);
  switch (notice.kind) {
    case "changed":
      return bar(changedText(text, notice.draft), notice.draft
        ? <>{button(text("Save a copy", "另存副本"), actions.saveCopy)}{draftButtons}</>
        : <>{button(text("Refresh", "刷新"), actions.refresh)}{actions.showExternal && button(text("Show what changed", "显示修改之处"), actions.showExternal)}</>);
    case "encoding":
      return bar(notice.message, <>{saveAsUtf8}{button(text("Export draft", "导出草稿"), actions.exportDraft)}{button(text("Discard draft", "丢弃草稿"), actions.discard)}</>);
    case "failed":
      return bar(notice.message, <>{button(text("Retry", "重试"), actions.retry)}{notice.draft && draftButtons}</>);
    case "unknown-encoding": {
      const names: Record<string, string> = {
        gb18030: text("Simplified Chinese (GB18030)", "简体中文 (GB18030)"), cp950: text("Traditional Chinese (Big5)", "繁体中文 (Big5)"),
        cp949: text("Korean (cp949)", "韩文 (cp949)"), cp932: text("Japanese (Shift-JIS)", "日文 (Shift-JIS)"),
        cp1252: text("Western European (cp1252)", "西欧 (cp1252)"), cp1251: text("Cyrillic (cp1251)", "西里尔文 (cp1251)"),
      };
      return bar(notice.fits.length > 0
        ? text("The encoding of this file is not known, so it is read-only here. Choose the one that shows the text correctly, then save it as UTF-8 to edit it.", "无法确定此文件的编码，因此在这里为只读。请选择能正确显示文本的编码，然后保存为 UTF-8 再编辑。")
        : text("The encoding of this file is not known, so it is read-only here. Save it as UTF-8 to edit it.", "无法确定此文件的编码，因此在这里为只读。保存为 UTF-8 后即可编辑。"),
        <>{notice.fits.length > 0 && <SimpleSelect size="sm" className="w-56" aria-label={text("Read as", "读取编码")} disabled={actions.busy}
          value={notice.readAs ?? ""} onValueChange={actions.readAs}
          options={[{ value: "", label: text("Unknown encoding", "未知编码") }, ...notice.fits.map((value) => ({ value, label: names[value] ?? value }))]} />}
        {saveAsUtf8}</>);
    }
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
