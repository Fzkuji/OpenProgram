/** Lightweight unified diff / git patch parser for previewing `.diff` and `.patch` files. */

export type DiffLineKind = "hunk" | "add" | "del" | "context" | "meta";

export interface DiffLine {
  kind: DiffLineKind;
  oldLine: number | null;
  newLine: number | null;
  text: string;
}

export interface DiffFileSection {
  header: string;
  additions: number;
  deletions: number;
  lines: DiffLine[];
}

export interface ParsedDiff {
  files: DiffFileSection[];
  additions: number;
  deletions: number;
}

const HUNK_RE = /^@@\s+-(\d+)(?:,\d+)?\s+\+(\d+)(?:,\d+)?\s+@@/;

/** Parse unified diff or git patch text into per-file sections with old/new line numbers. */
export function parseUnifiedDiff(source: string): ParsedDiff {
  const rawLines = source.split(/\r?\n/);
  const files: DiffFileSection[] = [];
  let current: DiffFileSection | null = null;
  let oldNum = 0;
  let newNum = 0;
  let inHunk = false;
  let totalAdditions = 0;
  let totalDeletions = 0;

  const ensureFile = (header: string): DiffFileSection => {
    if (!current || current.lines.length > 0) {
      current = { header, additions: 0, deletions: 0, lines: [] };
      files.push(current);
    } else if (header) {
      current.header = header;
    }
    return current;
  };

  for (const line of rawLines) {
    if (line.startsWith("diff --git ")) {
      const m = /^diff --git a\/(.+?)\s+b\/(.+)$/.exec(line);
      current = { header: m ? m[2] : line.slice("diff --git ".length), additions: 0, deletions: 0, lines: [] };
      files.push(current);
      inHunk = false;
      continue;
    }
    if (line.startsWith("+++ ")) {
      const name = line.slice(4).trim().replace(/^b\//, "");
      if (!current) ensureFile(name === "/dev/null" ? "deleted" : name);
      else if (name && name !== "/dev/null") current.header = name;
      inHunk = false;
      continue;
    }
    if (line.startsWith("--- ") || line.startsWith("index ") || line.startsWith("new file mode") || line.startsWith("deleted file mode")) {
      if (!current) ensureFile("Patch");
      inHunk = false;
      continue;
    }
    const hunkMatch = HUNK_RE.exec(line);
    if (hunkMatch) {
      const target = current ?? ensureFile("Patch");
      oldNum = Number(hunkMatch[1]);
      newNum = Number(hunkMatch[2]);
      inHunk = true;
      target.lines.push({ kind: "hunk", oldLine: null, newLine: null, text: line });
      continue;
    }
    if (inHunk && current) {
      if (line.startsWith("+")) {
        current.additions++;
        totalAdditions++;
        current.lines.push({ kind: "add", oldLine: null, newLine: newNum++, text: line.slice(1) });
        continue;
      }
      if (line.startsWith("-")) {
        current.deletions++;
        totalDeletions++;
        current.lines.push({ kind: "del", oldLine: oldNum++, newLine: null, text: line.slice(1) });
        continue;
      }
      if (line.startsWith("\\ No newline")) {
        current.lines.push({ kind: "meta", oldLine: null, newLine: null, text: line });
        continue;
      }
      if (line.startsWith(" ") || line === "") {
        current.lines.push({
          kind: "context",
          oldLine: oldNum++,
          newLine: newNum++,
          text: line.startsWith(" ") ? line.slice(1) : "",
        });
        continue;
      }
    }
    if (line.trim()) {
      const target = current ?? ensureFile("Patch");
      inHunk = false;
      target.lines.push({ kind: "meta", oldLine: null, newLine: null, text: line });
    }
  }

  return { files, additions: totalAdditions, deletions: totalDeletions };
}
