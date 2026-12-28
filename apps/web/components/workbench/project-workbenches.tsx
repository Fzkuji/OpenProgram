"use client";

import { useCallback, useEffect, useState } from "react";
import { LayoutDashboard, MoreHorizontal, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { ManageEmptyState } from "@/components/ui/manage-page";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { useTranslation } from "@/lib/i18n";
import { agoText } from "@/lib/i18n/format";
import { showToast } from "@/lib/format-utils/toast";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { createWorkbenchFile } from "@/lib/workbench/create-workbench";
import {
  deleteWorkbenchFile,
  duplicateWorkbenchFile,
  listProjectWorkbenches,
  renameWorkbenchFile,
  WORKBENCH_LIST_CHANGED_EVENT,
} from "@/lib/workbench/workbench-actions";
import { thumbnailRects, type ProjectWorkbench } from "@/lib/workbench/workbench-thumbnail";
import { WORKBENCH_FOLDER, workbenchFileName } from "@/lib/chat/resources/pinned-resources";
import styles from "./project-workbenches.module.css";

const THUMB_W = 280;
const THUMB_H = 168;
const TONES: Record<string, string> = { "1": "red", "2": "orange", "3": "yellow", "4": "green", "5": "cyan", "6": "purple" };

type Listing = { owner: string; items: ProjectWorkbench[]; truncated: boolean; failed: boolean };

/** History's Workbenches tab: every .canvas in the project, newest first,
 *  each drawn as a thumbnail of its cards. A click opens it; the corner
 *  menu offers open, rename, duplicate, and move-to-trash delete. */
export function ProjectWorkbenches({ projectId, query = "" }: { projectId: string; query?: string }) {
  const { text } = useTranslation();
  const [listing, setListing] = useState<Listing | null>(null);
  const [renaming, setRenaming] = useState<ProjectWorkbench | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [renameError, setRenameError] = useState<string | null>(null);
  const [renameBusy, setRenameBusy] = useState(false);
  const [deleting, setDeleting] = useState<ProjectWorkbench | null>(null);
  const [busyPath, setBusyPath] = useState<string | null>(null);

  const load = useCallback(() => {
    let live = true;
    void listProjectWorkbenches(projectId)
      .then((body) => {
        if (live) setListing({ owner: projectId, items: body.items, truncated: body.truncated, failed: false });
      })
      .catch(() => { if (live) setListing({ owner: projectId, items: [], truncated: false, failed: true }); });
    return () => { live = false; };
  }, [projectId]);

  useEffect(() => {
    const stop = load();
    const again = () => { if (document.visibilityState === "visible") load(); };
    const onChanged = (event: Event) => {
      const changedProject = (event as CustomEvent<string>).detail;
      if (!changedProject || changedProject === projectId) load();
    };
    window.addEventListener("focus", again);
    window.addEventListener(WORKBENCH_LIST_CHANGED_EVENT, onChanged);
    return () => {
      stop();
      window.removeEventListener("focus", again);
      window.removeEventListener(WORKBENCH_LIST_CHANGED_EVENT, onChanged);
    };
  }, [load, projectId]);

  const shown = listing?.owner === projectId ? listing : null;
  const term = query.trim().toLowerCase();
  const items = (shown?.items ?? []).filter((item) => !term || item.path.toLowerCase().includes(term));
  const open = (path: string) => useCenterTabs.getState().openFileTab(projectId, path);
  const created = (path: string) => { open(path); load(); };

  const startRename = (item: ProjectWorkbench) => {
    setRenaming(item);
    setRenameValue(item.name);
    setRenameError(null);
  };

  const submitRename = async () => {
    if (!renaming || renameBusy) return;
    const trimmed = renameValue.trim();
    if (!trimmed) {
      setRenameError(text("Enter a workbench name.", "请输入工作台名称。"));
      return;
    }
    setRenameBusy(true);
    setRenameError(null);
    try {
      const result = await renameWorkbenchFile(projectId, renaming.path, trimmed);
      const tabs = useCenterTabs.getState();
      for (const tab of tabs.tabs) {
        if (tab.kind === "file" && tab.projectId === projectId && tab.path === renaming.path) {
          tabs.retargetFileTab(tab.id, projectId, result.path);
        }
      }
      setRenaming(null);
      load();
      showToast(text(`Renamed to "${result.name}"`, `已重命名为「${result.name}」`));
    } catch (error) {
      setRenameError(error instanceof Error ? error.message : String(error));
    } finally {
      setRenameBusy(false);
    }
  };

  const duplicate = async (item: ProjectWorkbench) => {
    if (busyPath) return;
    setBusyPath(item.path);
    try {
      const result = await duplicateWorkbenchFile(projectId, item.path);
      load();
      showToast(text(`Created copy "${result.name}"`, `已创建副本「${result.name}」`), {
        action: { label: text("Open", "打开"), run: () => open(result.path) },
      });
    } catch (error) {
      showToast(
        error instanceof Error ? error.message : text("Could not duplicate workbench.", "未能创建工作台副本。"),
        { tone: "error" },
      );
    } finally {
      setBusyPath(null);
    }
  };

  const confirmDelete = async () => {
    if (!deleting) return;
    const target = deleting;
    setDeleting(null);
    setBusyPath(target.path);
    try {
      await deleteWorkbenchFile(projectId, target.path);
      const tabs = useCenterTabs.getState();
      for (const tab of tabs.tabs) {
        if (tab.kind === "file" && tab.projectId === projectId && tab.path === target.path) {
          tabs.closeTab(tab.id);
        }
      }
      load();
      showToast(text(`Moved "${target.name}" to Trash`, `已将「${target.name}」移到废纸篓`));
    } catch (error) {
      showToast(
        error instanceof Error ? error.message : text("Could not delete workbench.", "未能删除工作台。"),
        { tone: "error" },
      );
    } finally {
      setBusyPath(null);
    }
  };

  const renameFolder = renaming?.path.includes("/") ? `${renaming.path.slice(0, renaming.path.lastIndexOf("/"))}/` : "";

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-5 overflow-y-auto px-6 pt-5 pb-8 max-[760px]:px-4">
      {shown && shown.items.length > 0 && (
        <div className="flex items-center justify-between gap-3">
          <p className={styles.summary}>
            {text(`${shown.items.length} workbench${shown.items.length === 1 ? "" : "es"}`, `${shown.items.length} 个工作台`)}
            {shown.truncated && <span>{text(" · the folder is large, some may be missing", " · 项目很大，可能没列全")}</span>}
          </p>
          <NewWorkbench projectId={projectId} onCreated={created} />
        </div>
      )}
      {!shown && (
        <DelayedLoading loading rows={4} className="max-w-2xl py-4" />
      )}
      {shown && shown.items.length === 0 && (
        <ManageEmptyState
          icon={<LayoutDashboard size={24} aria-hidden="true" />}
          title={shown.failed
            ? text("Workbenches could not be listed", "没能列出工作台")
            : shown.truncated
              ? text("The project is too large to look through in full", "项目太大，没能全部找一遍")
              : text("No workbenches in this project yet", "这个项目还没有工作台")}
          description={text(
            "A workbench is an open board: put images, PDFs, webpages, tables, videos, 3D models and notes on it, move them and resize them.",
            "工作台是一块开放的台面：图片、PDF、网页、表格、视频、3D 模型、便签都能放上去，随意拖动、缩放。",
          )}
          action={(
            <div className="flex flex-wrap items-center justify-center gap-2">
              {shown.failed && (
                <Button type="button" variant="elevated" size="sm" onClick={() => load()}>
                  {text("Retry", "重试")}
                </Button>
              )}
              <NewWorkbench projectId={projectId} onCreated={created} prominent />
            </div>
          )}
        />
      )}
      {shown && shown.items.length > 0 && items.length === 0 && (
        <ManageEmptyState
          compact
          dense
          title={text("No workbench matches the search.", "没有匹配的工作台。")}
          description={text("Try another workbench name or path.", "换一个工作台名称或路径试试。")}
        />
      )}
      {shown && items.length > 0 && (
        <div className="grid grid-cols-[repeat(auto-fill,minmax(220px,1fr))] gap-4">
          {items.map((item) => (
            <div key={item.path} className="group relative">
              <button type="button" className={`${styles.card} w-full`} onClick={() => open(item.path)}>
                <Thumbnail item={item} />
                <span className={`${styles.cardText} flex min-w-0 flex-col gap-0.5 px-3 pt-2.5 pb-3`}>
                  <strong>{item.name}</strong>
                  <small>
                    {[item.path.includes("/") ? item.path.slice(0, item.path.lastIndexOf("/")) : text("Project root", "项目根目录"),
                      text(`${item.cards} card${item.cards === 1 ? "" : "s"}`, `${item.cards} 张卡片`),
                      agoText(text, item.mtime)].join(" · ")}
                  </small>
                </span>
              </button>
              <div className="absolute top-2 right-2 opacity-0 transition-opacity group-hover:opacity-100 group-focus-within:opacity-100 has-[[data-state=open]]:opacity-100">
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      type="button"
                      variant="elevated"
                      size="icon-xs"
                      disabled={busyPath === item.path}
                      aria-label={text(`Actions for ${item.name}`, `${item.name} 的操作`)}
                      onClick={(event) => event.stopPropagation()}
                    >
                      <MoreHorizontal className="size-3.5" aria-hidden="true" />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end" className="min-w-[168px]">
                    <DropdownMenuItem onSelect={() => open(item.path)}>
                      <MenuRow glyph="eye" label={text("Open", "打开")} />
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => startRename(item)}>
                      <MenuRow glyph="pen" label={text("Rename…", "重命名…")} />
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => void duplicate(item)}>
                      <MenuRow glyph="copy" label={text("Duplicate", "创建副本")} />
                    </DropdownMenuItem>
                    <DropdownMenuSeparator />
                    <DropdownMenuItem onSelect={() => setDeleting(item)}>
                      <MenuRow glyph="trash-bin-trash" label={text("Move to Trash…", "移到废纸篓…")} danger />
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              </div>
            </div>
          ))}
        </div>
      )}

      <Dialog open={Boolean(renaming)} onOpenChange={(next) => { if (!next && !renameBusy) setRenaming(null); }}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{text("Rename workbench", "重命名工作台")}</DialogTitle>
            <DialogDescription>
              {text("Choose a new name for this .canvas workbench file.", "为这个 .canvas 工作台文件输入新名称。")}
            </DialogDescription>
          </DialogHeader>
          <form className="flex flex-col gap-2" onSubmit={(event) => { event.preventDefault(); void submitRename(); }}>
            <Input
              autoFocus
              aria-label={text("Workbench name", "工作台名称")}
              value={renameValue}
              disabled={renameBusy}
              onChange={(event) => { setRenameValue(event.target.value); setRenameError(null); }}
              onFocus={(event) => event.currentTarget.select()}
            />
            <p className={styles.formHint}>
              {text(`Saved as ${renameFolder}${workbenchFileName(renameValue)}`, `保存为 ${renameFolder}${workbenchFileName(renameValue)}`)}
            </p>
            {renameError && <p role="alert" className={styles.formError}>{renameError}</p>}
            <DialogFooter className="pt-2">
              <Button type="button" variant="elevated" size="sm" disabled={renameBusy} onClick={() => setRenaming(null)}>
                {text("Cancel", "取消")}
              </Button>
              <Button type="submit" size="sm" disabled={renameBusy}>
                {text("Rename", "重命名")}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <ConfirmDialog
        open={Boolean(deleting)}
        title={deleting ? text(`Move "${deleting.name}" to Trash?`, `将「${deleting.name}」移到废纸篓？`) : ""}
        description={deleting
          ? text(
            `${deleting.path} will be moved to OpenProgram Trash so you can restore it later.`,
            `${deleting.path} 会移到 OpenProgram 废纸篓，之后可以恢复。`,
          )
          : undefined}
        confirmLabel={text("Move to Trash", "移到废纸篓")}
        destructive
        onConfirm={() => void confirmDelete()}
        onCancel={() => setDeleting(null)}
      />
    </div>
  );
}

