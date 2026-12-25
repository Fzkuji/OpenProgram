"use client";

/**
 * A part of the app shell whose code is not needed for the first screen.
 *
 * Its code is read once the shell has settled (`shellParts`, paced by
 * app-shell.tsx), so by the time a person opens it, it is there and is drawn
 * in the same frame as any other component. `next/dynamic` and `React.lazy`
 * cannot promise that: they show their fallback first even for code that has
 * already arrived. Opened before its turn, the part is read at once and
 * `pending` stands in its place. A part mounted out of sight says so with
 * `active={false}`, a dialog that is closed with `open={false}`, and waits for
 * its turn.
 *
 * Code that cannot be read is left to the page's own handling of a missing
 * build file (lib/net/ws/frontend-reload.ts); the next opening reads it again.
 */
import { useEffect, useSyncExternalStore, type ComponentType, type ReactNode } from "react";

export interface ShellPart<P> {
  (props: P): ReactNode;
  /** Read the part's code; the same read for every caller. */
  load: () => Promise<void>;
}

const parts: Array<() => Promise<void>> = [];

/** Every part's read, in the order the parts were declared. */
export function shellParts(): ReadonlyArray<() => Promise<void>> {
  return parts;
}

export function shellPart<P extends object>(read: () => Promise<ComponentType<P>>, pending: ReactNode = null): ShellPart<P> {
  let code: ComponentType<P> | null = null;
  let reading: Promise<void> | null = null;
  const waiting = new Set<() => void>();
  const load = () => reading ??= read().then(
    (component) => {
      code = component;
      for (const draw of [...waiting]) draw();
    },
    (cause: unknown) => {
      reading = null;
      throw cause;
    },
  );
  const watch = (draw: () => void) => {
    waiting.add(draw);
    return () => { waiting.delete(draw); };
  };
  const current = () => code;
  function Part(props: P) {
    const Code = useSyncExternalStore(watch, current, current);
    const wanted = !("active" in props && props.active === false) && !("open" in props && props.open === false);
    useEffect(() => { if (wanted) void load(); }, [wanted]);
    return Code ? <Code {...props} /> : pending;
  }
  parts.push(load);
  return Object.assign(Part, { load });
}
