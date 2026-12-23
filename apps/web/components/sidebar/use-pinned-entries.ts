import { useMemo } from "react";
import { resolvePinnedEntries, type PinnedEntry } from "@/lib/abilities/pinned-items";
import { useWindowGlobals } from "./use-window-globals";

/** The pinned programs that can be opened, in their order. */
export function usePinnedEntries(): { entries: PinnedEntry[]; meta: ReturnType<typeof useWindowGlobals>["programsMeta"] } {
  const { availableFunctions, programsMeta: meta, appRows = [] } = useWindowGlobals("pinned");
  const favorites = meta?.favorites;
  const entries = useMemo(
    () => resolvePinnedEntries(Array.isArray(favorites) ? favorites : [], availableFunctions || [], appRows),
    [favorites, availableFunctions, appRows],
  );
  return { entries, meta };
}
