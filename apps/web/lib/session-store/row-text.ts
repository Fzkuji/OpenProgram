/** Who hears a running row's text grow.
 *
 *  A streamed word changes the text of one block of one row. It is the most
 *  frequent write there is, and the only one that names no other row, so it
 *  does not go through the store's own subscribers: the store puts the row
 *  in its place (`writeRowText`) and calls the readers of that row here.
 *  Every other change of a view is a store write, and reaches everyone. */

const readers = new Map<string, Set<() => void>>();

/** Any row of the view, for a reader that draws the whole conversation. */
const ANY_ROW = "";

function keyOf(view: string, rowId: string): string {
  return `${view}\n${rowId}`;
}

export function subscribeRowText(view: string, rowId: string | null, changed: () => void): () => void {
  const key = keyOf(view, rowId ?? ANY_ROW);
  const held = readers.get(key) ?? new Set();
  readers.set(key, held);
  held.add(changed);
  return () => {
    held.delete(changed);
    if (!held.size && readers.get(key) === held) readers.delete(key);
  };
}

export function rowTextChanged(view: string, rowId: string): void {
  for (const id of [rowId, ANY_ROW]) {
    for (const changed of [...(readers.get(keyOf(view, id)) ?? [])]) changed();
  }
}
