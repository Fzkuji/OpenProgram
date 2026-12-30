/**
 * Pure helper for extracting the exact permission rule pattern(s) that will be
 * persisted when a user picks "Always allow" or "Allow this conversation".
 *
 * Strictly grounded — never fabricates wildcard shell rules on the client:
 * 1. Explicit `keptRules` from the wait payload (including explicit `[]`, which
 *    signals no persisted rule such as `SITE_ASK` website grants).
 * 2. Exact rule block emitted by `openprogram/runtime/permissions/approvals/card_text.py`
 *    inside `reason` / `reasonZh`, stripping the duplicated boilerplate paragraph
 *    so the card shows prose cleanly in the body and monospace rules by the action.
 * 3. Deterministic exact-target rules only for single-path/URL tools whose
 *    backend `exact_rule_for_call` + `rule_to_string` is unambiguous
 *    (`read`/`write`/`edit`/`web_fetch`), skipping `SITE_ASK` website rules.
 */
import { unwrapToolSearch } from "@/components/chat/messages/execution/tool-presentation";
import { askedTool } from "./approval-display-text";

const KEPT_RULES_HEADERS = [
  "Allowed for this conversation or always, this is what is no longer asked about:\n",
  "选择“允许此对话”或“始终允许”后，不再询问的是：\n",
] as const;

const SITE_ASK_PREFIXES = [
  "Your website rules ask first:",
  "网站规则要求先询问：",
] as const;

const PATH_TOOLS = new Set(["read", "write", "edit", "read_file", "write_file", "edit_file"]);
const URL_TOOLS = new Set(["web_fetch"]);
const WILDCARD_RE = /([*?[])/g;

/** Mirrors `openprogram/runtime/permissions/rule.py` `_literal` followed by
 *  `rule_to_string` `_escape` (`\\`, `\(`, `\)`). */
export function formatRulePatternLiteral(value: string): string {
  return value
    .replace(WILDCARD_RE, "[$1]")
    .replace(/\\/g, "\\\\")
    .replace(/\(/g, "\\(")
    .replace(/\)/g, "\\)");
}

function cleanRuleLine(raw: string): string {
  return raw.replace(/\x1e/g, ", ").trim();
}

function dedupeRules(rules: readonly string[]): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  for (const raw of rules) {
    const cleaned = cleanRuleLine(raw);
    if (!cleaned || seen.has(cleaned)) continue;
    seen.add(cleaned);
    out.push(cleaned);
  }
  return out;
}

function isSiteAskReason(reason: string | undefined): boolean {
  if (!reason) return false;
  return SITE_ASK_PREFIXES.some((prefix) => reason.includes(prefix));
}

/** Extract backend `card_text.py` kept-rules section from `reason` and return
 *  both the extracted rules and the remaining prose reason without that block. */
function splitReasonKeptRules(reason: string | undefined): {
  extracted: string[];
  remainingReason: string | undefined;
} {
  if (!reason) return { extracted: [], remainingReason: reason };
  const paragraphs = reason.split("\n\n");
  const extracted: string[] = [];
  const keptParagraphs: string[] = [];

  for (const para of paragraphs) {
    const header = KEPT_RULES_HEADERS.find((prefix) => para.startsWith(prefix));
    if (header) {
      const body = para.slice(header.length);
      for (const line of body.split("\n")) {
        const cleaned = cleanRuleLine(line);
        if (cleaned) extracted.push(cleaned);
      }
    } else {
      keptParagraphs.push(para);
    }
  }

  const remaining = keptParagraphs.join("\n\n").trim();
  return {
    extracted: dedupeRules(extracted),
    remainingReason: remaining || undefined,
  };
}

/** Derive an exact rule ONLY for tools whose backend `exact_rule_for_call` is
 *  a deterministic `tool(literalTarget)`. Matches `rule.py:338` (`path` before
 *  `file_path`) and `rule.py:55` (`_URL_TOOLS = {"web_fetch"}`). */
function deterministicExactRule(
  rawTool: string | undefined,
  rawArgs: Record<string, unknown> | undefined,
): string | null {
  if (!rawTool || !rawArgs) return null;
  const { tool: asked, outsideSandbox } = askedTool(rawTool);
  if (outsideSandbox) return null;
  const unwrapped = unwrapToolSearch(asked, rawArgs);
  const tool = unwrapped.name.trim();
  const low = tool.toLowerCase();
  const args = unwrapped.args;

  if (PATH_TOOLS.has(low)) {
    const rawPath = typeof args.path === "string" && args.path.trim()
      ? args.path.trim()
      : typeof args.file_path === "string" && args.file_path.trim()
        ? args.file_path.trim()
        : "";
    if (!rawPath) return null;
    return `${tool}(${formatRulePatternLiteral(rawPath)})`;
  }
  if (URL_TOOLS.has(low)) {
    const rawUrl = typeof args.url === "string" ? args.url.trim() : "";
    if (!rawUrl) return null;
    return `${tool}(${formatRulePatternLiteral(rawUrl)})`;
  }
  return null;
}

export interface ApprovalRulePreview {
  /** Exact permission rule strings that will be saved, or empty if none apply. */
  rules: string[];
  /** Prose reason with the raw backend kept-rules paragraph removed when surfaced separately. */
  displayReason: string | undefined;
}

export function extractApprovalRulePreview(input: {
  tool?: string;
  args?: Record<string, unknown>;
  allowedScopes?: readonly string[];
  keptRules?: readonly string[];
  reason?: string;
}): ApprovalRulePreview {
  const hasPersistentScope = Boolean(
    input.allowedScopes?.some((scope) => scope === "always" || scope === "session"),
  );
  if (!hasPersistentScope) {
    return { rules: [], displayReason: input.reason };
  }

  const fromReason = splitReasonKeptRules(input.reason);
  // Respect an explicit `keptRules` array from the wait payload — including `[]`
  // (e.g. SITE_ASK or one-shot waits that explicitly persist no permission rule).
  if (Array.isArray(input.keptRules)) {
    const explicit = dedupeRules(input.keptRules);
    return {
      rules: explicit,
      displayReason: explicit.length > 0 ? fromReason.remainingReason : input.reason,
    };
  }
  if (fromReason.extracted.length > 0) {
    return { rules: fromReason.extracted, displayReason: fromReason.remainingReason };
  }
  if (isSiteAskReason(input.reason)) {
    return { rules: [], displayReason: input.reason };
  }

  const exact = deterministicExactRule(input.tool, input.args);
  return {
    rules: exact ? [exact] : [],
    displayReason: input.reason,
  };
}
