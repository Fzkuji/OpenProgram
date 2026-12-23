import { selectViewRows, type ChatMsg, type useSessionStore } from "@/lib/session-store";

type State = Pick<ReturnType<typeof useSessionStore.getState>, "rowsByView" | "messageOrder" | "overlaysByView">;
type Rows = Readonly<Record<string, ChatMsg>>;
const EMPTY: readonly string[] = [];

/** A per-reader selector for the structure of a single transcript. A new
 *  order, row map or overlay can change it. writeRowText changes only the
 *  growing block in place, so live text itself must use a row subscription.
 *  Keep the inputs of one read, never a cache of conversations. */
export function selectRowStructure<T>(
  view: string | null,
  project: (ids: readonly string[], rows: Rows) => T,
): (state: State) => T {
  const read = selectViewRows(view);
  let last: { ids: readonly string[]; rows?: Rows; overlays?: State["overlaysByView"][string]; value: T } | undefined;
  return (state) => {
    const ids = (view ? state.messageOrder[view] : undefined) ?? EMPTY;
    const rows = view ? state.rowsByView[view] : undefined;
    const overlays = view ? state.overlaysByView[view] : undefined;
    if (!last || last.ids !== ids || last.rows !== rows || last.overlays !== overlays) {
      last = { ids, rows, overlays, value: project(ids, read(state)) };
    }
    return last.value;
  };
}
