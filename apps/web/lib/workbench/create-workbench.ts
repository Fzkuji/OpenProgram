import { uploadFree } from "@/lib/files/upload-free";
import { WORKBENCH_FOLDER, workbenchFileName } from "@/lib/chat/resources/pinned-resources";
import { emptyCanvas, serializeCanvas } from "@/lib/workbench/json-canvas";

/** Writes a new, empty workbench into the project's workbenches folder
 *  under the typed name (or the first free "name N") and returns its path. */
export function createWorkbenchFile(projectId: string, typedName: string): Promise<string> {
  const body = new Blob([serializeCanvas(emptyCanvas())], { type: "application/json" });
  return uploadFree(projectId, WORKBENCH_FOLDER, workbenchFileName(typedName), body);
}
