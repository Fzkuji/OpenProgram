import chalk from 'chalk';
import { Marked, type Token, type Tokens } from 'marked';
import stripAnsi from 'strip-ansi';
import { applyTextStyles, colorize } from '../runtime/ink/colorize.js';
import { stringWidth } from '../runtime/ink/stringWidth.js';
import { widestLine } from '../runtime/ink/widest-line.js';
import { wrapAnsi } from '../runtime/ink/wrapAnsi.js';
import { fitCells } from '../theme/paint.js';
import { getTheme, type ColorTheme } from '../theme/themes.js';
import { highlightCode } from './syntax.js';

export interface MarkdownOptions {
  /** Available content column width. Defaults to terminal columns - 4. */
  width?: number;
  /** Active palette. Defaults to dark theme. */
  colors?: ColorTheme;
}

interface InternalOptions {
  width: number;
  colors: ColorTheme;
  unclosedFence?: boolean;
}

/**
 * GFM lexer that disables single-tilde strikethrough (`~100` stays literal
 * instead of striking through), requiring `~~...~~` as Pi/Claude Code do.
 */
const mdLexer = new Marked({ gfm: true, breaks: false });
mdLexer.use({
  tokenizer: {
    del(src: string) {
      if (!src.startsWith('~~')) {
        // Return a literal text token so single tildes like ~100ms never strike through.
        return { type: 'text', raw: src[0]!, text: src[0]! } as unknown as Tokens.Del;
      }
      return false;
    },
  },
});

const defaultWidth = (): number =>
  Math.max(20, (process.stdout.columns ?? 80) - 4);

const fg = (text: string, color: string | undefined): string =>
  colorize(text, color, 'foreground');

const bg = (text: string, color: string | undefined): string =>
  colorize(text, color, 'background');

