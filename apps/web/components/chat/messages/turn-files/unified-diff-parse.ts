/** Unified-diff text → numbered rows. Shared by the chat's inline diff
 *  and the Review pane; plain TypeScript so tests can load it. */

export type LineKind = "add" | "del" | "hunk" | "meta" | "ctx";

export interface DiffLine {
  kind: LineKind;
  text: string;
  /** Line number in the old file, blank for added lines. */
  oldNo: string;
  /** Line number in the new file, blank for removed lines. */
  newNo: string;
}

const HUNK = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/;

/**
 * Split unified-diff text into renderable rows, tracking line numbers.
 *
 * A `@@` header restarts the counters and says how many lines of each
 * side its hunk has. Only those counts tell where the hunk is over: a
 * removed `-- note` reads `--- note`, like a file header. Outside a hunk
 * every row is file metadata and gets no numbers.
 */
export function parseUnifiedDiff(text: string): DiffLine[] {
  const rows: DiffLine[] = [];
  let oldNo = 0;
  let newNo = 0;
  let oldLeft = 0;
  let newLeft = 0;

  const lines = text.split("\n");
  // A trailing newline leaves one empty tail element; drop it rather
  // than render a blank numbered row.
  if (lines.length && lines[lines.length - 1] === "") lines.pop();

  for (const raw of lines) {
    const hunk = HUNK.exec(raw);
    if (hunk) {
      oldNo = Number(hunk[1]);
      oldLeft = Number(hunk[2] ?? 1);
      newNo = Number(hunk[3]);
      newLeft = Number(hunk[4] ?? 1);
      rows.push({ kind: "hunk", text: raw, oldNo: "", newNo: "" });
      continue;
    }
    if ((oldLeft <= 0 && newLeft <= 0) || raw.startsWith("\\")) {
      // "\ No newline at end of file" is about the line above it, also
      // under the last line of a hunk.
      rows.push({ kind: "meta", text: raw, oldNo: "", newNo: "" });
    } else if (raw.startsWith("+")) {
      newLeft -= 1;
      rows.push({ kind: "add", text: raw, oldNo: "", newNo: String(newNo++) });
    } else if (raw.startsWith("-")) {
      oldLeft -= 1;
      rows.push({ kind: "del", text: raw, oldNo: String(oldNo++), newNo: "" });
    } else {
      oldLeft -= 1;
      newLeft -= 1;
      rows.push({
        kind: "ctx", text: raw,
        oldNo: String(oldNo++), newNo: String(newNo++),
      });
    }
  }
  return rows;
}

