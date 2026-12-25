"use client";

/**
 * A folder on the workbench: what it holds, one level, like a Finder window
 * kept on the board. While the card is in use, a folder row opens that
 * folder in place (the arrow goes back up), a file row opens the file in a
 * tab, and any row can be dragged out onto the board as a card of its own.
 */

import { useEffect, useState } from "react";
import { ArrowUp, ChevronRight, Folder, RotateCw } from "lucide-react";
import { FileTypeIcon } from "@/components/files/file-type-icon";
import { fileResponseMatchesOwner } from "@/lib/files/files-shared";
import { writeProjectPaths } from "@/lib/files/project-path-drag";
import { useTranslation } from "@/lib/i18n";
import { useChanged } from "@/lib/net/ws/changes";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import styles from "./workbench-preview.module.css";

interface Entry { name: string; type: "file" | "dir" }
interface Listing { entries?: Entry[]; next_cursor?: string | null; watch?: string; error_code?: string | null; error?: string }

/** The same order as the Files panel's default: folders first, then by name. */
const SORT = "name:asc:folders:hidden:ignored";

export function FolderCard({ projectId, folder, live }: { projectId: string; folder: string; live: boolean }) {
  const { text } = useTranslation();
  const root = folder.replace(/\/+$/, "");
  const [at, setAt] = useState(root);
  const [reload, setReload] = useState(0);
  // The key the Worker tells when the folder's entries change; the list shown stays until the new one is here.
  const [watch, setWatch] = useState<string | null>(null);
  useChanged("files", () => setReload((n) => n + 1), watch ? [watch] : []);
  const [listing, setListing] = useState<{ path: string; entries: Entry[]; more: boolean } | { path: string; error: string } | null>(null);

  useEffect(() => {
    let current = true;
    const payload = { project_id: projectId, path: at, sort: SORT };
    void wsRequest<Listing>("project_file_tree", payload, "project_file_tree_result",
      (data) => fileResponseMatchesOwner(data as unknown as Record<string, unknown>, payload), 8000)
      .then((data) => {
        if (!current) return;
        if (data?.watch) setWatch(data.watch);
        if (!data) setListing({ path: at, error: text("No answer from the files service", "文件服务没有回应") });
        else if (data.error_code || data.error) setListing({ path: at, error: data.error_code === "NOT_FOUND" ? text("This folder is no longer there", "这个文件夹已经不在了") : data.error ?? data.error_code ?? "" });
        else setListing({ path: at, entries: data.entries ?? [], more: Boolean(data.next_cursor) });
      })
      .catch((failure: unknown) => { if (current) setListing({ path: at, error: String(failure) }); });
    return () => { current = false; };
  }, [projectId, at, reload, text]);

  const shown = listing?.path === at ? listing : null;
  const inside = at.length > root.length ? at.slice(root.length + 1).split("/") : [];
  const pathOf = (name: string) => (at ? `${at}/${name}` : name);

  return (
    <div className={styles.folder} data-live={live || undefined}>
      <div className={styles.folderBar}>
        {inside.length ? (
          <button type="button" className={styles.folderIconButton} aria-label={text("Up one folder", "返回上一层")} data-tip={text("Up one folder", "返回上一层")}
            onClick={() => setAt(at.slice(0, at.lastIndexOf("/")))}>
            <ArrowUp size={14} aria-hidden="true" />
          </button>
        ) : <Folder size={14} aria-hidden="true" className={styles.folderGlyph} />}
        <span className={styles.folderCrumbs}>
          {[root.split("/").pop() || text("Project", "项目"), ...inside].map((part, index) => (
            <span key={index} className="inline-flex min-w-0 items-center gap-0.5">
              {index > 0 && <ChevronRight size={12} aria-hidden="true" />}
              <span className="truncate">{part}</span>
            </span>
          ))}
        </span>
        {shown && "entries" in shown && <span className={styles.muted}>{text(`${shown.entries.length}${shown.more ? "+" : ""} items`, `${shown.entries.length}${shown.more ? "+" : ""} 项`)}</span>}
        <button type="button" className={styles.folderIconButton} aria-label={text("Refresh", "刷新")} data-tip={text("Refresh", "刷新")}
          onClick={() => setReload((n) => n + 1)}>
          <RotateCw size={14} aria-hidden="true" />
        </button>
      </div>
      <div className="flex min-h-0 flex-1 flex-col overflow-auto p-1" role="list">
        {!shown && <span className={styles.folderNote}>{text("Loading…", "正在读取…")}</span>}
        {shown && "error" in shown && <span className={styles.folderNote} role="alert">{shown.error}</span>}
        {shown && "entries" in shown && !shown.entries.length && <span className={styles.folderNote}>{text("Empty folder", "空文件夹")}</span>}
        {shown && "entries" in shown && shown.entries.map((entry) => {
          const path = pathOf(entry.name);
          return (
            <button key={entry.name} type="button" role="listitem" className={styles.folderRow} draggable={live} tabIndex={live ? 0 : -1}
              data-tip={live ? (entry.type === "dir" ? text("Open · drag onto the board", "打开 · 可拖到工作台上") : text("Open in a tab · drag onto the board", "在标签页打开 · 可拖到工作台上")) : undefined}
              onClick={() => { if (!live) return; if (entry.type === "dir") setAt(path); else useCenterTabs.getState().openFileTab(projectId, path, { beside: true }); }}
              onDragStart={(event) => {
                writeProjectPaths(event.dataTransfer, { projectId, items: [{ path, type: entry.type }] });
                event.dataTransfer.setData("text/plain", path);
                event.dataTransfer.effectAllowed = "copy";
              }}>
              {entry.type === "dir" ? <Folder size={16} aria-hidden="true" className={styles.folderGlyph} /> : <FileTypeIcon name={entry.name} size={16} />}
              <span className="truncate">{entry.name}</span>
            </button>
          );
        })}
        {shown && "entries" in shown && shown.more && <span className={styles.folderNote}>{text("More in the Files panel", "还有更多，在文件面板里看")}</span>}
      </div>
    </div>
  );
}
