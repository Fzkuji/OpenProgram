import { canBrowseLocalFiles } from "./local-file-url";

type Text = (en: string, zh: string) => string;

/** "Reveal in Finder" names the file manager of the machine it runs on. */
export function revealLabel(text: Text): string {
  const platform = typeof window === "undefined" ? undefined : window.openprogramDesktop?.platform;
  return platform === "darwin" ? text("Reveal in Finder", "在 Finder 中显示")
    : platform === "win32" ? text("Reveal in File Explorer", "在资源管理器中显示")
      : text("Reveal in File Manager", "在文件管理器中显示");
}

/** "Open in Finder" names opening a folder directly in this machine's file manager. */
export function openFolderLabel(text: Text): string {
  const platform = typeof window === "undefined" ? undefined : window.openprogramDesktop?.platform;
  return platform === "darwin" ? text("Open in Finder", "在 Finder 中打开")
    : platform === "win32" ? text("Open in File Explorer", "在资源管理器中打开")
      : text("Open in File Manager", "在文件管理器中打开");
}

/** The worker selects or opens the path in its own file manager, so this only
 *  makes sense when the worker runs on the machine the user is at. */
export function canRevealFiles(): boolean {
  return canBrowseLocalFiles();
}

/** Select an absolute path (a chat file or folder) in the file manager. */
export async function revealAbsolutePath(path: string, sessionId?: string): Promise<boolean> {
  const params = `path=${encodeURIComponent(path)}${sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ""}`;
  const response = await fetch(`/api/file-reveal?${params}`, { method: "POST" }).catch(() => null);
  return Boolean(response?.ok);
}

/** Open an absolute folder path in a window of the worker machine's file manager. */
export async function openFolderInFileManager(path: string, sessionId?: string): Promise<boolean> {
  const params = `path=${encodeURIComponent(path)}${sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ""}`;
  const response = await fetch(`/api/folder-open?${params}`, { method: "POST" }).catch(() => null);
  return Boolean(response?.ok);
}
