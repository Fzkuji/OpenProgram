/** Files and folders dropped onto the file tree from the operating system. */
import type { IncomingFile } from "@/lib/files/uploads-state";
import { joinPath } from "./file-tree-query";

interface DropEntry {
  name: string;
  isFile: boolean;
  isDirectory: boolean;
  file?(success: (file: File) => void, failure: (error: unknown) => void): void;
  createReader?(): { readEntries(success: (entries: DropEntry[]) => void, failure: (error: unknown) => void): void };
}

/** A drag from the desktop carries files; a drag of tree rows does not. */
export function carriesFiles(transfer: DataTransfer | null): boolean {
  return Boolean(transfer && Array.from(transfer.types).includes("Files"));
}

/** Every file in the drop, with its path relative to the drop, and the paths
 *  the browser could not read. Folder handles are taken synchronously: the
 *  transfer empties after the event. */
export async function collectDroppedFiles(transfer: DataTransfer): Promise<{ files: IncomingFile[]; unreadable: string[] }> {
  const roots: DropEntry[] = [];
  const loose: File[] = [];
  Array.from(transfer.items).forEach((item, index) => {
    if (item.kind !== "file") return;
    const entry = item.webkitGetAsEntry?.() as DropEntry | null | undefined;
    if (entry) roots.push(entry);
    else {
      const file = item.getAsFile() ?? transfer.files[index];
      if (file) loose.push(file);
    }
  });
  const files: IncomingFile[] = loose.map(file => ({ path: file.name, file }));
  const unreadable: string[] = [];
  const read = (entry: DropEntry, prefix: string) => visit(entry, prefix).catch(() => { unreadable.push(joinPath(prefix, entry.name)); });
  const visit = async (entry: DropEntry, prefix: string): Promise<void> => {
    const path = joinPath(prefix, entry.name);
    if (entry.isFile && entry.file) {
      const file = await new Promise<File>((resolve, reject) => entry.file!(resolve, reject));
      files.push({ path, file });
    } else if (entry.isDirectory && entry.createReader) {
      const reader = entry.createReader();
      for (;;) {
        const batch = await new Promise<DropEntry[]>((resolve, reject) => reader.readEntries(resolve, reject));
        if (!batch.length) break;
        for (const child of batch) await read(child, path);
      }
    }
  };
  for (const entry of roots) await read(entry, "");
  return { files, unreadable };
}

/** The files a file input chose, with their paths below the chosen folder's parent. */
export function chosenFiles(input: HTMLInputElement): IncomingFile[] {
  return Array.from(input.files ?? []).map(file => ({ path: file.webkitRelativePath || file.name, file }));
}
