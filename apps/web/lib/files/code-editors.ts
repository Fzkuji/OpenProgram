/** The code editors installed on this computer, as the desktop app finds
 *  them, and the one that opens files. Empty outside the desktop app and
 *  when the worker runs on another machine: its paths are not paths here. */
import { useEffect, useSyncExternalStore } from "react";

import type { CodeEditorList, CustomCodeEditor } from "@/lib/desktop/bridge/bridge-api";
import { canBrowseLocalFiles } from "@/lib/files/local-file-url";

const NONE: CodeEditorList = { editors: [], current: null };

let known: CodeEditorList = NONE;
let asked = false;
let reading: Promise<void> | null = null;
const listeners = new Set<() => void>();

function publish(next: CodeEditorList): void {
  if (JSON.stringify(next) === JSON.stringify(known)) return;
  known = next;
  for (const listener of listeners) listener();
}

function editorsApi() {
  return canBrowseLocalFiles() ? window.openprogramDesktop?.editors : undefined;
}

/** Ask the desktop app again: an editor may have been installed, or another
 *  one chosen in another window. */
export function refreshCodeEditors(): Promise<void> {
  const api = editorsApi();
  if (!api) return Promise.resolve();
  asked = true;
  reading ??= api.list().then(publish, () => {}).finally(() => { reading = null; });
  return reading;
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** The installed editors, read once and kept; nothing on the server. */
export function useCodeEditors(): CodeEditorList {
  const list = useSyncExternalStore(subscribe, () => known, () => NONE);
  useEffect(() => { if (!asked) void refreshCodeEditors(); }, []);
  return canBrowseLocalFiles() ? list : NONE;
}

/** Make an editor the one that opens files. */
export async function chooseCodeEditor(id: string): Promise<void> {
  const next = await editorsApi()?.choose(id);
  if (next?.editors.length) publish(next);
}

/** Add, change or (null) remove the user's own editor; `error` names what is
 *  wrong with it. Null where the desktop app cannot keep one. */
export async function saveCustomEditor(editor: CustomCodeEditor | null): Promise<{ ok: boolean; error?: string } | null> {
  const result = await editorsApi()?.setCustom?.(editor);
  if (!result) return null;
  const { ok, error, ...list } = result;
  if (ok) publish(list);
  return { ok, error };
}

/** Open an absolute path, a file or a folder, in the editor in use, or in the
 *  one named, which then becomes the editor in use. */
export async function openInCodeEditor(
  path: string,
  options: { editor?: string; line?: number } = {},
): Promise<boolean> {
  const opened = Boolean(await editorsApi()?.open(path, options).catch(() => false));
  if (opened && options.editor && options.editor !== known.current) publish({ ...known, current: options.editor });
  return opened;
}

/** The line the reader is at in a code view inside `host`: the cursor of the
 *  text editor once it was moved, or the line the selection begins on. */
export function lineInView(host: HTMLElement | null): number | undefined {
  if (!host) return undefined;
  const cursor = [...host.querySelectorAll<HTMLElement>("[data-cursor-line]")].find((element) => !element.closest("[hidden]"));
  const selection = cursor ? null : window.getSelection();
  const start = selection?.rangeCount ? selection.getRangeAt(0).startContainer : null;
  const element = start instanceof Element ? start : start?.parentElement;
  const line = Number(cursor?.dataset.cursorLine
    ?? (element && host.contains(element) ? element.closest<HTMLElement>("[data-line]")?.dataset.line : undefined));
  return Number.isInteger(line) && line > 0 ? line : undefined;
}
