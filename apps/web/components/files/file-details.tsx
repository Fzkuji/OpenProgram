"use client";

import { useEffect, useRef, useState } from "react";
import { Copy, X } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { useEffectEvent } from "@/lib/hooks/use-effect-event";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { HoverTip } from "@/components/ui/tooltip";
import { Button } from "@/components/ui/button";
import { copyText } from "./explorer/explorer-header";
import { fileManagementQuery, formatFileBytes, useFolderSize } from "./file-management";
import styles from "./files-panel.module.css";

interface FileInfo {
  type: string;
  name: string;
  absolute_path: string;
  size: number | null;
  mtime: number;
  created_at: number | null;
  permissions: string;
  link_target?: string;
  link_status?: string;
  error?: string;
}

/** Details already read, so the panel opened again shows them at once. */
const detailsRead = new Map<string, FileInfo>();

export function FileDetails({ projectId, path, onClose, inline = false }: { projectId: string; path: string; onClose: () => void; inline?: boolean }) {
  const { text } = useTranslation();
  const detailsKey = `${projectId}\n${path}`;
  const [info, setInfo] = useState<FileInfo | null>(() => detailsRead.get(detailsKey) ?? null);
  // A read that fails is asked again, quietly, with backoff.
  const [attempt, setAttempt] = useState(0);
  const origin = useRef<HTMLElement | null>(typeof document === "undefined" ? null : document.activeElement as HTMLElement);
  const panel = useRef<HTMLElement>(null);
  const closeDetails = useEffectEvent(onClose);
  useEffect(() => {
    if (!inline) return;
    panel.current?.focus();
    const close = (event: KeyboardEvent) => { if (event.key === "Escape") closeDetails(); };
    const element = panel.current;
    const returnFocus = origin.current;
    element?.addEventListener("keydown", close);
    return () => { element?.removeEventListener("keydown", close); if (returnFocus?.isConnected) returnFocus.focus(); };
  }, [inline]);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    void fileManagementQuery<FileInfo>("project_file_info", projectId, path, {}, controller.signal).then(value => {
      if (controller.signal.aborted) return;
      if (!value || value.error) {
        console.warn("file details read failed; reading again", { path, error: value?.error });
        timer = setTimeout(() => setAttempt(n => n + 1), Math.min(30_000, 1000 * 2 ** attempt));
        return;
      }
      detailsRead.set(detailsKey, value);
      setInfo(value);
    });
    return () => { controller.abort(); clearTimeout(timer); };
  }, [projectId, path, attempt, detailsKey]);
  const folder = useFolderSize(projectId, path, info?.type === "dir", true);
  const field = (label: string, value: string) => <div><dt>{label}</dt><dd>{value}</dd></div>;
  const date = (value: number | null) => dateText(text, value, "exact") || text("Unavailable", "不可用");
  const content = <>
    <h3>{info?.name ?? path}</h3>
    {!info ? null : <>
      <dl>{field(text("Type", "类型"), info.type)}{info.type === "symlink" ? field(text("Link", "符号链接"), info.link_target ?? info.link_status ?? text("Unavailable", "不可用")) : null}{field(text("Relative path", "相对路径"), path || ".")}{field(text("Path", "路径"), info.absolute_path)}{field(text("Modified", "修改时间"), date(info.mtime))}{field(text("Created", "创建时间"), date(info.created_at))}{field(text("Permissions", "权限"), info.permissions)}
      {info.type !== "dir" ? field(text("Size", "大小"), `${formatFileBytes(info.size ?? 0)} (${info.size ?? 0} B)`) : field(text("Folder size", "文件夹大小"), folder.value.bytes == null ? text("Not calculated", "未计算") : `${folder.value.complete ? "≈ " : "≥ "}${formatFileBytes(folder.value.bytes)}`)}</dl>
      {info.type === "dir" ? <div className={styles.folderSizeDetails} aria-live="polite"><p>{({ unknown: text("Waiting to calculate", "等待计算"), scanning: text("Calculating…", "正在计算…"), complete: text("Complete scan", "完整统计"), cached: folder.value.complete ? text("Cached result · may be outdated", "缓存结果 · 可能已过期") : text("Cached partial result · incomplete", "缓存的部分统计 · 尚未完成"), partial: text("Partial scan · continue to count the remaining entries", "部分统计 · 可继续扫描剩余条目"), incomplete: text("Incomplete · some entries were skipped", "统计不完整 · 部分条目已跳过"), cancelled: text("Cancelled · partial result", "已取消 · 部分统计"), error: undefined } as Record<string, string | undefined>)[folder.value.state]}</p>
        {folder.value.entries != null ? <p>{text("Entries scanned", "已扫描条目")}: {folder.value.entries} · {text("Skipped", "跳过")}: {folder.value.skipped ?? 0}</p> : null}
        {folder.value.updated_at ? <p>{date(folder.value.updated_at)}</p> : null}
        <small>{text("Sums file bytes, including hidden files. Does not follow symbolic links; restricted directories and unreadable entries are skipped. This is not disk usage.", "累计文件字节数，包含隐藏文件。不跟随符号链接；受限目录和不可读条目会跳过。这不是磁盘占用量。")}</small>
        <div className="mt-[8px] flex flex-wrap gap-[6px]"><Button variant="elevated" size="xs" onClick={() => folder.start(true)} disabled={folder.value.state === "scanning"}>{text("Recalculate", "重新计算")}</Button>{folder.value.token ? <><Button variant="elevated" size="xs" onClick={() => folder.start()}>{text("Continue", "继续统计")}</Button><Button variant="elevated" size="xs" onClick={folder.cancel}>{text("Cancel", "取消统计")}</Button></> : null}</div>
      </div> : null}
      <div className="mt-[8px] flex flex-wrap gap-[6px]"><Button variant="elevated" size="xs" onClick={() => void copyText(info.absolute_path)}><Copy size={14} />{text("Copy path", "复制路径")}</Button><Button variant="elevated" size="xs" onClick={() => void copyText(path)}>{text("Copy relative path", "复制相对路径")}</Button></div>
    </>}
  </>;
  if (inline) return <aside ref={panel} tabIndex={-1} className={styles.fileDetailsInline} aria-label={text("File details", "文件详情")}><div className={styles.fileDetailHeading}><h2>{text("File details", "文件详情")}</h2><HoverTip label={text("Close", "关闭")}><Button type="button" variant="ghost" size="icon-sm" onClick={onClose} aria-label={text("Close", "关闭")}><X size={16} /></Button></HoverTip></div>{content}</aside>;
  return <Dialog open onOpenChange={open => { if (!open) onClose(); }}><DialogContent className={styles.fileDetails} onCloseAutoFocus={event => { event.preventDefault(); if (origin.current?.isConnected) origin.current.focus(); }}><DialogTitle>{text("File details", "文件详情")}</DialogTitle><DialogDescription className="sr-only">{text("Metadata and folder size", "元数据与文件夹大小")}</DialogDescription>{content}</DialogContent></Dialog>;
}