function Thumbnail({ item }: { item: ProjectWorkbench }) {
  const rects = thumbnailRects(item.layout, THUMB_W, THUMB_H, 14);
  return (
    <span className={styles.thumb}>
      <svg className="absolute inset-0 size-full" viewBox={`0 0 ${THUMB_W} ${THUMB_H}`} preserveAspectRatio="xMidYMid meet" aria-hidden="true">
        {rects.map((rect, index) => (
          <rect key={index} x={rect.x} y={rect.y} width={rect.w} height={rect.h} rx={rect.type === "group" ? 6 : 3}
            className={styles[`r_${rect.type}`] ?? styles.r_file} data-tone={rect.color ? TONES[rect.color] : undefined} />
        ))}
      </svg>
      {!rects.length && <span className={styles.thumbEmpty}><LayoutDashboard size={20} aria-hidden="true" /></span>}
    </span>
  );
}

/** A name, then the file: workbenches/<name>.canvas in the project. */
export function NewWorkbench({ projectId, onCreated, prominent = false }: { projectId: string; onCreated: (path: string) => void; prominent?: boolean }) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const create = async () => {
    setBusy(true);
    setFailure(null);
    try {
      const path = await createWorkbenchFile(projectId, name);
      setOpen(false);
      onCreated(path);
    } catch (error) {
      setFailure(error instanceof Error ? error.message : String(error));
    } finally { setBusy(false); }
  };
  return (
    <Popover open={open} onOpenChange={(next) => { setOpen(next); if (next) { setName(text("Workbench", "工作台")); setFailure(null); } }}>
      <PopoverTrigger asChild>
        <Button type="button" variant={prominent ? "default" : "elevated"} size="sm">
          <Plus aria-hidden="true" />{text("New workbench", "新建工作台")}
        </Button>
      </PopoverTrigger>
      <PopoverContent align={prominent ? "center" : "end"} className="w-80 p-3">
        <form className="flex flex-col gap-2" onSubmit={(event) => { event.preventDefault(); if (!busy) void create(); }}>
          <label className={styles.formLabel} htmlFor="new-workbench-name">{text("Name", "名称")}</label>
          <div className="flex items-center gap-2">
            <Input
              id="new-workbench-name"
              autoFocus
              className="h-(--ui-button-h-sm) min-w-0 flex-1 text-fs-sm"
              value={name}
              disabled={busy}
              onChange={(event) => setName(event.target.value)}
              onFocus={(event) => event.currentTarget.select()}
            />
            <Button type="submit" size="sm" disabled={busy}>{text("Create", "新建")}</Button>
          </div>
          <p className={styles.formHint}>{text(`Saved as ${WORKBENCH_FOLDER}/${workbenchFileName(name)}`, `保存为 ${WORKBENCH_FOLDER}/${workbenchFileName(name)}`)}</p>
          {failure && <p role="alert" className={styles.formError}>{failure}</p>}
        </form>
      </PopoverContent>
    </Popover>
  );
}
