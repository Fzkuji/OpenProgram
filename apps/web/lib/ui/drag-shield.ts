/** Ref-counted full-screen drag shield mounted above iframes (ONLYOFFICE, PDF,
 *  embedded webviews) during active split-divider and rail-resize drags so fast
 *  pointer sweeps never lose pointer tracking or flicker cursors, with zero DOM
 *  mutations per pointermove frame (1 mount on acquire, 1 unmount on last release). */

interface ShieldEntry {
  cursor: string;
}

const activeEntries: ShieldEntry[] = [];
let shieldEl: HTMLDivElement | null = null;

function syncShield(): void {
  if (typeof document === "undefined" || !document.body) return;
  const top = activeEntries[activeEntries.length - 1];
  if (!top) {
    if (shieldEl) {
      shieldEl.remove();
      shieldEl = null;
    }
    return;
  }
  if (!shieldEl || !shieldEl.isConnected || shieldEl.ownerDocument !== document) {
    if (shieldEl) shieldEl.remove();
    const el = document.createElement("div");
    el.setAttribute("data-drag-shield", "");
    el.setAttribute("aria-hidden", "true");
    Object.assign(el.style, {
      position: "fixed",
      inset: "0",
      zIndex: "9999",
      background: "transparent",
      userSelect: "none",
      webkitUserSelect: "none",
      touchAction: "none",
      cursor: top.cursor,
    });
    document.body.appendChild(el);
    shieldEl = el;
  } else if (shieldEl.style.cursor !== top.cursor) {
    shieldEl.style.cursor = top.cursor;
  }
}

/** Acquire the shared full-screen drag shield for the duration of a resize drag.
 *  Returns an idempotent release callback that unmounts the shield once every
 *  overlapping acquisition has released. */
export function acquireDragShield(cursor = "col-resize"): () => void {
  if (typeof document === "undefined" || !document.body) return () => {};
  const entry: ShieldEntry = { cursor: cursor || "col-resize" };
  activeEntries.push(entry);
  syncShield();
  let released = false;
  return () => {
    if (released) return;
    released = true;
    const idx = activeEntries.indexOf(entry);
    if (idx >= 0) activeEntries.splice(idx, 1);
    syncShield();
  };
}

export function isDragShieldActive(): boolean {
  return activeEntries.length > 0;
}
