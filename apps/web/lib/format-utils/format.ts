// Pure formatting helpers: HTML escaping, token counts and the usage footer
// label.
import type { Text } from "../i18n/format";

/** HTML-escape arbitrary text for safe interpolation into innerHTML. */
export function escHtml(s: unknown): string {
  const str = typeof s === "string" ? s : String(s ?? "");
  // Use a detached element so the browser's text-to-HTML serializer
  // does the escaping (matches legacy behavior exactly).
  if (typeof document !== "undefined") {
    const div = document.createElement("div");
    div.textContent = str;
    return div.innerHTML;
  }
  // SSR fallback: do the standard 5-char escape manually.
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** Escape a string for use inside an HTML attribute value. */
export function escAttr(s: unknown): string {
  const str = typeof s === "string" ? s : String(s ?? "");
  return str
    .replace(/&/g, "&amp;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

/** Compact token count → "1.2k" / "3.4m" / raw integer string. */
export function fmtTokenNum(n: number): string {
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(1) + "m";
  if (n >= 1_000) return (n / 1_000).toFixed(1) + "k";
  return String(n);
}

// ===== Usage footer =====

export interface Usage {
  service_tiers?: string[];
  input_tokens?: number;
  output_tokens?: number;
  cache_read?: number;
  cache_create?: number;
}

interface UsageText {
  text: string;
  tooltip: string;
}

/** Build the compact "X in · Y out" string + tooltip from a usage record.
 * The backend already normalizes `input_tokens` to "new" tokens for every
 * provider. Returns `null` when usage is empty. */
function buildUsageText(usage: Usage | null | undefined, text: Text): UsageText | null {
  // 只在 usage 完全没有时不渲染. 全零也照样显示 ("0 in · 0 out") —
  // 一个会话有 zustand store entry 就说明它接过 broadcast (哪怕值是 0,
  // 比如失败 turn 之后), 用户至少能看到统计区是活的, 不会怀疑功能挂了.
  if (!usage) {
    return null;
  }
  const said = (count: number, en: string, zh: string) => `${fmtTokenNum(count)} ${text(en, zh)}`;
  const base = usage.input_tokens || 0;
  const cached = usage.cache_read || 0;
  const cacheWrite = usage.cache_create || 0;
  const total = base + cached + cacheWrite;
  const outTok = usage.output_tokens || 0;

  // pill 表面: 有 cache 数据时显示更丰富一档. 没 cache 就退回到
  // "X in · Y out" 短版本. tooltip 永远是完整 breakdown.
  const parts: string[] = [];
  if (cached > 0 || cacheWrite > 0) {
    parts.push(said(base, "in", "输入"));
    if (cached > 0) parts.push(said(cached, "cache", "缓存"));
    if (cacheWrite > 0) parts.push(said(cacheWrite, "write", "写入"));
    parts.push(said(outTok, "out", "输出"));
  } else {
    parts.push(said(total, "in", "输入"));
    parts.push(said(outTok, "out", "输出"));
  }
  const short = parts.join(" · ");

  // tooltip: 完整 breakdown + 模型名 (如果有)
  const detail: string[] = [];
  if (base > 0) detail.push(said(base, "base in", "基础输入"));
  if (cached > 0) detail.push(said(cached, "cache hit", "缓存命中"));
  if (cacheWrite > 0) detail.push(said(cacheWrite, "cache write", "缓存写入"));
  detail.push(said(outTok, "out", "输出"));
  return { text: short, tooltip: detail.join(" · ") };
}

/** Render the usage label HTML used in the message footer. */
export function formatUsageFooterLabel(usage: Usage | null | undefined, text: Text): string {
  const result = buildUsageText(usage, text);
  if (!result) return "";
  const tiers = usage?.service_tiers || [];
  const counts = [
    [text("Fast served", "快速服务"), tiers.filter((t) => t === "priority" || t === "fast").length],
    [text("Standard served", "标准服务"), tiers.filter((t) => t === "default").length],
    [text("Speed unconfirmed", "速度未确认"), tiers.filter((t) => t === "unreported").length],
  ].filter(([, count]) => Number(count) > 0).map(([label, count]) => `${label}: ${count}`);
  if (counts.length) result.text += " · " + counts.join(" · ");
  const tip = ' title="' + escAttr(result.tooltip) + '"';
  return (
    '<span class="usage-footer-label"' +
    tip +
    ">" +
    escHtml(result.text) +
    "</span>"
  );
}
