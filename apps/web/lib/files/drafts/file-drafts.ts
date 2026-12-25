/** Unsaved changes of a project's documents: what a rename, a deletion and a closed tab ask about them. */
import { reportDraftPersistenceError } from "./file-state-shared.ts";
import { IndexedDbDocumentDraftStore } from "./file-draft-store.ts";
import {
  beginDocumentRename, documentControllers, getOrCreateDocumentController, lookupDocumentController, type DocumentController,
} from "../document/document-controller";
import { translateText } from "@/lib/i18n";

const store = new IndexedDbDocumentDraftStore();

function controllersAt(projectId: string, path: string): DocumentController[] {
  return [...documentControllers.values()].filter(({ identity }) => identity.kind === "project"
    && identity.projectId === projectId && (identity.path === path || identity.path.startsWith(`${path}/`)));
}

/** Whether a file, or one below a folder, has unsaved changes, in an open document or only stored. */
export async function hasDocumentDraftsForPath(projectId: string, path: string): Promise<boolean> {
  if (controllersAt(projectId, path).some((controller) => controller.hasUnsavedChanges())) return true;
  return typeof indexedDB !== "undefined" && (await store.list(projectId, path)).length > 0;
}

/** Flush dirty project documents, including drafts whose editor pane is not
 * mounted. A failed load/save keeps the caller's tab open. */
export async function flushFileDocumentsBeforeClose(
  tabs: readonly { projectId?: string; path?: string }[],
): Promise<boolean> {
  try {
    for (const { projectId, path } of tabs) {
      if (!projectId || !path || !(await hasDocumentDraftsForPath(projectId, path))) continue;
      const controller = lookupDocumentController({ kind: "project", projectId, path })
        ?? getOrCreateDocumentController({ projectId, path });
      await controller.load();
      await controller.flush();
    }
    return true;
  } catch (error) {
    reportDraftPersistenceError(error instanceof Error ? error.message
      : translateText("Unable to save a document before closing its tab.", "关闭标签页前无法保存文件。"));
    return false;
  }
}

/** Drop the unsaved changes of files that are closed without saving. */
export async function discardFileDraftsBeforeClose(
  tabs: readonly { projectId?: string; path?: string }[],
): Promise<boolean> {
  try {
    for (const { projectId, path } of tabs) {
      if (!projectId || !path) continue;
      for (const controller of controllersAt(projectId, path)) await controller.discard();
      if (typeof indexedDB === "undefined") continue;
      for (const record of await store.list(projectId, path)) await store.delete(record.key, record.storageVersion);
    }
    return true;
  } catch (error) {
    reportDraftPersistenceError(error instanceof Error ? error.message
      : translateText("Unable to discard the unsaved changes.", "无法丢弃未保存的更改。"));
    return false;
  }
}

/** Rename on the server while no document at either path has unsaved changes. Until that is done the open ones
 *  take no input. */
export async function renameWithoutDrafts(
  projectId: string,
  oldPath: string,
  newPath: string,
  rename: () => Promise<{ status: string; error?: string }>,
): Promise<{ ok: boolean; message?: string }> {
  const refused = (message: string) => {
    reportDraftPersistenceError(message);
    return { ok: false, message };
  };
  const finishRename = await beginDocumentRename(projectId, oldPath, newPath);
  let renamed = false;
  try {
    if (await hasDocumentDraftsForPath(projectId, oldPath) || await hasDocumentDraftsForPath(projectId, newPath))
      return refused(translateText("A document with unsaved changes is open; save or discard it before renaming.",
        "有文件存在未保存的更改，请先保存或丢弃，再重命名。"));
    const result = await rename();
    renamed = result.status === "ready";
    if (renamed) return { ok: true };
    return refused(result.status === "recovery_required"
      ? translateText("The rename did not finish and needs recovery.", "重命名没有完成，需要恢复。")
      : result.error ?? translateText("The rename was rejected.", "重命名被拒绝。"));
  } catch {
    return refused(translateText("The file rename could not be completed.", "文件没有重命名成功。"));
  } finally { await finishRename(renamed); }
}
