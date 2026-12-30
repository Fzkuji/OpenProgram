"use client";

/** What a step reads of the row it is drawn in: the text its row is writing,
 *  and whether the reader opened it, kept per view by (row id, block id) so a
 *  rebuilt block list or a recycled row keeps it. */
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from "react";

import { useSessionStore } from "@/lib/session-store";
import { subscribeRowText } from "@/lib/session-store/row-text";

const Scope = createContext<{ view: string; row: string } | null>(null);

interface StripHandle {
  row: string;
  isOpen: () => boolean;
  setOpen: (open: boolean) => void;
}

/** Live registry of mounted `ExecutionStrip`s per transcript view so
 *  `app.toolsExpand` (`Ctrl+O`) toggles the active turn's strips cleanly. */
const mountedStrips = new Map<string, Set<StripHandle>>();

export function StepExpansionScope({ view, row, children }: {
  view?: string;
  row?: string;
  children: ReactNode;
}) {
  const value = useMemo(() => (view && row ? { view, row } : null), [view, row]);
  return <Scope.Provider value={value}>{children}</Scope.Provider>;
}

/** A block's text, up to its last streamed word when the block is the one its
 *  row is writing (`at`, its place there; -1 for a finished block). */
export function useOpenText(text: string, at: number): string {
  const scope = useContext(Scope);
  const view = scope && at >= 0 ? scope.view : null;
  const row = scope?.row ?? "";
  const subscribe = useCallback(
    (changed: () => void) => (view === null ? () => {} : subscribeRowText(view, row, changed)),
    [view, row],
  );
  const read = () => (view === null ? undefined : useSessionStore.getState().rowsByView[view]?.[row]?.blocks?.[at]?.text) ?? text;
  return useSyncExternalStore(subscribe, read, read);
}

/** The transcript row (assistant message id) that owns this step, if any. */
export function useStepRowId(): string | undefined {
  return useContext(Scope)?.row;
}

/** The reader's choice for a step, null until they make one. A step with no
 *  id, or outside a transcript row, keeps the choice in the component. */
export function useChosenOpen(blockId?: string): [boolean | null, (open: boolean) => void] {
  const scope = useContext(Scope);
  const key = scope && blockId ? `${scope.row}\u0000${blockId}` : null;
  const saved = useSessionStore((state) => (scope && key ? state.stepExpansion[scope.view]?.[key] : undefined));
  const save = useSessionStore((state) => state.setStepExpansion);
  const [local, setLocal] = useState<boolean | null>(null);
  if (!scope || !key) return [local, setLocal];
  return [saved ?? null, (open) => save(scope.view, key, open)];
}

/** Register a mounted `ExecutionStrip` in its view so `toggleActiveTurnTools`
 *  can expand or collapse all strips of the active turn together. */
export function useRegisterToolStrip(open: boolean, setOpen: (open: boolean) => void): void {
  const scope = useContext(Scope);
  const stateRef = useRef({ open, setOpen });
  useLayoutEffect(() => {
    stateRef.current = { open, setOpen };
  });
  useEffect(() => {
    if (!scope) return;
    let bucket = mountedStrips.get(scope.view);
    if (!bucket) {
      bucket = new Set();
      mountedStrips.set(scope.view, bucket);
    }
    const handle: StripHandle = {
      row: scope.row,
      isOpen: () => stateRef.current.open,
      setOpen: (next) => stateRef.current.setOpen(next),
    };
    bucket.add(handle);
    return () => {
      bucket.delete(handle);
      if (bucket.size === 0) mountedStrips.delete(scope.view);
    };
  }, [scope]);
}

/** Expand all strips of the latest turn with tool output in `viewKey` if any
 *  are collapsed; otherwise collapse them all. Returns `false` when no strips
 *  are mounted for that view. */
export function toggleActiveTurnTools(viewKey: string): boolean {
  const bucket = mountedStrips.get(viewKey);
  if (!bucket || bucket.size === 0) return false;
  const handles = [...bucket];
  const order = useSessionStore.getState().messageOrder?.[viewKey];
  let targetRow: string | null = null;
  if (Array.isArray(order) && order.length > 0) {
    const byRow = new Set(handles.map((h) => h.row));
    for (let i = order.length - 1; i >= 0; i -= 1) {
      if (byRow.has(order[i])) {
        targetRow = order[i];
        break;
      }
    }
  }
  if (!targetRow) targetRow = handles[handles.length - 1].row;
  const turnStrips = handles.filter((h) => h.row === targetRow);
  if (turnStrips.length === 0) return false;
  const nextOpen = turnStrips.some((h) => !h.isOpen());
  for (const strip of turnStrips) strip.setOpen(nextOpen);
  return true;
}
