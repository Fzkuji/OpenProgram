/** Where a changed file can be read and opened. The same path names another
 *  file, or none, on another computer, so a file is found through the project
 *  that is kept there. Plain TypeScript so tests load it. */
import { isAbsolutePath, isWindowsPath } from "../../../lib/files/prose-file-paths.ts";

export interface ReviewFilePlace {
  /** What FileViewer reads: an absolute path here, or a path in the project. */
  view: { projectId: string; path: string; abs: boolean };
  /** The path for a code editor; null for a file that is not on this computer. */
  editor: string | null;
}

export interface ReviewPlaces {
  /** The chat's project; undefined until it is read. */
  project: { id: string; path: string; machine_id?: string | null } | null | undefined;
  /** The project's folder is on this computer's disk. */
  folderHere: boolean;
  /** This computer keeps the chat. */
  chatHere: boolean;
}

/** Null for a file that cannot be read from here. `inFolder`: the path is
 *  one of the project's folder, as Git lists them, not one an edit recorded. */
export function reviewFilePlace(path: string, inFolder: boolean, { project, folderHere, chatHere }: ReviewPlaces): ReviewFilePlace | null {
  // An edit on the machine of a project is recorded as machine://<id>/<path there>.
  const recorded = /^machine:\/\/([^/]+)(\/.*)$/.exec(path);
  if (recorded || !chatHere || (inFolder && !folderHere)) {
    if (!project?.path || (recorded ? recorded[1] !== project.machine_id : folderHere)) return null;
    const folder = `${slashes(project.path).replace(/\/+$/, "")}/`;
    const there = recorded ? recorded[2] : slashes(path);
    return there.startsWith(folder) ? { view: { projectId: project.id, path: there.slice(folder.length), abs: false }, editor: null } : null;
  }
  if (!isAbsolutePath(path) || (inFolder && project === undefined)) return null;
  return { view: { projectId: "", path, abs: true }, editor: path };
}

/** A Windows path with the separators of a path in a project. */
const slashes = (path: string) => (isWindowsPath(path) ? path.replace(/\\/g, "/") : path);
