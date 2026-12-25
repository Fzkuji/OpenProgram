// The routines a reply saved with the save_routine tool. Plain TypeScript, so
// tests load it and the message list does not load the routines' dialogs.
import type { AssistantBlock } from "@/lib/session-store/types";

export interface SavedRoutine {
  slug: string;
  /** A routine that was there before the reply was changed. */
  updated: boolean;
}

/** The routine one call wrote, from its result; null when it wrote none. */
export function savedRoutine(result: string | undefined): SavedRoutine | null {
  const match = /^(Saved|Updated) routine `routines\/([^`]+)`/.exec((result ?? "").trim());
  return match ? { slug: match[2], updated: match[1] === "Updated" } : null;
}

/** The routines the steps of a reply saved, each once. */
export function savedRoutines(blocks: AssistantBlock[] | undefined): SavedRoutine[] {
  const found = new Map<string, SavedRoutine>();
  for (const block of blocks ?? []) {
    const saved = block.type === "tool" && block.tool === "save_routine" && block.state === "done" ? savedRoutine(block.result) : null;
    // Saved and then corrected in one reply, it is a new routine still.
    if (saved) found.set(saved.slug, { slug: saved.slug, updated: saved.updated && found.get(saved.slug)?.updated !== false });
  }
  return [...found.values()];
}
