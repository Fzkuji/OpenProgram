/** Helpers for inline JSON tree editing and JSONPath formatting. */

export type JsonPathSegment = string | number;

/** Parse an inline cell input into a JSON primitive (boolean, null, finite number,
 *  quoted JSON string, or trimmed fallback string). */
export function parseJsonInput(raw: string): unknown {
  const trimmed = raw.trim();
  if (trimmed === "true") return true;
  if (trimmed === "false") return false;
  if (trimmed === "null") return null;
  if (/^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/.test(trimmed)) {
    const n = Number(trimmed);
    if (Number.isFinite(n)) return n;
  }
  if (trimmed.startsWith('"') && trimmed.endsWith('"') && trimmed.length >= 2) {
    try {
      const parsed = JSON.parse(trimmed);
      if (typeof parsed === "string") return parsed;
    } catch {
      // Fall through to raw string.
    }
  }
  return raw;
}

/** Return a shallow-cloned copy of `root` with the value at `path` replaced. */
export function setJsonValueAtPath(
  root: unknown,
  path: readonly JsonPathSegment[],
  nextValue: unknown,
): unknown {
  if (path.length === 0) return nextValue;
  const [head, ...rest] = path;
  if (Array.isArray(root) && typeof head === "number" && head >= 0 && head < root.length) {
    const copy = root.slice();
    copy[head] = setJsonValueAtPath(root[head], rest, nextValue);
    return copy;
  }
  if (root && typeof root === "object" && !Array.isArray(root)) {
    const key = String(head);
    const record = root as Record<string, unknown>;
    return {
      ...record,
      [key]: setJsonValueAtPath(record[key], rest, nextValue),
    };
  }
  return root;
}

/** Format a JSONPath expression (`$.items[0].name`) for Copy Path actions. */
export function formatJsonPath(path: readonly JsonPathSegment[]): string {
  let out = "$";
  for (const seg of path) {
    if (typeof seg === "number") {
      out += `[${seg}]`;
    } else if (/^[A-Za-z_$][A-Za-z0-9_$]*$/.test(seg)) {
      out += `.${seg}`;
    } else {
      out += `[${JSON.stringify(seg)}]`;
    }
  }
  return out;
}
