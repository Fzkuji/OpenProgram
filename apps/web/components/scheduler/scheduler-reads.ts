/** The Tasks page's Scheduled reads, kept across visits and started ahead of the page. */
import { prefetchKept } from "@/lib/abilities/kept-read";
import { HttpError } from "@/lib/net/fetch-client";

export const TASKS_KEY = "/api/scheduler/tasks";
export const MEMORY_REFS_KEY = "/api/memory/refs?limit=200";

async function readArray(url: string): Promise<unknown[]> {
  const response = await fetch(url);
  // The status says whether asking again can help (kept-read.ts, isPermanent).
  if (!response.ok) throw new HttpError(`HTTP ${response.status}`, response.status);
  const data: unknown = await response.json();
  return Array.isArray(data) ? data : [];
}

export const readTasks = () => readArray(TASKS_KEY);
export const readMemoryRefs = () => readArray(MEMORY_REFS_KEY);

/** The tasks, read on hover or at idle. The memory the form can attach is
 *  read when the form opens: it is a read of every memory file. */
export async function prefetchScheduler(): Promise<void> {
  await prefetchKept(TASKS_KEY, readTasks);
}
