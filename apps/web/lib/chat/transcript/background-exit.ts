/**
 * A background command's end, read back from the notice the runtime wrote
 * for the agent (runtime/conversation/process_notices.py ``notice_text``).
 * The user never typed that notice, so the chat does not draw it as a
 * message: the reply it started opens with the command's end, drawn as a
 * function call and its result (background-exit-step.tsx).
 */

export interface BackgroundExit {
  command: string;
  /** ``null`` when the command failed in its supervisor rather than exiting. */
  exitCode: number | null;
  seconds: number | null;
  /** The last of what it printed; empty when it printed nothing. */
  output: string;
  failed: boolean;
}

const HEAD = "A command you left running in the background has ended.";
const OUTPUT = "\nLast output:\n";
const FOOTER = "\nAct on this if it matters for the user's request; otherwise reply briefly.";

/** One notice after another in the message of a turn that tells several ends
 *  (an MCP call's notice opens in its own words and is not drawn). */
const NEXT = /(?<=\nAct on this if it matters for the user's request; otherwise reply briefly\.)\n\n(?=An? (?:command|MCP tool call) you left running in the background has ended\.\n)/;

/** Every background command's end the message tells of. */
export function readBackgroundExits(content: string): BackgroundExit[] {
  return content.split(NEXT).map(readBackgroundExit).filter((exit) => exit !== null);
}

export function readBackgroundExit(content: string): BackgroundExit | null {
  if (!content.startsWith(HEAD)) return null;
  // A command may span lines; the status line always follows it.
  const command = /\ncommand: ([\s\S]*?)\nstatus: /.exec(content)?.[1];
  const status = /\nstatus: ([^\n]*)/.exec(content)?.[1];
  if (command === undefined || status === undefined) return null;
  const code = /^exited with code (-?\d+)/.exec(status);
  const seconds = / after (\d+) s$/.exec(status);
  let output = "";
  const at = content.indexOf(OUTPUT);
  if (at >= 0) {
    const end = content.lastIndexOf(FOOTER);
    output = content.slice(at + OUTPUT.length, end > at ? end : undefined);
  }
  const exitCode = code ? Number(code[1]) : null;
  return {
    command,
    exitCode,
    seconds: seconds ? Number(seconds[1]) : null,
    output,
    failed: exitCode !== 0,
  };
}
