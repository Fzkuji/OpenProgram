/** When each message reached this window live (appended, not loaded with
 *  its history). A row plays its appear animation only right after its
 *  message arrives; a transcript that mounts or comes back into view with
 *  the same rows shows them as they are. */
const arrivals = new Map<string, number>();
const KEEP_MS = 5000;

export function noteMessageArrival(id: string): void {
  const now = performance.now();
  if (arrivals.size > 200) for (const [key, at] of arrivals) if (now - at > KEEP_MS) arrivals.delete(key);
  arrivals.set(id, now);
}

export function rekeyMessageArrival(oldId: string, newId: string): void {
  const at = arrivals.get(oldId);
  if (at === undefined) return;
  arrivals.delete(oldId);
  arrivals.set(newId, at);
}

export function messageArrivedWithin(id: string, ms: number): boolean {
  const at = arrivals.get(id);
  return at !== undefined && performance.now() - at < ms;
}

/** How long msgAppear runs (bubbles.css). */
export const APPEAR_MS = 300;

// When the "Thinking…" indicator on screen began to appear. The reply row
// takes its place a moment later, usually while it is still fading in.
let indicatorAt: number | undefined;

export function notePendingIndicator(shown: boolean, now = performance.now()): void {
  indicatorAt = shown ? now : undefined;
}

/** How a row appears when it mounts. ``null``: as it is, with no animation.
 *  A number: msgAppear, that many milliseconds already played.
 *
 *  A message sent here plays it from the start. A row that mounts while the
 *  indicator is still fading in is the reply taking its place (the server's
 *  row, which records no arrival): it goes on from where the indicator was,
 *  so the swap neither pops to full opacity nor moves. Once the indicator is
 *  fully shown, what replaces it shows as it is. */
export function appearProgress(id: string, windowMs: number, now = performance.now()): number | null {
  const at = arrivals.get(id);
  const arrived = at !== undefined && now - at < windowMs;
  if (indicatorAt === undefined) return arrived ? 0 : null;
  const played = Math.max(0, now - indicatorAt);
  if (played >= APPEAR_MS) return null;
  return Math.round(played) || (arrived ? 0 : null);
}
