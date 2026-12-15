/**
 * The sidebar's order while the pointer is over the list. The list sorts by
 * last activity (as ChatGPT, Claude and Codex do), so a background run or a
 * synced conversation can move rows; under the pointer that pulls the row
 * the user is about to click away. While held, the rows keep the order they
 * had when the pointer came in; a conversation that appeared since takes
 * its sorted place, and one that went is dropped. On leave the list sorts
 * again in one step.
 */
export function holdOrder<T extends { id: string }>(held: readonly string[], next: readonly T[]): T[] {
  const byId = new Map(next.map((c) => [c.id, c]));
  const out: T[] = [];
  for (const id of held) {
    const conv = byId.get(id);
    if (conv) out.push(conv);
  }
  const known = new Set(held);
  next.forEach((conv, index) => {
    if (!known.has(conv.id)) out.splice(Math.min(index, out.length), 0, conv);
  });
  return out;
}
