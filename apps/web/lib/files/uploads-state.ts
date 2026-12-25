/** The files on their way into project folders, as the file tree shows them; uploads.ts sends them. */
import { create } from "zustand";

/** A file with its path below the folder it is added to. */
export interface IncomingFile { path: string; file: File }
export interface FailedFile { path: string; reason: string }

export interface Upload {
  id: number;
  projectId: string;
  folder: string;
  phase: "checking" | "sending" | "failed";
  count: number;
  /** Files whose request is over. */
  done: number;
  bytes: number;
  sent: number;
  failed: FailedFile[];
}

export const useUploads = create<{ items: Upload[] }>(() => ({ items: [] }));
