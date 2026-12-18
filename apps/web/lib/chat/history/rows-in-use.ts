/** Rows drawn wherever the view is, because a placeholder would lose
 *  something of the reader's: the text they selected, the control they are
 *  on, a message they are editing, a page or player inside a message, and
 *  what they opened by hand in a row (a fold, a gallery, a card). */

/** Rows acted in last, per area. Older ones may go: their folds close, as a
 *  row's do when its conversation is opened again. */
const ACTED_LIMIT = 20;
const actedIn = new WeakMap<HTMLElement, string[]>();

const SLOT = "[data-msg-slot]";
const EDITING = ".is-editing";
const KEEPS_STATE = `${EDITING}, iframe, video, audio`;

/** Whether a message in the area is being edited. */
export function editingIn(area: HTMLElement): boolean {
  return area.querySelector(EDITING) !== null;
}

function rowOf(node: Node | null): HTMLElement | null {
  const element = node instanceof Element ? node : node?.parentElement;
  return element?.closest<HTMLElement>(SLOT) ?? null;
}

function selectedRows(area: HTMLElement): HTMLElement[] {
  const selection = document.getSelection();
  if (!selection || selection.isCollapsed || !selection.rangeCount) return [];
  const range = selection.getRangeAt(0);
  if (!range.intersectsNode(area)) return [];
  const only = rowOf(range.commonAncestorContainer);
  if (only) return area.contains(only) ? [only] : [];
  // Rows between the two ends count too, drawn or not: a copy takes them.
  return [...area.querySelectorAll<HTMLElement>(SLOT)].filter((slot) => range.intersectsNode(slot));
}

export function rowsInUse(area: HTMLElement): string[] {
  const rows = new Set<string>(actedIn.get(area));
  const add = (row: HTMLElement | null) => { if (row?.dataset.msgSlot && area.contains(row)) rows.add(row.dataset.msgSlot); };
  add(rowOf(document.activeElement));
  for (const element of area.querySelectorAll(KEEPS_STATE)) add(rowOf(element));
  for (const row of selectedRows(area)) add(row);
  return [...rows];
}

/** Says when the rows in use may have changed without the view moving. */
export function watchRowsInUse(area: HTMLElement, changed: () => void): () => void {
  let selecting = false;
  const acted = (event: Event) => {
    const id = event.target instanceof Node ? rowOf(event.target)?.dataset.msgSlot : undefined;
    if (!id) return;
    const held = actedIn.get(area) ?? [];
    if (held.at(-1) !== id) actedIn.set(area, [...held.filter((row) => row !== id), id].slice(-ACTED_LIMIT));
  };
  const selectionChanged = () => {
    const now = selectedRows(area).length > 1;
    if (now || selecting) changed();
    selecting = now;
  };
  area.addEventListener("pointerdown", acted, true);
  area.addEventListener("keydown", acted, true);
  document.addEventListener("selectionchange", selectionChanged);
  return () => {
    area.removeEventListener("pointerdown", acted, true);
    area.removeEventListener("keydown", acted, true);
    document.removeEventListener("selectionchange", selectionChanged);
  };
}
