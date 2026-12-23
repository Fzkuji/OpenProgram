"use client";

import { useCallback, useEffect, useState } from "react";
import { LayoutDashboard, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Input } from "@/components/ui/input";
import { ManageEmptyState } from "@/components/ui/manage-page";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { formatRelativeTime } from "@/lib/format-utils/format";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { createWorkbenchFile } from "@/lib/workbench/create-workbench";
import { thumbnailRects, type ProjectWorkbench } from "@/lib/workbench/workbench-thumbnail";
import { WORKBENCH_FOLDER, workbenchFileName } from "@/lib/chat/resources/pinned-resources";
import styles from "./project-workbenches.module.css";

const THUMB_W = 280;
const THUMB_H = 168;
const TONES: Record<string, string> = { "1": "red", "2": "orange", "3": "yellow", "4": "green", "5": "cyan", "6": "purple" };

type Listing = { owner: string; items: ProjectWorkbench[]; truncated: boolean; failed: boolean };

/** History's Workbenches tab: every .canvas in the project, newest first,
 *  each drawn as a thumbnail of its cards. A click opens it. */
export function ProjectWorkbenches({ projectId, query = "" }: { projectId: string; query?: string }) {
  const { text, locale } = useTranslation();
  const [listing, setListing] = useState<Listing | null>(null);
  const load = useCallback(() => {
    let live = true;
    void jsonFetch(`/api/projects/${encodeURIComponent(projectId)}/workbenches`, { cache: "no-store" })
      .then((data) => {
        const body = data as { items?: ProjectWorkbench[]; truncated?: boolean };
        if (live) setListing({ owner: projectId, items: Array.isArray(body.items) ? body.items : [], truncated: Boolean(body.truncated), failed: false });
      })
      .catch(() => { if (live) setListing({ owner: projectId, items: [], truncated: false, failed: true }); });
    return () => { live = false; };
  }, [projectId]);
  useEffect(() => {
    const stop = load();
    const again = () => { if (document.visibilityState === "visible") load(); };
    window.addEventListener("focus", again);
    return () => { stop(); window.removeEventListener("focus", again); };
  }, [load]);

  const shown = listing?.owner === projectId ? listing : null;
  const term = query.trim().toLowerCase();
  const items = (shown?.items ?? []).filter((item) => !term || item.path.toLowerCase().includes(term));
  const open = (path: string) => useCenterTabs.getState().openFileTab(projectId, path);
  const created = (path: string) => { open(path); load(); };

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
            <button key={item.path} type="button" className={styles.card} onClick={() => open(item.path)}>
              <Thumbnail item={item} />
              <span className={`${styles.cardText} flex min-w-0 flex-col gap-0.5 px-3 pt-2.5 pb-3`}>
                <strong>{item.name}</strong>
                <small>
                  {[item.path.includes("/") ? item.path.slice(0, item.path.lastIndexOf("/")) : text("Project root", "项目根目录"),
                    text(`${item.cards} card${item.cards === 1 ? "" : "s"}`, `${item.cards} 张卡片`),
                    formatRelativeTime(item.mtime, locale === "zh" ? "zh" : "en")].join(" · ")}
                </small>
              </span>
            </button>
          ))}
        </div>
      )}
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
