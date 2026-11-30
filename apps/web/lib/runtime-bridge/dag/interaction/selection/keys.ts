/**
 * Canvas keyboard (dag/rendering.md §13): the camera keys, Delete,
 * Esc and ⌘Z, the `graph.*` actions of the shortcut table
 * (lib/keybindings). Active only while the graph is on screen and the
 * keyboard is not in a text field — typing "v" in the composer is a "v".
 * The defaults:
 *
 *   F                camera to the next working agent (else HEAD)
 *   M                hide / show the minimap
 *   Shift+1 / Shift+0  fit the graph / zoom back to 100%
 *   Shift+2          fit the selection
 *   + / −            zoom in / out one step
 *   Delete / ⌫       delete the selection
 *   Esc              clear the selection (the key sheet is a guide and
 *                    stays until toggled); with none, the key falls
 *                    through to leave full screen (tabs/canvas/canvas-fullscreen.ts)
 *   ⌘Z / Ctrl+Z      undo the last delete in this session
 *   ?                open / close the key sheet
 */

import { registerShortcut } from "../../../../keybindings/registry";
import { clearSelection, dagVisible, isEditableFocus, selectedIds } from "./selection";
import { fitCanvas, focusAgent, frameSelection, resetZoom, zoomStep } from "../view/canvas";
import { canUndoDeletion, deleteSelection, undoDeletion } from "./node-delete";
import { keySheetOpen, setKeySheet } from "./key-sheet";
import { toggleMinimap } from "../view/minimap";

/** A graph key runs only over a visible graph with no text field focused;
 *  `false` passes the press on. */
const onGraph = (run: (event: KeyboardEvent) => boolean | void) => (event: KeyboardEvent) => {
  if (isEditableFocus() || !dagVisible()) return false;
  return run(event);
};
const once = (run: () => void) => (event: KeyboardEvent) => {
  if (event.repeat) return;
  run();
};

const GRAPH_KEYS: Record<string, (event: KeyboardEvent) => boolean | void> = {
  "graph.undoDelete": () => {
    if (!canUndoDeletion()) return false;
    undoDeletion();
  },
  "graph.delete": () => {
    if (!selectedIds().length) return false;
    deleteSelection();
  },
  "graph.keySheet": () => { setKeySheet(!keySheetOpen()); },
  "graph.clearSelection": () => {
    if (!selectedIds().length) return false;
    clearSelection();
  },
  "graph.fit": () => { fitCanvas(); },
  "graph.resetZoom": () => { resetZoom(); },
  "graph.frameSelection": () => {
    if (!selectedIds().length) return false;
    frameSelection(selectedIds());
  },
  "graph.zoomIn": () => { zoomStep(1); },
  "graph.zoomOut": () => { zoomStep(-1); },
  "graph.focusAgent": once(focusAgent),
  "graph.minimap": once(toggleMinimap),
};

if (typeof document !== "undefined") {
  for (const [id, run] of Object.entries(GRAPH_KEYS)) registerShortcut(id, onGraph(run));
}
