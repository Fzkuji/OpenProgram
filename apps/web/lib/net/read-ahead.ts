/**
 * Read code the first screen does not show, a little at a time.
 *
 * Each batch waits for the one before it to arrive, so a slow connection
 * holds one batch at most and a message sent meanwhile gets through. Where
 * the parts of the shell already took long, the other pages are not read
 * ahead at all: their code would compete with what the user does for minutes.
 */

/** Batches that together took longer than this came over a slow connection. */
export const SLOW_CONNECTION_MS = 6_000;

interface Pace {
  /** Run `next` in an idle moment `ms` from now. The caller cancels it. */
  later: (next: () => void, ms: number) => void;
  spacing: number;
  now?: () => number;
}

/** Runs `loads` two at a time and answers whether the connection was quick. */
export function readAhead(loads: ReadonlyArray<() => Promise<unknown>>, pace: Pace): Promise<boolean> {
  const now = pace.now ?? (() => performance.now());
  let spent = 0;
  return new Promise((resolve) => {
    const batch = async (index: number) => {
      if (index >= loads.length) return resolve(spent < SLOW_CONNECTION_MS);
      const began = now();
      for (const result of await Promise.allSettled(loads.slice(index, index + 2).map((load) => load()))) {
        if (result.status === "rejected") console.warn("[read-ahead] a part did not load", result.reason);
      }
      spent += now() - began;
      pace.later(() => void batch(index + 2), pace.spacing);
    };
    void batch(0);
  });
}
