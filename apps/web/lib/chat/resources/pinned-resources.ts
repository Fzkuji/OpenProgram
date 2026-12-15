/** Resources a person adds to a conversation by hand (the Resources
 *  panel's "Add"): what is pinned, where a new workbench is saved, and how
 *  a typed name or address is read. The server keeps the rows
 *  (openprogram/host/resources/pinned.py). */

/** New workbenches are saved here, from the project root. */
export const WORKBENCH_FOLDER = "workbenches";

/** A workbench's file name from what a person typed: path separators and
 *  characters file systems refuse are dropped, ".canvas" is added once. */
export function workbenchFileName(typed: string): string {
  const name = typed.replace(/\.canvas$/i, "").split(/[\\/]+/)
    .map((part) => part.replace(/[:*?"<>|\u0000-\u001f]+/g, " ").trim())
    .filter((part) => part && !/^\.+$/.test(part)).join(" ")
    .replace(/\s+/g, " ").replace(/^\.+/, "").slice(0, 80).trim();
  return `${name || "Workbench"}.canvas`;
}

/** A `.canvas` file is listed as a workbench, anything else as a file. */
export function pinnedKindFor(path: string): "workbench" | "file" {
  return /\.canvas$/i.test(path) ? "workbench" : "file";
}

/** A web address from what a person typed, with https:// added to a bare
 *  host; null for anything that is not an http(s) address. */
export function webAddress(typed: string): string | null {
  const value = typed.trim();
  if (!value || value === "https://" || value === "http://") return null;
  const withScheme = /^[a-z][a-z0-9+.-]*:/i.test(value) ? value : `https://${value}`;
  try {
    const url = new URL(withScheme);
    if (url.protocol !== "http:" && url.protocol !== "https:") return null;
    if (!url.hostname || (!url.hostname.includes(".") && url.hostname !== "localhost")) return null;
    return url.href;
  } catch {
    return null;
  }
}

export function pinnedResourceUrl(sessionId: string, recordId?: string): string {
  const base = `/api/session/${encodeURIComponent(sessionId)}/resources/pinned`;
  return recordId ? `${base}/${encodeURIComponent(recordId)}` : base;
}