const oscLink = (label: string, href: string): string => {
  if (!/^https?:\/\//i.test(href)) return label;
  return `\x1b]8;;${href}\x07${label}\x1b]8;;\x07`;
};

function padAlignedCells(
  text: string,
  targetWidth: number,
  align?: 'left' | 'center' | 'right' | null,
): string {
  const w = stringWidth(stripAnsi(text));
  if (w >= targetWidth) return text;
  const gap = targetWidth - w;
  if (align === 'right') return ' '.repeat(gap) + text;
  if (align === 'center') {
    const left = Math.floor(gap / 2);
    return ' '.repeat(left) + text + ' '.repeat(gap - left);
  }
  return text + ' '.repeat(gap);
}

function renderInline(tokens: Token[] | undefined, colors: ColorTheme): string {
  if (!tokens || tokens.length === 0) return '';
  let out = '';
  for (const tok of tokens) {
    switch (tok.type) {
      case 'text': {
        const t = tok as Tokens.Text;
        out += t.tokens ? renderInline(t.tokens, colors) : t.text;
        break;
      }
      case 'escape':
        out += (tok as Tokens.Escape).text;
        break;
      case 'strong':
        out += chalk.bold(renderInline((tok as Tokens.Strong).tokens, colors));
        break;
      case 'em':
        out += chalk.italic(renderInline((tok as Tokens.Em).tokens, colors));
        break;
      case 'del':
        out += chalk.strikethrough(renderInline((tok as Tokens.Del).tokens, colors));
        break;
      case 'codespan': {
        const code = (tok as Tokens.Codespan).text;
        out += bg(fg(code, colors.markdown.inlineCodeFg), colors.markdown.inlineCodeBg);
        break;
      }
      case 'link': {
        const link = tok as Tokens.Link;
        const label = renderInline(link.tokens, colors) || link.href;
        const styled = applyTextStyles(label, {
          color: colors.markdown.link,
          underline: true,
        });
        const linked = oscLink(styled, link.href);
        const plainLabel = stripAnsi(label);
        if (link.href && plainLabel !== link.href && !plainLabel.includes(link.href)) {
          out += `${linked} ${fg(`(${link.href})`, colors.muted)}`;
        } else {
          out += linked;
        }
        break;
      }
      case 'image': {
        const img = tok as Tokens.Image;
        out += fg(`[image: ${img.text || img.href}]`, colors.muted);
        break;
      }
      case 'br':
        out += '\n';
        break;
      case 'html':
        out += (tok as Tokens.HTML).text;
        break;
      default: {
        const anyTok = tok as { tokens?: Token[]; text?: string; raw?: string };
        if (anyTok.tokens) out += renderInline(anyTok.tokens, colors);
        else out += anyTok.text ?? anyTok.raw ?? '';
      }
    }
  }
  return out;
}

function renderHeading(token: Tokens.Heading, opts: InternalOptions): string {
  const { width, colors } = opts;
  const content = renderInline(token.tokens, colors);
  if (token.depth === 1) {
    const wrapped = wrapAnsi(content, width, { hard: true, trim: false });
    const styled = wrapped
      .split('\n')
      .map((line) => chalk.bold(fg(line, colors.markdown.heading)))
      .join('\n');
    const ruleW = Math.max(3, Math.min(width, widestLine(stripAnsi(wrapped)) + 2));
    return `${styled}\n${fg('─'.repeat(ruleW), colors.markdown.headingRule)}`;
  }
  if (token.depth === 2) {
    const wrapped = wrapAnsi(content, width, { hard: true, trim: false });
    return wrapped
      .split('\n')
      .map((line) => chalk.bold(fg(line, colors.markdown.heading)))
      .join('\n');
  }
  const prefix = `${'#'.repeat(token.depth)} `;
  const prefixW = prefix.length;
  const bodyW = Math.max(4, width - prefixW);
  const wrapped = wrapAnsi(content, bodyW, { hard: true, trim: false }).split('\n');
  const hashes = fg(prefix, colors.muted);
  const pad = ' '.repeat(prefixW);
  return wrapped
    .map((line, i) => `${i === 0 ? hashes : pad}${chalk.bold(fg(line, colors.primary))}`)
    .join('\n');
}

function expandTabs(text: string, tabWidth = 4): string {
  if (!text.includes('\t')) return text;
  return text
    .split('\n')
    .map((line) => {
      if (!line.includes('\t')) return line;
      let col = 0;
      let out = '';
      for (const ch of line) {
        if (ch === '\t') {
          const spaces = tabWidth - (col % tabWidth);
          out += ' '.repeat(spaces);
          col += spaces;
        } else {
          out += ch;
          col += Math.max(0, stringWidth(ch));
        }
      }
      return out;
    })
    .join('\n');
}

function renderCodeBlock(token: Tokens.Code, opts: InternalOptions, isLastBlock: boolean): string {
  const { width, colors, unclosedFence } = opts;
  const lang = token.lang?.trim() || '';
  const borderColor = colors.markdown.codeBorder;
  const framedRight = width >= 30;
  const innerW = Math.max(4, framedRight ? width - 4 : width - 3);

  // Header line: ╭─ lang ───╮
  let topLine: string;
  if (lang) {
    const maxLangW = Math.max(4, width - (framedRight ? 6 : 5));
    const displayLang = fitCells(lang, maxLangW, false);
    const label = bg(` ${chalk.bold(fg(displayLang, colors.muted))} `, colors.markdown.codeHeaderBg);
    const labelW = stringWidth(stripAnsi(label));
    const fill = Math.max(1, width - (framedRight ? 3 : 2) - labelW);
    topLine = framedRight
      ? `${fg('╭─', borderColor)}${label}${fg('─'.repeat(fill) + '╮', borderColor)}`
      : `${fg('╭─', borderColor)}${label}${fg('─'.repeat(fill), borderColor)}`;
  } else {
    topLine = framedRight
      ? fg(`╭${'─'.repeat(Math.max(2, width - 2))}╮`, borderColor)
      : fg(`╭${'─'.repeat(Math.max(2, width - 1))}`, borderColor);
  }

  const highlighted = highlightCode(expandTabs(token.text), lang, colors);
  const bodyLines: string[] = [];
  for (const hLine of highlighted) {
    const wrapped = wrapAnsi(hLine || ' ', innerW, { hard: true, trim: false }).split('\n');
    for (const wLine of wrapped) {
      const padded = padAlignedCells(wLine, innerW, 'left');
      const tinted = bg(` ${padded} `, colors.markdown.codeBg);
      bodyLines.push(
        framedRight
          ? `${fg('│', borderColor)}${tinted}${fg('│', borderColor)}`
          : `${fg('│', borderColor)}${tinted}`,
      );
    }
  }

  if (unclosedFence && isLastBlock) {
    return [topLine, ...bodyLines].join('\n');
  }

  const bottomLine = framedRight
    ? fg(`╰${'─'.repeat(Math.max(2, width - 2))}╯`, borderColor)
    : fg(`╰${'─'.repeat(Math.max(2, width - 1))}`, borderColor);

  return [topLine, ...bodyLines, bottomLine].join('\n');
}

function renderBlockquote(token: Tokens.Blockquote, opts: InternalOptions): string {
  const innerW = Math.max(4, opts.width - 2);
  const inner = renderBlocks(token.tokens, { ...opts, width: innerW });
  const bar = fg('│ ', opts.colors.markdown.quoteBar);
  return inner
    .split('\n')
    .map((line) => {
      const isCodeLine = /^[╭│╰]/.test(stripAnsi(line));
      return isCodeLine ? `${bar}${line}` : `${bar}${chalk.italic(line)}`;
    })
    .join('\n');
}

function renderList(token: Tokens.List, opts: InternalOptions, depth = 0): string {
  const { width, colors } = opts;
  const bullets = ['•', '◦', '▪'];
  const startNum = typeof token.start === 'number' ? token.start : 1;
  const out: string[] = [];

  for (let i = 0; i < token.items.length; i++) {
    const item = token.items[i]!;
    let marker: string;
    let markerWidth: number;
    if (item.task) {
      marker = item.checked ? fg('☑', colors.success) : fg('☐', colors.muted);
      markerWidth = 2;
    } else if (token.ordered) {
      const label = `${startNum + i}.`;
      marker = fg(label, colors.primary);
      markerWidth = label.length + 1;
    } else {
      const glyph = bullets[depth % bullets.length]!;
      marker = fg(glyph, depth === 0 ? colors.primary : colors.muted);
      markerWidth = 2;
    }

    const bodyW = Math.max(4, width - markerWidth);
    const parts: string[] = [];
    for (const child of item.tokens) {
      if (child.type === 'list') {
        parts.push(renderList(child as Tokens.List, { ...opts, width: bodyW }, depth + 1));
      } else if (child.type === 'text') {
        const textTok = child as Tokens.Text;
        const inline = textTok.tokens
          ? renderInline(textTok.tokens, colors)
          : textTok.text;
        parts.push(wrapAnsi(inline, bodyW, { hard: true, trim: false }));
      } else {
        parts.push(renderBlock(child, { ...opts, width: bodyW }, false));
      }
    }

    const itemLines = parts.filter(Boolean).join('\n').split('\n');
    const pad = ' '.repeat(markerWidth);
    for (let l = 0; l < itemLines.length; l++) {
      out.push(l === 0 ? `${marker} ${itemLines[l]!}` : `${pad}${itemLines[l]!}`);
    }
    if (token.loose && i < token.items.length - 1) out.push('');
  }
  return out.join('\n');
}

function longestWordWidth(text: string): number {
  let max = 1;
  for (const word of stripAnsi(text).split(/\s+/)) {
    max = Math.max(max, stringWidth(word));
  }
  return max;
}

function renderTable(token: Tokens.Table, opts: InternalOptions): string {
  const { width, colors } = opts;
  const headers = token.header.map((c) => renderInline(c.tokens, colors));
  const rows = token.rows.map((r) => r.map((c) => renderInline(c.tokens, colors)));
  const colCount = headers.length;
  if (colCount === 0) return '';

  const natural = new Array<number>(colCount).fill(3);
  const minW = new Array<number>(colCount).fill(3);
  for (let c = 0; c < colCount; c++) {
    natural[c] = Math.max(natural[c]!, stringWidth(stripAnsi(headers[c]!)));
    minW[c] = Math.max(minW[c]!, Math.min(12, longestWordWidth(headers[c]!)));
    for (const row of rows) {
      const cell = row[c] ?? '';
      natural[c] = Math.max(natural[c]!, stringWidth(stripAnsi(cell)));
      minW[c] = Math.max(minW[c]!, Math.min(12, longestWordWidth(cell)));
    }
  }

  const overhead = colCount * 3 + 1;
  const available = width - overhead;
  const totalMin = minW.reduce((a, b) => a + b, 0);

  // Cramped fallback: transpose into readable key-value cards
  if (available < colCount * 6 || totalMin > available) {
    if (rows.length === 0) {
      const summary = headers.map((h) => chalk.bold(h)).join(fg(' · ', colors.markdown.tableBorder));
      return wrapAnsi(summary, width, { hard: true, trim: false });
    }
    const sep = fg('─'.repeat(Math.min(width, 28)), colors.markdown.tableBorder);
    return rows
      .map((row) =>
        headers
          .map((h, c) => {
            const label = chalk.bold(fg(`${stripAnsi(h)}:`, colors.muted));
            const cell = row[c] ?? '';
            return wrapAnsi(`${label} ${cell}`, width, { hard: true, trim: false });
          })
          .join('\n'),
      )
      .join(`\n${sep}\n`);
  }

  // Allocate widths within available space
  const totalNat = natural.reduce((a, b) => a + b, 0);
  const colWidths = [...natural];
  if (totalNat > available) {
    for (let c = 0; c < colCount; c++) {
      colWidths[c] = minW[c]!;
    }
    let remaining = available - totalMin;
    while (remaining > 0) {
      let grew = false;
      for (let c = 0; c < colCount && remaining > 0; c++) {
        if (colWidths[c]! < natural[c]!) {
          colWidths[c]! += 1;
          remaining -= 1;
          grew = true;
        }
      }
      if (!grew) break;
    }
  }

  const bColor = colors.markdown.tableBorder;
  const hLine = (left: string, mid: string, right: string) =>
    fg(
      left + colWidths.map((w) => '─'.repeat(w + 2)).join(mid) + right,
      bColor,
    );

  const formatRow = (cells: string[], boldRow: boolean): string[] => {
    const wrappedCells = cells.map((cell, c) => {
      const w = colWidths[c]!;
      const align = token.align[c];
      const lines = wrapAnsi(cell || ' ', w, { hard: true, trim: false }).split('\n');
      return lines.map((l) => {
        const padded = padAlignedCells(l, w, align);
        return boldRow ? chalk.bold(padded) : padded;
      });
    });
    const height = Math.max(1, ...wrappedCells.map((l) => l.length));
    const rowLines: string[] = [];
    for (let lineIdx = 0; lineIdx < height; lineIdx++) {
      const segs = colWidths.map((w, c) => wrappedCells[c]?.[lineIdx] ?? ' '.repeat(w));
      rowLines.push(
        fg('│ ', bColor) + segs.join(fg(' │ ', bColor)) + fg(' │', bColor),
      );
    }
    return rowLines;
  };

  const out: string[] = [
    hLine('┌', '┬', '┐'),
    ...formatRow(headers, true),
    hLine('├', '┼', '┤'),
  ];
  for (const row of rows) {
    out.push(...formatRow(row, false));
  }
  out.push(hLine('└', '┴', '┘'));
  return out.join('\n');
}

function renderBlock(tok: Token, opts: InternalOptions, isLast: boolean): string {
  const { width, colors } = opts;
  switch (tok.type) {
    case 'space':
      return '';
    case 'heading':
      return renderHeading(tok as Tokens.Heading, opts);
    case 'paragraph': {
      const p = tok as Tokens.Paragraph;
      return wrapAnsi(renderInline(p.tokens, colors), width, { hard: true, trim: false });
    }
    case 'text': {
      const t = tok as Tokens.Text;
      const rendered = t.tokens ? renderInline(t.tokens, colors) : t.text;
      return wrapAnsi(rendered, width, { hard: true, trim: false });
    }
    case 'code':
      return renderCodeBlock(tok as Tokens.Code, opts, isLast);
    case 'blockquote':
      return renderBlockquote(tok as Tokens.Blockquote, opts);
    case 'list':
      return renderList(tok as Tokens.List, opts);
    case 'table':
      return renderTable(tok as Tokens.Table, opts);
    case 'hr':
      return fg('─'.repeat(Math.max(3, width)), colors.markdown.hr);
    case 'html':
      return (tok as Tokens.HTML).text.replace(/\n+$/, '');
    default: {
      const anyTok = tok as { raw?: string };
      return (anyTok.raw ?? '').replace(/\n+$/, '');
    }
  }
}

function renderBlocks(tokens: Token[], opts: InternalOptions): string {
  const visible = tokens.filter((t) => t.type !== 'space');
  const rendered: string[] = [];
  for (let i = 0; i < visible.length; i++) {
    const block = renderBlock(visible[i]!, opts, i === visible.length - 1);
    if (block !== '') rendered.push(block);
  }
  return rendered.join('\n\n');
}

function formatMarkdown(text: string, options?: MarkdownOptions & { unclosedFence?: boolean }): string {
  if (!text) return '';
  const opts: InternalOptions = {
    width: Math.max(16, options?.width ?? defaultWidth()),
    colors: options?.colors ?? getTheme('dark'),
    unclosedFence: options?.unclosedFence,
  };
  try {
    const tokens = mdLexer.lexer(text);
    return renderBlocks(tokens, opts).replace(/\n+$/, '');
  } catch {
    return text;
  }
}

/**
 * Markdown → ANSI for terminal display.
 */
export const renderMarkdown = (text: string, options?: MarkdownOptions): string =>
  formatMarkdown(text, options);

/**
 * Split streaming markdown into a stable prefix (complete top-level blocks
 * outside open code fences) and the growing tail block.
 */
export function splitStreamingMarkdown(text: string): { stable: string; tail: string } {
  if (!text) return { stable: '', tail: '' };
  const lines = text.split('\n');
  let fenceChar: '`' | '~' | null = null;
  let fenceLen = 0;
  let offset = 0;
  let lastSplit = 0;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]!;
    const lineEnd = offset + line.length + (i < lines.length - 1 ? 1 : 0);
    const trimmed = line.trimStart();

    if (fenceChar === null) {
      const open = /^(```+|~~~+)/.exec(trimmed);
      if (open) {
        fenceChar = open[1]![0] as '`' | '~';
        fenceLen = open[1]!.length;
      } else if (line.trim() === '' && i < lines.length - 1) {
        lastSplit = lineEnd;
      }
    } else {
      const closeRe = fenceChar === '`' ? /^(`{3,})\s*$/ : /^(~{3,})\s*$/;
      const close = closeRe.exec(trimmed);
      if (close && close[1]!.length >= fenceLen) {
        fenceChar = null;
        fenceLen = 0;
      }
    }
    offset = lineEnd;
  }

  if (lastSplit > 0 && lastSplit < text.length) {
    return {
      stable: text.slice(0, lastSplit).replace(/\n+$/, ''),
      tail: text.slice(lastSplit),
    };
  }
  return { stable: '', tail: text };
}

function hasOpenFence(text: string): boolean {
  let fenceChar: '`' | '~' | null = null;
  let fenceLen = 0;
  for (const line of text.split('\n')) {
    const trimmed = line.trimStart();
    if (fenceChar === null) {
      const open = /^(```+|~~~+)/.exec(trimmed);
      if (open) {
        fenceChar = open[1]![0] as '`' | '~';
        fenceLen = open[1]!.length;
      }
    } else {
      const closeRe = fenceChar === '`' ? /^(`{3,})\s*$/ : /^(~{3,})\s*$/;
      const close = closeRe.exec(trimmed);
      if (close && close[1]!.length >= fenceLen) {
        fenceChar = null;
        fenceLen = 0;
      }
    }
  }
  return fenceChar !== null;
}

/**
 * Flicker-free streaming markdown formatter: strips trailing partial closing
 * fences and incomplete trailing table rows so layout never jumps mid-token.
 */
export function renderStreamingMarkdown(text: string, options?: MarkdownOptions): string {
  if (!text) return '';
  let prepared = text;
  const openFence = hasOpenFence(prepared);

  if (openFence && !prepared.endsWith('\n')) {
    const lastNl = prepared.lastIndexOf('\n');
    const lastLine = lastNl >= 0 ? prepared.slice(lastNl + 1) : prepared;
    if (/^\s*(?:`{1,2}|~{1,2})\s*$/.test(lastLine)) {
      prepared = lastNl >= 0 ? prepared.slice(0, lastNl + 1) : '';
    }
  } else if (!openFence && !prepared.endsWith('\n')) {
    const lines = prepared.split('\n');
    const last = lines[lines.length - 1] ?? '';
    const prev = lines.length >= 2 ? (lines[lines.length - 2] ?? '') : '';
    if (last.trimStart().startsWith('|') && prev.trimStart().startsWith('|')) {
      prepared = lines.slice(0, -1).join('\n');
    }
  }

  return formatMarkdown(prepared, { ...options, unclosedFence: openFence });
}
