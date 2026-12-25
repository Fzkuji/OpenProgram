import { type ReactNode } from "react"
import { decodeHTMLStrict } from "entities"

import { cn } from "@/lib/utils"

/** Canonical token-bound styling for inline backtick code spans inside UI prose. */
export const INLINE_CODE_CLASS =
  "rounded-xs bg-bg-hover px-1 py-0.5 font-mono text-fs-sm text-text-primary"

/** Decode properly terminated HTML entities (e.g. `&#x20;`, `&amp;`, `&quot;`)
 *  without corrupting bare ampersands in URLs or query strings. */
export function decodeHtmlEntities(text: string): string {
  if (!text) return ""
  if (!text.includes("&")) return text
  return decodeHTMLStrict(text)
}

/** Convert Markdown + HTML-entity text into clean single-line plain text for
 *  chat/session previews, recent-memory snippets, and sidebar summaries. */
export function stripPreviewMarkdown(text: string): string {
  if (!text) return ""

  // Decode HTML entities first so entity spaces (e.g. `&#x20;`, `&nbsp;`) act
  // as regular word boundaries when stripping Markdown syntax.
  let out = decodeHtmlEntities(text).replace(/\r\n?/g, "\n")

  // Protect code-span contents from subsequent emphasis/link stripping.
  const codeSlots: string[] = []
  const stashCode = (inner: string) => {
    const id = codeSlots.push(inner) - 1
    return `\uE000CODE${id}\uE001`
  }

  // Unwrap fenced code blocks (``` or ~~~) while keeping inner code readable.
  out = out.replace(
    /^[ \t]*(`{3,}|~{3,})[^\n]*\n?([\s\S]*?)\n?[ \t]*\1[ \t]*$/gm,
    (_, _fence, inner: string) => stashCode(inner)
  )
  out = out.replace(/^[ \t]*(`{3,}|~{3,})[^\n]*$/gm, "")

  // Multi-backtick and single-backtick inline code spans.
  out = out.replace(/(`+)([^\n]*?)\1/g, (_, _ticks, inner: string) => stashCode(inner.trim()))

  // Images -> alt text; inline and reference links -> link label.
  out = out.replace(/!\[([^\]]*)\]\([^)\n]*\)/g, "$1")
  out = out.replace(/\[([^\]]+)\]\([^)\n]*\)/g, "$1")
  out = out.replace(/\[([^\]]+)\]\[[^\]]*\]/g, "$1")

  // Line-level Markdown prefixes: horizontal rules, blockquotes, headings, lists, task items.
  out = out.replace(/^[ \t]{0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/gm, "")
  out = out.replace(/^[ \t]{0,3}(?:>[ \t]?)+/gm, "")
  out = out.replace(/^[ \t]{0,3}#{1,6}[ \t]+/gm, "")
  out = out.replace(/^[ \t]*(?:[-*+]|\d+[.)])[ \t]+(?:\[[ xX]\][ \t]+)?/gm, "")

  // Emphasis and strikethrough (preserving snake_case identifiers and bare `*` math).
  out = out.replace(/~~([^~\n]+?)~~/g, "$1")
  out = out.replace(/\*\*\*([^\s*](?:[^*\n]*?[^\s*])?)\*\*\*/g, "$1")
  out = out.replace(/\*\*([^\s*](?:[^*\n]*?[^\s*])?)\*\*/g, "$1")
  out = out.replace(/\*([^\s*](?:[^*\n]*?[^\s*])?)\*/g, "$1")
  out = out.replace(/(?<!\w)___([^\s_](?:[^_\n]*?[^\s_])?)___(?!\w)/g, "$1")
  out = out.replace(/(?<!\w)__([^\s_](?:[^_\n]*?[^\s_])?)__(?!\w)/g, "$1")
  out = out.replace(/(?<!\w)_([^\s_](?:[^_\n]*?[^\s_])?)_(?!\w)/g, "$1")

  // Tables: the row under the head goes, and the cells of a row are read as a list.
  out = out.replace(/^[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/gm, (row) => (row.includes("|") ? "" : row))
  out = out.replace(/^[ \t]*\|(.*?)\|?[ \t]*$/gm, (_, row: string) =>
    row.split(/(?<!\\)\|/).map((cell) => cell.trim()).filter(Boolean).join(", "))

  // Unescape backslash-escaped Markdown punctuation.
  out = out.replace(/\\([\\`*_{}[\]()#+\-.!~|])/g, "$1")

  // Restore protected code text and collapse whitespace/NBSP to single spaces.
  if (codeSlots.length > 0) {
    out = out.replace(/\uE000CODE(\d+)\uE001/g, (_, idx: string) => codeSlots[Number(idx)] ?? "")
  }

  return out.replace(/[\s\u00A0]+/g, " ").trim()
}

/** Render single-line `` `code` `` spans in UI descriptions and release notes
 *  as token-styled `<code>` elements instead of raw backticks. */
export function renderInlineCode(source: string, codeClassName?: string): ReactNode {
  const decoded = decodeHtmlEntities(source)
  if (!decoded.includes("`")) return decoded

  const parts = decoded.split(/(`[^`\n]+`)/g)
  const nodes: ReactNode[] = []

  for (let index = 0; index < parts.length; index++) {
    const part = parts[index]
    if (!part) continue
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) {
      nodes.push(
        <code
          key={index}
          data-slot="inline-code"
          className={cn(INLINE_CODE_CLASS, codeClassName)}
        >
          {part.slice(1, -1)}
        </code>
      )
    } else {
      nodes.push(part)
    }
  }

  return nodes.length === 1 ? nodes[0] : nodes
}
