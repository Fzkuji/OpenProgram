/**
 * Standalone Codex `::directive{key="value" ...}` status chips for chat bubbles.
 *
 * Extracted before `renderMd` (strictly outside fenced code blocks) so raw
 * syntax never leaks and `codex-directives.ts` does not drop metadata-only
 * directives like `::git-stage` / `::git-commit` / `::git-push`. Replaced
 * after `renderMd` with strictly HTML-escaped status pill markup so
 * `sanitizeHtml`'s strict class allowlist stays untouched.
 *
 * `::code-comment{...}` is left for `lib/markdown/codex-directives.ts`.
 */
import { fileName, folderName } from "../../files/prose-file-paths.ts";
import { translateText } from "../../i18n/index.ts";

export interface ExtractedDirective {
  placeholder: string;
  name: string;
  attrs: Record<string, string>;
}

const FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})/;
const DIRECTIVE_LINE = /^ {0,3}::([a-z][a-z0-9-]*)(?:\{((?:\\.|"(?:\\.|[^"\\])*"|[^}\n])*)\})?[ \t]*$/;
const ATTR = /([A-Za-z_][\w-]*)=(?:"((?:\\.|[^"\\])*)"|([^\s}]+))/g;

type DirectiveTone = "success" | "info" | "neutral";

const KNOWN_DIRECTIVES: Record<string, { label: () => string; tone: DirectiveTone }> = {
  "browser-complete": { label: () => translateText("Browser check complete", "浏览器检查已完成"), tone: "success" },
  "git-stage": { label: () => translateText("Staged changes", "已暂存更改"), tone: "info" },
  "git-commit": { label: () => translateText("Committed changes", "已提交更改"), tone: "success" },
  "git-push": { label: () => translateText("Pushed", "已推送"), tone: "success" },
  "created-thread": { label: () => translateText("Created thread", "已创建线程"), tone: "neutral" },
};

const TONE_ICONS: Record<DirectiveTone, string> = {
  success:
    '<svg class="md-directive-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    + '<circle cx="8" cy="8" r="6"/><path d="m5.5 8 1.75 1.75L10.75 6.25"/></svg>',
  info:
    '<svg class="md-directive-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    + '<circle cx="8" cy="8" r="6"/><path d="M8 7.25v3.5M8 5.25h.01"/></svg>',
  neutral:
    '<svg class="md-directive-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    + '<circle cx="8" cy="8" r="2.25"/></svg>',
};

function parseAttrs(src: string): Record<string, string> {
  const attrs: Record<string, string> = {};
  for (const match of src.matchAll(ATTR)) {
    attrs[match[1]] = match[2] !== undefined ? match[2].replace(/\\(.)/g, "$1") : match[3];
  }
  return attrs;
}

function escapeHtml(s: string): string {
  return s.replace(
    /[&<>"']/g,
    (c) =>
      ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      })[c] as string,
  );
}

function humanizeName(name: string): string {
  const words = name.replace(/-/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : name;
}

/** Replace standalone `::name{...}` lines (outside fenced code blocks) with
 *  collision-free placeholders for post-sanitize chip rendering. */
export function extractDirectives(src: string): { text: string; directives: ExtractedDirective[] } {
  if (!src.includes("::")) return { text: src, directives: [] };

  let prefix = "OPCODEXDIR";
  while (src.includes(prefix)) prefix += "X";

  const lines = src.split("\n");
  const out: string[] = [];
  const directives: ExtractedDirective[] = [];
  let fenceChar = "";
  let fenceLen = 0;

  for (const line of lines) {
    if (fenceChar) {
      out.push(line);
      const trimmed = line.trim();
      if (
        trimmed.length >= fenceLen &&
        trimmed.startsWith(fenceChar.repeat(fenceLen)) &&
        new RegExp(`^\\${fenceChar}{${fenceLen},}\\s*$`).test(trimmed)
      ) {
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
    const match = DIRECTIVE_LINE.exec(line);
    if (!match) {
      out.push(line);
      continue;
    }
    const name = match[1];
    const hasBraces = match[2] !== undefined;
    // Leave `::code-comment{...}` to lib/markdown/codex-directives.ts, and
    // leave unknown brace-less lines like `::before` untouched as prose.
    if (name === "code-comment" || (!hasBraces && !Object.prototype.hasOwnProperty.call(KNOWN_DIRECTIVES, name))) {
      out.push(line);
      continue;
    }
    const placeholder = `${prefix}${directives.length}Z`;
    directives.push({
      placeholder,
      name,
      attrs: hasBraces ? parseAttrs(match[2]) : {},
    });
    out.push("", placeholder, "");
  }

  if (directives.length === 0) return { text: src, directives: [] };
  return { text: out.join("\n"), directives };
}

function renderDirectiveChip(directive: ExtractedDirective): string {
  const { name, attrs } = directive;
  const known = Object.prototype.hasOwnProperty.call(KNOWN_DIRECTIVES, name)
    ? KNOWN_DIRECTIVES[name]
    : undefined;
  const title = attrs.title?.trim();
  const branch = attrs.branch?.trim();
  const cwd = attrs.cwd?.trim();
  const file = attrs.file?.trim();
  const id = attrs.id?.trim();

  if (!known && !title && !branch && !cwd && !file && !id) {
    return "";
  }

  const label = title || known?.label() || humanizeName(name);
  const details: string[] = [];
  if (branch) details.push(branch);
  if (cwd) details.push(folderName(cwd) || cwd);
  else if (file) details.push(fileName(file));
  if (!branch && !cwd && !file && id && name === "created-thread") details.push(id);
  const detailText = details.join(" · ");
  const tone: DirectiveTone = known?.tone ?? "neutral";
  const tooltip = cwd || file || "";

  const detailHtml = detailText
    ? `<span class="md-directive-detail">${escapeHtml(detailText)}</span>`
    : "";
  const titleAttr = tooltip ? ` title="${escapeHtml(tooltip)}"` : "";
  const safeName = /^[a-z][a-z0-9-]*$/.test(name) ? name : "directive";

  return `<div class="md-directive-row"><span class="md-directive" data-directive="${safeName}" data-tone="${tone}"${titleAttr}>`
    + TONE_ICONS[tone]
    + `<span class="md-directive-label">${escapeHtml(label)}</span>`
    + detailHtml
    + `</span></div>`;
}

/** Swap extracted directive placeholders for escaped status chips. */
export function withDirectives(html: string, directives: ExtractedDirective[]): string {
  if (directives.length === 0) return html;
  let out = html;
  for (const directive of directives) {
    const chip = renderDirectiveChip(directive);
    const escapedToken = directive.placeholder.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const wrapped = new RegExp(`<p>\\s*${escapedToken}\\s*<\\/p>`, "g");
    if (wrapped.test(out)) {
      out = out.replace(wrapped, () => chip);
    } else {
      out = out.replaceAll(directive.placeholder, () => chip);
    }
  }
  return out;
}
