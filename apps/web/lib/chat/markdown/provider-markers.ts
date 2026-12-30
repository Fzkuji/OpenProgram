/**
 * Strip model-emitted Private Use Area control markers (OpenAI Responses /
 * Codex web-search citations and UI envelopes like `\ue200cite\ue202...\ue201`
 * or `\ue200visualize\ue202{...}\ue201`) from prose before rendering or copying,
 * while preserving fenced code blocks, inline code spans, and stored text used
 * for prompt-cache replay.
 */

const HAS_PUA_MARKER = /[\ue200-\ue206]/;
const FENCE_OPEN = /^[ ]{0,3}(`{3,}|~{3,})/;

// Complete `\ue200<tag>(?:\ue202<payload>)?\ue201` envelopes.
const COMPLETE_ENVELOPE = /\ue200([a-z0-9_-]+)(?:\ue202([^\ue201]*))?\ue201/gi;
// Incomplete trailing envelope at the end of a streaming chunk before `\ue201` arrives.
const TRAILING_OPEN_ENVELOPE = /\ue200(?:[a-z0-9_-]*(?:\ue202[^\ue201]*)?)?$/i;
// Standalone PUA highlight/turn delimiters occasionally emitted around cited spans.
const STRAY_PUA = /[\ue203\ue204\ue206]/g;

function replaceEnvelope(_match: string, rawTag: string, payload: string | undefined): string {
  const tag = rawTag.toLowerCase();
  // `\ue200entity\ue202["type","Display Name",...]\ue201` wraps a human noun;
  // keep its display name so stripping the envelope never drops words.
  if (tag === "entity" && payload) {
    try {
      const parsed = JSON.parse(payload);
      if (Array.isArray(parsed) && typeof parsed[1] === "string") {
        return parsed[1];
      }
    } catch {
      /* malformed entity payload: fall through and drop the raw marker */
    }
  }
  return "";
}

function stripSegment(segment: string, isTrailing: boolean): string {
  if (!HAS_PUA_MARKER.test(segment)) return segment;
  let cleaned = segment.replace(COMPLETE_ENVELOPE, replaceEnvelope);
  if (isTrailing) {
    cleaned = cleaned.replace(TRAILING_OPEN_ENVELOPE, "");
  }
  cleaned = cleaned.replace(STRAY_PUA, "");
  return cleaned;
}

function findClosingTicks(line: string, start: number, count: number): number {
  let i = start;
  while (i < line.length) {
    if (line[i] === "`") {
      let run = 1;
      while (line[i + run] === "`") run++;
      if (run === count) return i;
      i += run;
      continue;
    }
    i++;
  }
  return -1;
}

function stripLine(line: string, isLastLine: boolean): string {
  if (!HAS_PUA_MARKER.test(line)) return line;
  let out = "";
  let i = 0;
  let segStart = 0;
  while (i < line.length) {
    if (line[i] === "`") {
      let ticks = 1;
      while (line[i + ticks] === "`") ticks++;
      const close = findClosingTicks(line, i + ticks, ticks);
      if (close !== -1) {
        if (i > segStart) out += stripSegment(line.slice(segStart, i), false);
        out += line.slice(i, close + ticks);
        i = close + ticks;
        segStart = i;
        continue;
      }
      i += ticks;
      continue;
    }
    i++;
  }
  if (segStart < line.length) {
    out += stripSegment(line.slice(segStart), isLastLine);
  }
  return out;
}

function isFenceClose(line: string, fenceChar: string, fenceLen: number): boolean {
  const trimmed = line.trim();
  if (trimmed.length < fenceLen) return false;
  for (let i = 0; i < trimmed.length; i++) {
    if (trimmed[i] !== fenceChar) return false;
  }
  return true;
}

/** Remove OpenAI PUA citation/control markers outside fenced and inline code. */
export function stripProviderMarkers(src: string): string {
  if (!src || !HAS_PUA_MARKER.test(src)) return src;
  const lines = src.split("\n");
  const out: string[] = [];
  let fenceChar = "";
  let fenceLen = 0;

  for (let idx = 0; idx < lines.length; idx++) {
    const line = lines[idx];
    if (fenceChar) {
      out.push(line);
      if (isFenceClose(line, fenceChar, fenceLen)) {
        fenceChar = "";
        fenceLen = 0;
      }
      continue;
    }
    const open = FENCE_OPEN.exec(line);
    if (open) {
      fenceChar = open[1][0];
      fenceLen = open[1].length;
      out.push(line);
      continue;
    }
    out.push(stripLine(line, idx === lines.length - 1));
  }
  return out.join("\n");
}
