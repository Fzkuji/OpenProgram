"use client";

/**
 * The right-click menu of a file a chat names: a path in a reply, a file
 * card under it, a row of the turn's changed files. One list of items,
 * the same everywhere:
 *
 *   Open preview
 *   Copy ›  Absolute path / Relative path / Filename
 *   Reveal in Finder          (when the worker runs on this machine; this
 *                              and the next three not for a chat of another
 *                              computer, whose files are on that one)
 *   Open in <editor>          (in the desktop app, at the line the chat names)
 *   Open in another editor ›  (when more than one is installed)
 *   Open in default app       (in the desktop app on this machine)
 *   Share by link…            (an HTML page of this computer)
 *   ─
 *   Attach as context         (adds the file to the chat's message box)
 */
import type { ReactElement } from "react";

import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuSeparator,
  ContextMenuSub,
  ContextMenuSubContent,
  ContextMenuSubTrigger,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { appendToComposer } from "@/components/chat/messages/editing/quote-to-chat";
import { copyText } from "@/lib/clipboard";
import { openShareDialog } from "@/lib/share/share-dialog-state";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { canBrowseLocalFiles } from "@/lib/files/local-file-url";
import { fileName, folderName, relativeTo } from "@/lib/files/prose-file-paths";
import { useCodeEditors } from "@/lib/files/code-editors";
import { useChatFilesHere } from "@/lib/files/files-here";
import { canRevealFiles, openFolderLabel, revealAbsolutePath, revealLabel } from "@/lib/files/reveal-file";
import { EditorContextItems } from "./open-in-editor";
import { PinToWorkbenchMenuItems } from "@/components/workbench/pin-to-workbench";

export interface FileMenuProject { id: string; path: string }

/** The composer's `@` mention of a path, quoted when it has a space. */
export function fileMention(path: string): string {
  return /\s/.test(path) ? `@"${path}"` : `@${path}`;
}

/** Whether this window can hand a file to the system's default app. */
export function canOpenInDefaultApp(): boolean {
  return canBrowseLocalFiles() && typeof window.openprogramDesktop?.openFileInDefaultApp === "function";
}

export function FilePathMenuContent({ path, kind = "file", line, sessionId, project, onOpen }: {
  /** The file's or folder's absolute path. */
  path: string;
  kind?: "file" | "folder";
  /** The line the chat names with it (`app.py:12`). */
  line?: number;
  sessionId?: string;
  project?: FileMenuProject | null;
  /** Open preview (for a file) or open in file manager (for a folder). */
  onOpen?: () => void;
}) {
  const { text } = useTranslation();
  const isFolder = kind === "folder";
  const relative = relativeTo(path, project?.path);
  const here = useChatFilesHere(sessionId);
  const localFileManager = here && canRevealFiles();
  // Known before the menu opens, so its editor rows are there at once.
  useCodeEditors();
  const copy = (value: string) => {
    void copyText(value).then(ok => {
      if (!ok) showToast(text("Couldn't copy.", "无法复制。"), { tone: "error" });
    });
  };
  const reveal = async () => {
    if (!(await revealAbsolutePath(path, sessionId))) {
      showToast(isFolder
        ? text("Couldn't show this folder.", "无法显示该文件夹。")
        : text("Couldn't show this file.", "无法显示该文件。"), { tone: "error" });
    }
  };
  const openDefault = async () => {
    const opened = await window.openprogramDesktop?.openFileInDefaultApp?.(path).catch(() => false);
    if (!opened) showToast(text("Couldn't open this file.", "无法打开该文件。"), { tone: "error" });
  };
  return (
    <ContextMenuContent className="min-w-[200px]" onCloseAutoFocus={event => event.preventDefault()}>
      {onOpen && (!isFolder || localFileManager) ? (
        <ContextMenuItem onSelect={onOpen}>
          <MenuRow
            glyph={isFolder ? "folder-open" : "eye"}
            label={isFolder ? openFolderLabel(text) : text("Open preview", "打开预览")}
          />
        </ContextMenuItem>
      ) : null}
      <ContextMenuSub>
        <ContextMenuSubTrigger><MenuRow glyph="copy" label={text("Copy", "复制")} /></ContextMenuSubTrigger>
        <ContextMenuSubContent className="min-w-[160px]">
          <ContextMenuItem onSelect={() => copy(path)}><MenuRow glyph="copy" label={text("Absolute path", "绝对路径")} /></ContextMenuItem>
          <ContextMenuItem disabled={!relative} onSelect={() => { if (relative) copy(relative); }}><MenuRow glyph="copy" label={text("Relative path", "相对路径")} /></ContextMenuItem>
          <ContextMenuItem onSelect={() => copy(isFolder ? folderName(path) : fileName(path))}>
            <MenuRow glyph={isFolder ? "folder-open" : "file-text"} label={isFolder ? text("Folder name", "文件夹名称") : text("Filename", "文件名")} />
          </ContextMenuItem>
        </ContextMenuSubContent>
      </ContextMenuSub>
      {localFileManager
        ? <ContextMenuItem onSelect={() => void reveal()}><MenuRow glyph="folder-path-connect" label={revealLabel(text)} /></ContextMenuItem>
        : null}
      {here ? <EditorContextItems path={path} line={isFolder ? undefined : line} folder={isFolder} /> : null}
      {!isFolder && here && canOpenInDefaultApp()
        ? <ContextMenuItem onSelect={() => void openDefault()}><MenuRow glyph="square-arrow-right-up" label={text("Open in default app", "用默认应用打开")} /></ContextMenuItem>
        : null}
      {!isFolder && here && sessionId && /\.html?$/i.test(path)
        ? <ContextMenuItem onSelect={() => openShareDialog({ kind: "page", path, sessionId })}><MenuRow glyph="square-share-line" label={text("Share by link…", "用链接分享…")} /></ContextMenuItem>
        : null}
      {!isFolder && here && project && relative ? <PinToWorkbenchMenuItems projectId={project.id} filePath={relative} /> : null}
      {sessionId ? <>
        <ContextMenuSeparator />
        <ContextMenuItem onSelect={() => appendToComposer(sessionId, fileMention(relative ?? path))}>
          <MenuRow glyph="paperclip" label={text("Attach as context", "作为上下文附加")} />
        </ContextMenuItem>
      </> : null}
    </ContextMenuContent>
  );
}

/** A file's own element (a card, a row) with the file menu on right-click. */
export function FilePathContextMenu({ children, ...menu }: Parameters<typeof FilePathMenuContent>[0] & { children: ReactElement }) {
  return (
    <ContextMenu modal={false}>
      <ContextMenuTrigger asChild>{children}</ContextMenuTrigger>
      <FilePathMenuContent {...menu} />
    </ContextMenu>
  );
}
