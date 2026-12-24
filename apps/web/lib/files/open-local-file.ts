import { previewTarget } from "@/lib/chat/transcript/file-outputs";
import { projectFolderHere, useMachines } from "@/lib/machines/store";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { chatFilesHere } from "./files-here";
import { canBrowseLocalFiles, isHtmlPath } from "./local-file-url";
import { openHtmlPage } from "./open-html-page";
import { isAbsolutePath } from "./prose-file-paths";

/** Open a chat's file in the preview beside it: a web page as a page, and
 *  everything else in the file preview (an office file in the document
 *  editor, a PDF in the PDF viewer). A file inside the chat's project
 *  opens as that project's file, anything else read-only by its path. A
 *  page on another machine shows its source: a page is read from this
 *  computer's disk. `section` is the place to show (`page=12`, `L40`,
 *  lib/files/file-place.ts). */
export function openLocalFile(
  path: string,
  sessionId: string,
  project?: { id: string; path: string; is_default?: boolean; machine_id?: string | null } | null,
  automatic = false,
  section?: string,
): boolean {
  const target = previewTarget(path, project);
  const here = target.projectId ? projectFolderHere(project, useMachines.getState().items) : chatFilesHere(sessionId);
  if (!section && here && isHtmlPath(path) && isAbsolutePath(path) && canBrowseLocalFiles()) return openHtmlPage(path, sessionId, automatic);
  return useCenterTabs.getState().openFilePreview(sessionId, section ? { ...target, section } : target, automatic);
}
