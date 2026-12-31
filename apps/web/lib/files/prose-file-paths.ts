/**
 * Which strings in a reply could name a local file.
 *
 * A reply names the files it made as inline code (`exports/plan.pptx`) or
 * as a markdown link ([plan.pptx](/Users/me/exports/plan.pptx:12)). These
 * helpers turn such a string into the path to ask the worker about, or
 * null when it cannot be a path. They only shape the question: a string
 * becomes a link once the worker answers that the file exists
 * (`/api/file-paths`), so a code span like `os.path.join` that happens to
 * look like a name never turns into a dead link.
 */

import { withoutPlace } from "./file-place.ts";

/** First path segments the app's own routes use; a link to one of them
 *  (`/settings`, `/s/<chat>#<message>`) is a page of the app, not a file. */
const APP_ROUTES = new Set([
  "agents", "applications", "chat", "chats", "functions", "history", "knowledge", "mcp", "memory",
  "pending", "plugins", "programs", "projects", "research", "s", "scheduler", "settings", "skills",
]);

const MAX_PATH = 1024;

/** A Windows drive (`C:\`, `C:/`), which is not a URL scheme. */
const DRIVE = /^[A-Za-z]:[\\/]/;

/** A Windows network folder (`\\server\share`). */
const NETWORK = /^\\\\[^\\/?.][^\\/]*[\\/]/;

/** An absolute path as Windows writes it: on a drive or in a network folder. */
export function isWindowsPath(path: string): boolean {
  return DRIVE.test(path) || NETWORK.test(path);
}

/** A path that needs no folder to be found from, on any system. */
export function isAbsolutePath(path: string): boolean {
  return path.startsWith("/") || isWindowsPath(path);
}

/** A trailing `:12`, `:12:3`, `#L12` or `#page=12` (a place in the file) is not part of the file name. */
function withoutLocation(path: string): string {
  return withoutPlace(path.replace(/:\d+(?::\d+)?$/, ""));
}

/** The line such a location names (`app.py:12`, `app.py#L12-L20`). */
export function locationLine(path: string): number | undefined {
  const match = /:(\d+)(?::\d+)?$/.exec(path.trim()) ?? /#L(\d+)(?:-L?\d+)?$/.exec(path.trim());
  return Number(match?.[1]) || undefined;
}

/** Whether a string has a path's shape: a folder separator (including a
 *  trailing slash for a folder), or a name with an extension. Spaces are
 *  allowed (folder names have them); line breaks, shell and markup
 *  characters, and bare roots are not. An absolute path that a link holds
 *  (`written`) may name any file or folder: `cost=5;  {a}.txt`. */
