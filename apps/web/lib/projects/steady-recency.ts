/** How much newer a project's last activity must be, in seconds, to move it. */
export const STEADY_SECONDS = 15 * 60;

/**
 * When a project was last active, as far as its place in the list goes.
 *
 * Two projects with a chat running in each are active by turns, every few
 * seconds: sorted by the bare time they change places all the while, under the
 * eyes of whoever reads or scrolls the list. So the time a project is placed
 * by stays what it was until the true one is well past it.
 */
export function steadyRecency(step = STEADY_SECONDS): (id: string, at: number) => number {
  const placed = new Map<string, number>();
  return (id, at) => {
    const was = placed.get(id);
    if (was !== undefined && at >= was && at - was <= step) return was;
    placed.set(id, at);
    return at;
  };
}
