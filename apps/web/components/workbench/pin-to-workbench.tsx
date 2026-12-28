"use client";

import { useCallback, useState } from "react";
import { LayoutDashboard, Plus } from "lucide-react";
import {
  ContextMenuItem,
  ContextMenuSeparator,
  ContextMenuSub,
  ContextMenuSubContent,
  ContextMenuSubTrigger,
} from "@/components/ui/context-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { itemCls, MENU_NOTE } from "@/components/ui/menu/menu-styles";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Button } from "@/components/ui/button";
import { useCurrentProject } from "@/lib/files/files-shared";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { listProjectWorkbenches, pinToWorkbench, type PinWorkbenchPayload } from "@/lib/workbench/workbench-actions";
import type { ProjectWorkbench } from "@/lib/workbench/workbench-thumbnail";
import { cn } from "@/lib/utils";
import { copiedParts } from "@/lib/chat/clipboard/copied-message";

/** Execute a pin request and show a toast with an Open action. */
export async function runPinToWorkbench(
  projectId: string,
  payload: PinWorkbenchPayload,
  text: (en: string, zh: string) => string,
): Promise<boolean> {
  try {
    const result = await pinToWorkbench(projectId, payload);
    const label = result.path.split("/").pop()?.replace(/\.canvas$/i, "") || result.path;
    showToast(
      result.created
        ? text(`Created "${label}" and pinned card`, `已创建「${label}」并放到工作台`)
        : text(`Pinned to "${label}"`, `已放到「${label}」`),
      {
        action: {
          label: text("Open", "打开"),
          run: () => useCenterTabs.getState().openFileTab(projectId, result.path),
        },
      },
    );
    return true;
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    showToast(
      text(`Could not pin to workbench: ${reason}`, `无法放到工作台：${reason}`),
      { tone: "error" },
    );
    return false;
  }
}

/** Right-click submenu items for pinning a project file onto a workbench. */
export function PinToWorkbenchMenuItems({ projectId, filePath }: { projectId: string; filePath: string }) {
  const { text } = useTranslation();
  const [items, setItems] = useState<ProjectWorkbench[] | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(() => {
    if (loading || items !== null) return;
    setLoading(true);
    void listProjectWorkbenches(projectId)
      .then((res) => setItems(res.items))
      .catch(() => setItems([]))
      .finally(() => setLoading(false));
  }, [projectId, loading, items]);

  return (
    <ContextMenuSub onOpenChange={(open) => { if (open) load(); }}>
      <ContextMenuSubTrigger>
        <MenuRow glyph="pin" label={text("Pin to workbench", "放到工作台")} />
      </ContextMenuSubTrigger>
      <ContextMenuSubContent className="min-w-[200px]">
        {loading && <span className={MENU_NOTE}>{text("Loading workbenches…", "正在加载工作台…")}</span>}
        {items?.map((wb) => (
          <ContextMenuItem
            key={wb.path}
            onSelect={() => void runPinToWorkbench(projectId, { kind: "file", file: filePath, workbench_path: wb.path }, text)}
          >
            <MenuRow glyph="widget-2" label={wb.name} />
          </ContextMenuItem>
        ))}
        {items && items.length > 0 && <ContextMenuSeparator />}
        <ContextMenuItem
          onSelect={() => void runPinToWorkbench(projectId, { kind: "file", file: filePath, create_new: true }, text)}
        >
          <MenuRow glyph="add-square" label={text("New workbench", "新建工作台")} />
        </ContextMenuItem>
      </ContextMenuSubContent>
    </ContextMenuSub>
  );
}

/** Hover-action button for pinning an assistant reply as a text card on a workbench. */
export function PinReplyToWorkbenchButton({
  sessionId,
  content,
  className,
}: {
  sessionId: string;
  content: string;
  className?: string;
}) {
  const { text } = useTranslation();
  const project = useCurrentProject({ sessionId, chatKey: null });
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<ProjectWorkbench[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);

  if (!project?.id) return null;
  const noteText = copiedParts(content).text.trim();
  if (!noteText) return null;

  const onOpenChange = (next: boolean) => {
    setOpen(next);
    if (next) {
      setLoading(true);
      void listProjectWorkbenches(project.id)
        .then((res) => setItems(res.items))
        .catch(() => setItems([]))
        .finally(() => setLoading(false));
    }
  };

  const pin = async (opts: { workbench_path?: string; create_new?: boolean }) => {
    if (busy) return;
    setBusy(true);
    try {
      await runPinToWorkbench(project.id, { kind: "text", text: noteText, ...opts }, text);
      setOpen(false);
    } finally {
      setBusy(false);
    }
  };

  if (!open) {
    return (
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        className={cn("message-action-btn", className)}
        aria-label={text("Pin to workbench", "放到工作台")}
        title={text("Pin to workbench", "放到工作台")}
        disabled={busy}
        onClick={() => onOpenChange(true)}
      >
        <LayoutDashboard className="size-4" aria-hidden="true" />
      </Button>
    );
  }

  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          className={cn("message-action-btn", className)}
          aria-label={text("Pin to workbench", "放到工作台")}
          title={text("Pin to workbench", "放到工作台")}
          disabled={busy}
        >
          <LayoutDashboard className="size-4" aria-hidden="true" />
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" sideOffset={6} className="flex w-56 flex-col gap-0.5 rounded-xl p-1">
        {loading && (
          <span className={MENU_NOTE}>{text("Loading workbenches…", "正在加载工作台…")}</span>
        )}
        {!loading && items?.map((wb) => (
          <button
            key={wb.path}
            type="button"
            disabled={busy}
            className={cn(itemCls(false), "w-full justify-start gap-2 text-left")}
            onClick={() => void pin({ workbench_path: wb.path })}
          >
            <LayoutDashboard size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
            <span className="min-w-0 flex-1 truncate">{wb.name}</span>
          </button>
        ))}
        {!loading && items && items.length === 0 && (
          <span className={MENU_NOTE}>{text("No workbenches yet", "暂无工作台")}</span>
        )}
        <button
          type="button"
          disabled={busy}
          className={cn(itemCls(false), "w-full justify-start gap-2 text-left")}
          onClick={() => void pin({ create_new: true })}
        >
          <Plus size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
          <span className="min-w-0 flex-1 truncate">{text("New workbench", "新建工作台")}</span>
        </button>
      </PopoverContent>
    </Popover>
  );
}
