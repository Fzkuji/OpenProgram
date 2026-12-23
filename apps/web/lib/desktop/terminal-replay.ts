/** Writes what earlier runs of a terminal left into its view, before the new
 *  program writes anything. Each run is replayed at the size it was drawn for,
 *  then the view returns to its own size and the text is wrapped again. */
import type { DesktopTerminalRun } from "./desktop-bridge-types";

export type ReplayTarget = {
  readonly rows: number;
  resize(cols: number, rows: number): void;
  write(data: string, done?: () => void): void;
};

/** Undoes what the old program had set: colours and the cursor shape (DECSTR),
 *  mouse and focus reports, bracketed paste, a hidden cursor. */
const RESET = "\x1b[!p\x1b[?1000;1002;1003;1004;1006;2004l\x1b[?25h\x1b[0m";

/** Moves everything into the scrollback and the cursor to the top. The Windows
 *  pseudoconsole clears the visible rows when it starts and counts rows from
 *  the top, so older text left there would be overwritten. */
const pushUp = (rows: number) => `${"\r\n".repeat(rows)}\x1b[H`;

export async function replayTerminalHistory(
  terminal: ReplayTarget,
  history: { platform?: string; runs: DesktopTerminalRun[] },
  fit: () => void,
  notice: string,
): Promise<void> {
  const windows = history.platform === "win32";
  const write = (data: string) => new Promise<void>((resolve) => terminal.write(data, resolve));
  for (const [index, run] of history.runs.entries()) {
    terminal.resize(run.cols, run.rows);
    if (windows && index) await write(pushUp(run.rows));
    await write(run.text);
    await write(`${RESET}\r\n\x1b[2m[${notice}]\x1b[0m\r\n`);
  }
  fit();
  if (windows) await write(pushUp(terminal.rows));
}