function pathShaped(path: string, written = false): boolean {
  if (!path || path.length > MAX_PATH) return false;
  if ((written ? /[\x00-\x1f\x7f<>|"*?]/ : /[\x00-\x1f\x7f<>|"`*?$={};]/).test(path)) return false;
  const hasDrive = DRIVE.test(path);
  if (/^[a-z][a-z0-9+.-]*:/i.test(path) && !hasDrive) return false;
  const sep = hasDrive ? /[\\/]/ : /\//;
  const trimmed = path.replace(/[\\/]+$/, "");
  if (!trimmed || (hasDrive && /^[A-Za-z]:$/.test(trimmed))) return false;
  const name = trimmed.split(sep).pop() ?? "";
  if (!name || name === "." || name === "..") return false;
  if (written) return true;
  if (sep.test(path)) return !/\s{2,}/.test(path) && !/^\s|\s$/.test(path);
  return /^[^\s/][^/]*\.[A-Za-z0-9]{1,8}$/.test(name) && !/\s/.test(name.slice(name.lastIndexOf(".")));
}

/** `file:///tmp/a` or `sandbox:/tmp/a` is `/tmp/a`, and `file:///C:/a` or `/C:/a` is `C:/a`. */
function withoutFileScheme(path: string): string {
  return path
    .replace(/^(?:file:\/\/(?:localhost)?|sandbox:\/\/localhost|sandbox:\/\/|sandbox:)(?=\/(?!\/)|[A-Za-z]:[\\/])/i, "")
    .replace(/^\/(?=[A-Za-z]:[\\/])/, "");
}

/** The path an inline code span names, or null. */
export function codeSpanPath(text: string): string | null {
  const path = withoutLocation(withoutFileScheme(text.trim()));
  return pathShaped(path) ? path : null;
}

/** The path a markdown link's href could name, to ask the worker about,
 *  or null for a web address, an in-page anchor or a page of the app.
 *
 *  A bare relative href (`notes/plan.md`, but also `docs.example.ai` or
 *  `example.com/path`, a web address written without its scheme) is only
 *  a question: it becomes a file link once the worker confirms the file,
 *  and until then keeps the link's own behaviour (see `localPathHref`). */
export function linkHrefPath(href: string): string | null {
  let path = href.trim();
  if (!path || path.startsWith("#") || path.startsWith("//")) return null;
  // Decoded first: a rendered link holds `C:\` as `C:%5C`.
  try { path = decodeURIComponent(path); } catch { return null; }
  path = withoutLocation(withoutFileScheme(path));
  if (path.startsWith("//")) return null;
  if (/^[a-z][a-z0-9+.-]*:/i.test(path) && !DRIVE.test(path)) return null;
  if (isAppRoute(path)) return null;
  return pathShaped(path, isAbsolutePath(path)) ? path : null;
}

/** The path an href names when it can only be a local file: `file://`,
 *  `sandbox:`, a root (`/`, not an app page), the home folder (`~/`), the
 *  current or parent folder (`./`, `../`), a drive (`C:\`) or a network folder
 *  (`\\server\share`). Such a link has no
 *  page to go to, so a click is kept from the router and looked up, and
 *  a file that is gone says so. Anything else is null. */
export function localPathHref(href: string): string | null {
  const raw = href.trim();
  if (!/^(?:file:\/\/|sandbox:(?:\/\/(?:localhost)?\/(?!\/)|\/\/(?=[A-Za-z]:(?:[\\/]|%5c))|\/(?!\/))|\/(?!\/)|~\/|\.\.?\/|[a-z]:(?:[\\/]|%5c)|(?:\\|%5c){2})/i.test(raw)) return null;
  return linkHrefPath(raw);
}

const VIDEO_EXTENSIONS = new Set(["mp4", "mov", "webm", "m4v", "ogv"]);
const AUDIO_EXTENSIONS = new Set(["mp3", "wav", "m4a", "ogg", "oga", "opus", "flac", "aac"]);

export type MediaKind = "video" | "audio";

/** The video/audio media kind implied by a path or URL extension, or null.
 *  Ignores query strings and fragments. */
export function mediaKindForPath(pathOrUrl: string): MediaKind | null {
  const clean = pathOrUrl.trim().split(/[?#]/, 1)[0];
  const name = clean.replace(/\\/g, "/").split("/").pop() ?? "";
  const dot = name.lastIndexOf(".");
  if (dot <= 0) return null;
  const ext = name.slice(dot + 1).toLowerCase();
  if (VIDEO_EXTENSIONS.has(ext)) return "video";
  if (AUDIO_EXTENSIONS.has(ext)) return "audio";
  return null;
}

/** The local file path an image `src` attribute could name, or null when
 *  it is already a web/data/blob/app-route URL. */
export function imageSrcPath(src: string): string | null {
  const raw = src.trim();
  if (!raw || /^(?:https?:|data:|blob:|\/\/|#)/i.test(raw)) return null;
  if (/^\/(?:api|files|images|document-assets)\//i.test(raw)) return null;
  const path = linkHrefPath(raw);
  if (!path || /[\\/]$/.test(path)) return null;
  return path;
}

/** A root-relative href whose first segment is one of the app's routes. */
export function isAppRoute(href: string): boolean {
  if (!href.startsWith("/") || href.startsWith("//")) return false;
  const first = href.slice(1).split(/[/?#]/, 1)[0];
  return APP_ROUTES.has(first);
}

/** The file's name, the last segment of either separator. */
export function fileName(path: string): string {
  return path.replace(/\\/g, "/").split("/").pop() || path;
}

/** The last folder or file name of a path, "" for a root. */
export function folderName(path: string): string {
  return path.split(/[\\/]/).filter(Boolean).pop() ?? "";
}

/** A project-relative path as the absolute one, with `root`'s own separator. */
export function absolutePathIn(root: string, relative: string): string {
  const separator = isWindowsPath(root) && root.includes("\\") ? "\\" : "/";
  return root.replace(/[\\/]+$/, "") + separator + (separator === "\\" ? relative.replace(/\//g, "\\") : relative);
}

/** `path` relative to `root` when it lies inside it, else null. */
export function relativeTo(path: string, root: string | null | undefined): string | null {
  if (!root) return null;
  const base = root.replace(/\\/g, "/").replace(/\/+$/, "");
  const normalized = path.replace(/\\/g, "/");
  return normalized.startsWith(base + "/") ? normalized.slice(base.length + 1) : null;
}
