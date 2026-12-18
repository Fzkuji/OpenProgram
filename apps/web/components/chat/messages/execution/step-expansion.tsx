"use client";

/** What a step reads of the row it is drawn in: the text its row is writing,
 *  and whether the reader opened it, kept per view by (row id, block id) so a
 *  rebuilt block list or a recycled row keeps it. */
import { createContext, useCallback, useContext, useMemo, useState, useSyncExternalStore, type ReactNode } from "react";

import { useSessionStore } from "@/lib/session-store";
import { subscribeRowText } from "@/lib/session-store/row-text";

const Scope = createContext<{ view: string; row: string } | null>(null);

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
