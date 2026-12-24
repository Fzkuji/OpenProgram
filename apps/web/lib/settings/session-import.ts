/** Importing conversations of other agents (Settings → Import). */

export interface ImportResult {
  status: "created" | "appended" | "unchanged" | "empty" | "failed";
  /** The conversation it is in here. */
  session_id?: string | null;
}

/** How many conversations one request brings in: a long one takes seconds. */
export const AT_ONCE = 4;

export function batches<T>(all: T[], size = AT_ONCE): T[][] {
  return Array.from({ length: Math.ceil(all.length / size) }, (_, at) => all.slice(at * size, (at + 1) * size));
}

export function countResults(results: ImportResult[]): { done: number; failed: number } {
  const count = (status: ImportResult["status"]) => results.filter((row) => row.status === status).length;
  return { done: count("created") + count("appended"), failed: count("failed") };
}
