"use client";

/**
 * "Open in <editor>", the same wherever a file or a folder of this computer
 * is shown: rows for a right-click menu, a row for a dropdown menu, a toolbar
 * button and a folder's own menu. The editor used last is the one offered;
 * another installed one is a submenu away and is used from then on. Nothing
 * is drawn where there is no editor (a browser, a worker on another machine).
 */
import { useEffect, type ReactElement } from "react";
import { ChevronDown, SquareCode } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuSub,
  ContextMenuSubContent,
  ContextMenuSubTrigger,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, itemCls } from "@/components/ui/menu/menu-styles";
import { HoverTip } from "@/components/ui/tooltip";
import type { CodeEditor } from "@/lib/desktop/bridge/bridge-api";
import { openInCodeEditor, refreshCodeEditors, useCodeEditors } from "@/lib/files/code-editors";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/** What to open: an absolute path of this computer, or how to get it when it
 *  is asked for (null where the file has none). */
export interface EditorTarget {
  path: string | (() => Promise<string | null>);
  line?: number | (() => number | undefined);
  /** A folder is offered only to the editors that open folders. */
  folder?: boolean;
}

/** The editor that opens the target, the others that could, and the action. */
export function useOpenInEditor({ path, line, folder = false }: EditorTarget) {
  const { text } = useTranslation();
  const known = useCodeEditors();
  const editors = folder ? known.editors.filter((editor) => editor.folders) : known.editors;
  const current: CodeEditor | undefined = editors.find((editor) => editor.id === known.current) ?? editors[0];
  const open = async (editor?: string, atLine?: number) => {
    // Read before the path, which may wait for a save.
    const at = atLine ?? (typeof line === "function" ? line() : line);
    const target = typeof path === "string" ? path : await path().catch(() => null);
    if (target && await openInCodeEditor(target, { ...(editor ? { editor } : {}), ...(at ? { line: at } : {}) })) return;
    showToast(text("Couldn't open this in the editor.", "无法在编辑器中打开。"), { tone: "error" });
  };
  return { editors, current, open, label: current ? text(`Open in ${current.name}`, `在 ${current.name} 中打开`) : "" };
}

function useFreshEditors() {
  useEffect(() => { void refreshCodeEditors(); }, []);
}

/** The rows of a right-click menu. */
export function EditorContextItems(target: EditorTarget) {
  const { text } = useTranslation();
  const { editors, current, open, label } = useOpenInEditor(target);
  // Mounted when the menu opens.
  useFreshEditors();
  if (!current) return null;
  return (
    <>
      <ContextMenuItem onSelect={() => void open()}><MenuRow glyph="code-square" label={label} /></ContextMenuItem>
      {editors.length > 1 ? (
        <ContextMenuSub>
          <ContextMenuSubTrigger><MenuRow glyph="code-square" label={text("Open in another editor", "用其他编辑器打开")} /></ContextMenuSubTrigger>
          <ContextMenuSubContent className="min-w-[160px]">
            {editors.map((editor) => (
              <ContextMenuItem key={editor.id} onSelect={() => void open(editor.id)}>
                <MenuRow label={editor.name} checked={editor.id === current.id} />
              </ContextMenuItem>
            ))}
          </ContextMenuSubContent>
        </ContextMenuSub>
      ) : null}
    </>
  );
}

/** One row of a dropdown menu. */
export function EditorDropdownItem(target: EditorTarget) {
  const { current, open, label } = useOpenInEditor(target);
  useFreshEditors();
  if (!current) return null;
  return (
    <DropdownMenuItem className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={() => void open()}>
      <MenuRow glyph="code-square" label={label} />
    </DropdownMenuItem>
  );
}

/** A toolbar's icon button, with the other editors in a menu beside it. */
export function OpenInEditorButton({ disabled, ...target }: EditorTarget & { disabled?: boolean }) {
  const { text } = useTranslation();
  const { editors, current, open, label } = useOpenInEditor(target);
  if (!current) return null;
  // Pressing a button leaves the text selection, which names the line, as it is.
  const keepSelection = (event: React.MouseEvent) => event.preventDefault();
  return (
    <span className="inline-flex shrink-0 items-center">
      <HoverTip label={label}>
        <Button type="button" variant="ghost" size="icon-sm" disabled={disabled} aria-label={label}
          onMouseDown={keepSelection} onClick={() => void open()}>
          <SquareCode aria-hidden="true" />
        </Button>
      </HoverTip>
      {editors.length > 1 ? (
        <DropdownMenu onOpenChange={(shown) => { if (shown) void refreshCodeEditors(); }}>
          <DropdownMenuTrigger asChild>
            <Button type="button" variant="ghost" size="icon-sm" className="w-4" disabled={disabled} onMouseDown={keepSelection}
              aria-label={text("Open in another editor", "用其他编辑器打开")}>
              <ChevronDown aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className={cn(MENU_PANEL, "min-w-[160px]")}>
            {editors.map((editor) => (
              <DropdownMenuItem key={editor.id} className={cn(itemCls(false), MENU_ITEM_STATES)} onSelect={() => void open(editor.id)}>
                <MenuRow label={text(`Open in ${editor.name}`, `在 ${editor.name} 中打开`)} checked={editor.id === current.id} />
              </DropdownMenuItem>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      ) : null}
    </span>
  );
}

/** A folder's own element with "Open in <editor>" on right-click. The menu is
 *  absent where the folder is not on this computer (`path` null). */
export function FolderEditorMenu({ path, children }: { path: string | null | undefined; children: ReactElement }) {
  const { editors } = useCodeEditors();
  if (!editors.some((editor) => editor.folders)) return children;
  const offered = Boolean(path);
  return (
    <ContextMenu modal={false}>
      <ContextMenuTrigger asChild disabled={!offered} onContextMenu={(event) => {
        // A right-click in a panel opened from the element reaches this
        // handler through React, not through the page.
        if (offered && !event.currentTarget.contains(event.target as Node)) event.preventDefault();
      }}>
        {children}
      </ContextMenuTrigger>
      {path ? (
        <ContextMenuContent className="min-w-[200px]"><EditorContextItems path={path} folder /></ContextMenuContent>
      ) : null}
    </ContextMenu>
  );
}
