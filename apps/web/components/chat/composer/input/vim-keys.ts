/**
 * The composer's side of Vim mode (lib/vim/vim.ts): which browser keys the
 * machine sees, and one editor's machine. Everything else (Enter to send,
 * Esc to stop, arrows, chords) stays with the composer.
 */
import {
  createVimState, vimInsertBaseline, vimKey, type VimBuffer, type VimState,
} from "@/lib/vim/vim";

/** The vim key for a keydown, or null for keys the machine never takes. */
export function vimKeyFromEvent(e: Pick<KeyboardEvent, "key" | "ctrlKey" | "metaKey" | "altKey">): string | null {
  if (e.ctrlKey && !e.metaKey && !e.altKey && e.key.toLowerCase() === "r") return "ctrl+r";
  if (e.ctrlKey || e.metaKey || e.altKey) return null;
  if (e.key === "Escape" || e.key === "Enter" || e.key === "Backspace") return e.key;
  return [...e.key].length === 1 ? e.key : null;
}

/** One editor's machine; `onMode` hears each mode change. */
export class ComposerVim {
  state: VimState = createVimState();
  private readonly onMode: (mode: VimState["mode"]) => void;

  constructor(onMode: (mode: VimState["mode"]) => void) {
    this.onMode = onMode;
  }

  reset(): void {
    const was = this.state.mode;
    this.state = createVimState();
    if (was !== "insert") this.onMode("insert");
  }

  /** Run a keydown on the editor's text and caret. Returns the buffer to
   *  show when vim took the key (the caller prevents the event), else null.
   *  `escapeTaken`: an open menu wants this Escape. */
  keydown(e: KeyboardEvent, buffer: VimBuffer, escapeTaken: boolean): VimBuffer | null {
    if (e.isComposing || e.keyCode === 229) return null;
    const key = vimKeyFromEvent(e);
    if (key === null) return null;
    if (this.state.mode === "insert") {
      // The INSERT session's starting point, for one-step undo.
      this.state = vimInsertBaseline(this.state, buffer);
      if (key !== "Escape" || escapeTaken) return null;
    }
    const was = this.state.mode;
    const result = vimKey(this.state, buffer, key);
    this.state = result.state;
    if (result.state.mode !== was) this.onMode(result.state.mode);
    return result.handled ? result.buffer : null;
  }
}
