/** HTML files open as pages in the desktop browser tab, which reads them
 *  straight from this machine's disk through file:// — so their relative
 *  CSS, images and scripts load as they would in Chrome. That needs the
 *  desktop shell and a worker on the same machine; anywhere else HTML
 *  stays a source file. */

import { isLoopbackHost } from "../net/loopback-host.ts";
import { fileName, isWindowsPath } from "./prose-file-paths.ts";

const HTML_EXTENSIONS = new Set(["html", "htm"]);

export function isHtmlPath(path: string): boolean {
  const name = fileName(path);
  const dot = name.lastIndexOf(".");
  return dot > 0 && HTML_EXTENSIONS.has(name.slice(dot + 1).toLowerCase());
}

export function canBrowseLocalFiles(): boolean {
  if (typeof window === "undefined") return false;
  if (!(window as { openprogramDesktop?: unknown }).openprogramDesktop) return false;
  const host = window.location?.hostname;
  return typeof host === "string" && isLoopbackHost(host);
}

/** file:// URL of an absolute path; each segment is escaped, so "#", "?" and
 *  spaces in names stay part of the path. A drive becomes `file:///C:/…`, a
 *  network folder `file://server/share/…`. */
export function fileUrlFromPath(absolutePath: string): string {
  const escaped = (path: string) => path.split("/").map(encodeURIComponent).join("/");
  if (!isWindowsPath(absolutePath)) return "file://" + escaped(absolutePath);
  const path = absolutePath.replace(/\\/g, "/");
  return path.startsWith("//") ? "file:" + escaped(path) : `file:///${path.slice(0, 2)}${escaped(path.slice(2))}`;
}

/** Absolute path behind a file:// URL, or null for any other URL. */
export function localPathFromUrl(url: string): string | null {
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "file:" || (parsed.hostname && parsed.hostname !== "localhost")) return null;
    const path = decodeURIComponent(parsed.pathname);
    // `/C:/a/b.html` is the drive path `C:\a\b.html`, as the worker writes it.
    return /^\/[A-Za-z]:\//.test(path) ? path.slice(1).replace(/\//g, "\\") : path;
  } catch {
    return null;
  }
}
