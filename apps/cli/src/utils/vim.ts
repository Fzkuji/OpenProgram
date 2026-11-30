/**
 * Vim keybindings for the prompt input. The state machine is the Web
 * composer's (apps/web/lib/vim/vim.ts, pure TypeScript without imports), so
 * both inputs edit the same way; esbuild bundles it into the TUI. This file
 * adds only the terminal's key names.
 */
export {
  createVimState, resetVimState, vimInsertBaseline, vimKey, vimModeLabel,
  type VimBuffer, type VimMode, type VimState,
} from '../../../web/lib/vim/vim';

/** What the TUI's key parser reports for one keypress (runtime/ink). */
export interface TerminalKey {
  escape?: boolean;
  return?: boolean;
  backspace?: boolean;
  delete?: boolean;
  ctrl?: boolean;
  meta?: boolean;
  tab?: boolean;
  upArrow?: boolean;
  downArrow?: boolean;
  leftArrow?: boolean;
  rightArrow?: boolean;
  pageUp?: boolean;
  pageDown?: boolean;
  home?: boolean;
  end?: boolean;
  super?: boolean;
  wheelUp?: boolean;
  wheelDown?: boolean;
}

/** The vim keys of one keypress, or null for keys the machine never takes
 *  (arrows, Tab, chords other than Ctrl-r). */
export function terminalVimKeys(input: string, key: TerminalKey): string[] | null {
  if (key.escape) return ['Escape'];
  if (key.return) return ['Enter'];
  if (key.backspace) return ['Backspace'];
  if (key.ctrl && input === 'r') return ['ctrl+r'];
  if (key.ctrl || key.meta || key.super || key.tab || key.delete) return null;
  if (key.wheelUp || key.wheelDown) return null;
  if (key.upArrow || key.downArrow || key.leftArrow || key.rightArrow) return null;
  if (key.pageUp || key.pageDown || key.home || key.end) return null;
  if (!input) return null;
  return Array.from(input);
}
