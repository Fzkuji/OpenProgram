/**
 * Pure parser for CLM-Epoch v2 6-zone XML compaction summaries produced by
 * `openprogram/runtime/context/compaction/epoch.py#render_epoch_v2`.
 *
 * Plain TypeScript with zero React/DOM/`@/` imports so unit tests can import
 * it directly. Classic v1 plain-Markdown summaries return `null` so
 * `CompactionCard` keeps rendering them byte-identically.
 */

export interface ClmDirective {
  id: string;
  text: string;
}

export interface ClmPinnedItem {
  node: string;
  role: string;
  tool?: string;
  speaker?: string;
  authority?: string;
  label?: string;
  lines?: string;
  truncated?: boolean;
  excerpt: string;
}

export interface ClmArchivedEpoch {
  id: string;
  meta?: string;
  topic: string;
  raw: string;
}

export interface ParsedClmEpoch {
  epochId: string;
  epochSeq: number;
  mode: string;
  coveredTurns: string;
  tokensSaved: number;
  headerNote: string;
  directives: ClmDirective[];
  pinnedEvidence: ClmPinnedItem[];
  workingContext: string;
  restoredState: string;
  archivedEpochs: ClmArchivedEpoch[];
}

const ZONE_DETECT_RE = /<(?:verified-owner-directives|pinned-evidence|working-context|restored-state|epoch-archive-index|archived-epochs)\b/;
const HEADER_RE = /<epoch-header\b([^>]*)>([\s\S]*?)<\/epoch-header>/;
const ATTR_RE = /([a-zA-Z0-9_-]+)\s*=\s*"([^"]*)"/g;
const LEADING_HTML_COMMENTS_RE = /^(?:\s*<!--[\s\S]*?-->\s*)+/;
const PIN_RE = /<pin\b([^>]*)>([\s\S]*?)<\/pin>/g;
const ARCHIVE_ENTRY_RE = /^-\s+([^\s(]+)\s*(?:\(([^)]*)\))?\s*:\s*(.*)$/;

function unescapeXml(value: string): string {
  return value
    .replace(/&quot;/g, '"')
    .replace(/&apos;|&#39;/g, "'")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&");
}

function parseAttrs(raw: string): Record<string, string> {
  const attrs: Record<string, string> = {};
  ATTR_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = ATTR_RE.exec(raw)) !== null) {
    attrs[match[1]] = unescapeXml(match[2]);
  }
  return attrs;
}

function extractZone(content: string, tag: string): string | null {
  const re = new RegExp(`<${tag}\\b[^>]*>([\\s\\S]*?)<\\/${tag}>`);
  const match = re.exec(content);
  if (!match) return null;
  return match[1].replace(LEADING_HTML_COMMENTS_RE, "").trim();
}

function isNoneBody(body: string | null): boolean {
  if (!body) return true;
  const trimmed = body.trim();
  return !trimmed || trimmed === "(none)";
}

function parseDirectives(body: string | null): ClmDirective[] {
  if (isNoneBody(body)) return [];
  const items: ClmDirective[] = [];
  for (const rawLine of body!.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line === "(none)") continue;
    if (line.startsWith("{")) {
      try {
        const parsed = JSON.parse(line) as { id?: unknown; text?: unknown };
        const text = typeof parsed.text === "string" ? parsed.text.trim() : "";
        if (text) {
          items.push({
            id: typeof parsed.id === "string" ? parsed.id : "",
            text,
          });
          continue;
        }
      } catch {
        // Fall through to raw text line.
      }
    }
    items.push({ id: "", text: line });
  }
  return items;
}

function parsePinnedEvidence(body: string | null): ClmPinnedItem[] {
  if (isNoneBody(body)) return [];
  const items: ClmPinnedItem[] = [];
  PIN_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = PIN_RE.exec(body!)) !== null) {
    const attrs = parseAttrs(match[1]);
    const excerpt = match[2].trim();
    items.push({
      node: attrs.node || "",
      role: attrs.role || "unknown",
      ...(attrs.tool ? { tool: attrs.tool } : {}),
      ...(attrs.speaker ? { speaker: attrs.speaker } : {}),
      ...(attrs.authority ? { authority: attrs.authority } : {}),
      ...(attrs.label ? { label: attrs.label } : {}),
      ...(attrs.lines ? { lines: attrs.lines } : {}),
      ...(attrs.truncated === "true" ? { truncated: true } : {}),
      excerpt,
    });
  }
  return items;
}

function parseArchivedEpochs(body: string | null): ClmArchivedEpoch[] {
  if (isNoneBody(body)) return [];
  const items: ClmArchivedEpoch[] = [];
  for (const rawLine of body!.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line === "(none)") continue;
    if (line.startsWith("Earlier archived epochs")) continue;
    const match = ARCHIVE_ENTRY_RE.exec(line);
    if (match) {
      items.push({
        id: match[1].trim(),
        ...(match[2]?.trim() ? { meta: match[2].trim() } : {}),
        topic: match[3].trim(),
        raw: line,
      });
    } else if (line.startsWith("- ")) {
      items.push({ id: "", topic: line.slice(2).trim(), raw: line });
    }
  }
  return items;
}

/** Format token counts compactly for compaction pills ("24.5k", "820"). */
export function formatCompactTokens(tokens: number): string {
  if (!Number.isFinite(tokens) || tokens <= 0) return "0";
  if (tokens >= 1000) return `${(tokens / 1000).toFixed(tokens >= 10_000 ? 1 : 1)}k`;
  return String(Math.round(tokens));
}

/**
 * Parse a CLM-Epoch v2 6-zone XML summary string into structured sections.
 * Returns `null` for classic v1 plain-Markdown summaries.
 */
export function parseClmEpochSummary(content: string): ParsedClmEpoch | null {
  if (!content || !content.includes("<epoch-header") || !ZONE_DETECT_RE.test(content)) {
    return null;
  }
  const headerMatch = HEADER_RE.exec(content);
  if (!headerMatch) return null;

  const headerAttrs = parseAttrs(headerMatch[1]);
  const epochSeqRaw = Number(headerAttrs.epoch);
  const tokensSavedRaw = Number(headerAttrs["tokens-saved"]);

  const workingRaw = extractZone(content, "working-context");
  const restoredRaw = extractZone(content, "restored-state");
  const archiveRaw = extractZone(content, "epoch-archive-index") ?? extractZone(content, "archived-epochs");

  return {
    epochId: headerAttrs.id || "",
    epochSeq: Number.isFinite(epochSeqRaw) && epochSeqRaw > 0 ? Math.floor(epochSeqRaw) : 1,
    mode: headerAttrs.mode || "clm_epoch",
    coveredTurns: headerAttrs["covered-turns"] || "",
    tokensSaved: Number.isFinite(tokensSavedRaw) && tokensSavedRaw > 0 ? Math.round(tokensSavedRaw) : 0,
    headerNote: headerMatch[2].replace(LEADING_HTML_COMMENTS_RE, "").trim(),
    directives: parseDirectives(extractZone(content, "verified-owner-directives")),
    pinnedEvidence: parsePinnedEvidence(extractZone(content, "pinned-evidence")),
    workingContext: isNoneBody(workingRaw) ? "" : workingRaw!,
    restoredState: isNoneBody(restoredRaw) ? "" : restoredRaw!,
    archivedEpochs: parseArchivedEpochs(archiveRaw),
  };
}
