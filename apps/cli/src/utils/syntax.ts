import { colorize } from '../runtime/ink/colorize.js';
import type { ColorTheme } from '../theme/themes.js';

type LangGroup = 'js' | 'py' | 'sh' | 'json' | 'yaml' | 'c' | 'sql' | 'diff';

const LANG_MAP: Record<string, LangGroup> = {
  js: 'js',
  jsx: 'js',
  ts: 'js',
  tsx: 'js',
  mjs: 'js',
  cjs: 'js',
  javascript: 'js',
  typescript: 'js',
  py: 'py',
  python: 'py',
  sh: 'sh',
  bash: 'sh',
  zsh: 'sh',
  shell: 'sh',
  json: 'json',
  jsonc: 'json',
  yaml: 'yaml',
  yml: 'yaml',
  toml: 'yaml',
  ini: 'yaml',
  rs: 'c',
  rust: 'c',
  go: 'c',
  c: 'c',
  cpp: 'c',
  cc: 'c',
  h: 'c',
  hpp: 'c',
  java: 'c',
  kt: 'c',
  swift: 'c',
  cs: 'c',
  sql: 'sql',
  diff: 'diff',
  patch: 'diff',
};

const KEYWORDS: Record<Exclude<LangGroup, 'diff'>, Set<string>> = {
  js: new Set([
    'async', 'await', 'break', 'case', 'catch', 'class', 'const', 'continue',
    'default', 'delete', 'do', 'else', 'enum', 'export', 'extends', 'false',
    'finally', 'for', 'from', 'function', 'if', 'implements', 'import', 'in',
    'instanceof', 'interface', 'let', 'new', 'null', 'of', 'private', 'protected',
    'public', 'readonly', 'return', 'static', 'super', 'switch', 'this', 'throw',
    'true', 'try', 'type', 'typeof', 'undefined', 'var', 'void', 'while', 'yield',
  ]),
  py: new Set([
    'and', 'as', 'assert', 'async', 'await', 'break', 'class', 'continue', 'def',
    'del', 'elif', 'else', 'except', 'False', 'finally', 'for', 'from', 'global',
    'if', 'import', 'in', 'is', 'lambda', 'None', 'nonlocal', 'not', 'or', 'pass',
    'raise', 'return', 'True', 'try', 'while', 'with', 'yield',
  ]),
  sh: new Set([
    'case', 'do', 'done', 'elif', 'else', 'esac', 'export', 'fi', 'for',
    'function', 'if', 'in', 'local', 'readonly', 'return', 'select', 'then',
    'until', 'while', 'true', 'false',
  ]),
  json: new Set(['true', 'false', 'null']),
  yaml: new Set(['true', 'false', 'null', 'yes', 'no', 'on', 'off']),
  c: new Set([
    'as', 'async', 'await', 'break', 'case', 'chan', 'class', 'const', 'continue',
    'crate', 'default', 'defer', 'do', 'else', 'enum', 'extern', 'false', 'fn',
    'for', 'func', 'go', 'if', 'impl', 'import', 'in', 'interface', 'let', 'loop',
    'map', 'match', 'mod', 'mut', 'new', 'nil', 'null', 'package', 'private',
    'pub', 'public', 'range', 'ref', 'return', 'select', 'self', 'Self', 'static',
    'struct', 'switch', 'trait', 'true', 'type', 'unsafe', 'use', 'var', 'void',
    'where', 'while',
  ]),
  sql: new Set([
    'SELECT', 'FROM', 'WHERE', 'INSERT', 'INTO', 'VALUES', 'UPDATE', 'SET',
    'DELETE', 'CREATE', 'TABLE', 'ALTER', 'DROP', 'JOIN', 'INNER', 'LEFT',
    'RIGHT', 'ON', 'AS', 'AND', 'OR', 'NOT', 'NULL', 'IN', 'IS', 'ORDER', 'BY',
    'GROUP', 'HAVING', 'LIMIT', 'OFFSET', 'UNION', 'ALL', 'DISTINCT', 'PRIMARY',
    'KEY', 'DEFAULT', 'TRUE', 'FALSE', 'CASE', 'WHEN', 'THEN', 'ELSE', 'END',
  ]),
};

export function normalizeLang(lang: string | undefined): LangGroup | undefined {
  if (!lang) return undefined;
  const key = lang.trim().toLowerCase().split(/[\s,{]/, 1)[0] ?? '';
  return LANG_MAP[key];
}

function scanQuoted(line: string, start: number, quote: string): number {
  let i = start + 1;
  while (i < line.length) {
    const ch = line[i]!;
    if (ch === '\\') {
      i += 2;
      continue;
    }
    if (ch === quote) return i + 1;
    i++;
  }
  return line.length;
}

const NUMBER_RE = /^(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|\d[\d_]*(?:\.[\d_]+)?(?:[eE][+-]?\d+)?)/;
const IDENT_RE = /^[A-Za-z_$][A-Za-z0-9_$]*/;
const PASCAL_RE = /^[A-Z][A-Za-z0-9_]*$/;
const OP_RE = /^[=<>!+\-*/%&|^~?:;.,{}()[\]]+/;

function highlightDiffLine(line: string, colors: ColorTheme): string {
  if (/^(?:diff |index |---|\+\+\+)/.test(line)) {
    return colorize(line, colors.muted, 'foreground');
  }
  if (line.startsWith('@@')) {
    return colorize(line, colors.accent, 'foreground');
  }
  if (line.startsWith('+')) {
    return colorize(line, colors.diff.addedFg, 'foreground');
  }
  if (line.startsWith('-')) {
    return colorize(line, colors.diff.removedFg, 'foreground');
  }
  return line;
}

export function highlightCodeLine(
  line: string,
  lang: string | undefined,
  colors: ColorTheme,
): string {
  const group = normalizeLang(lang);
  if (!group || !line) return line;
  if (group === 'diff') return highlightDiffLine(line, colors);

  const kwSet = KEYWORDS[group];
  const hasSlashComment = group === 'js' || group === 'c' || group === 'json';
  const hasHashComment = group === 'py' || group === 'sh' || group === 'yaml';
  const hasDashComment = group === 'sql';

  let out = '';
  let i = 0;

  while (i < line.length) {
    const rest = line.slice(i);
    const ch = line[i]!;

    // Line comments
    if (
      (hasSlashComment && ch === '/' && line[i + 1] === '/') ||
      (hasHashComment && ch === '#' && (i === 0 || /\s/.test(line[i - 1]!))) ||
      (hasDashComment && ch === '-' && line[i + 1] === '-')
    ) {
      out += colorize(rest, colors.syntax.comment, 'foreground');
      break;
    }

    // Inline block comment /* ... */
    if ((group === 'js' || group === 'c' || group === 'sql') && ch === '/' && line[i + 1] === '*') {
      const endIdx = line.indexOf('*/', i + 2);
      const stop = endIdx >= 0 ? endIdx + 2 : line.length;
      out += colorize(line.slice(i, stop), colors.syntax.comment, 'foreground');
      i = stop;
      continue;
    }

    // Quoted strings
    if (ch === '"' || ch === "'" || (ch === '`' && (group === 'js' || group === 'sh' || group === 'c'))) {
      const stop = scanQuoted(line, i, ch);
      const token = line.slice(i, stop);
      // JSON property keys: "key":
      if (group === 'json' && ch === '"' && /^\s*:/.test(line.slice(stop))) {
        out += colorize(token, colors.syntax.fn, 'foreground');
      } else {
        out += colorize(token, colors.syntax.string, 'foreground');
      }
      i = stop;
      continue;
    }

    // Numbers (only when not preceded by identifier char)
    const prev = i > 0 ? line[i - 1]! : '';
    if (!/[A-Za-z0-9_$]/.test(prev)) {
      const numMatch = NUMBER_RE.exec(rest);
      if (numMatch) {
        out += colorize(numMatch[0], colors.syntax.number, 'foreground');
        i += numMatch[0].length;
        continue;
      }
    }

    // Identifiers / keywords / types / function calls / YAML keys
    const idMatch = IDENT_RE.exec(rest);
    if (idMatch) {
      const ident = idMatch[0];
      const after = line.slice(i + ident.length);
      const isKw = group === 'sql' ? kwSet.has(ident.toUpperCase()) : kwSet.has(ident);
      if (isKw) {
        out += colorize(ident, colors.syntax.keyword, 'foreground');
      } else if (group === 'yaml' && /^:\s*($|\S)/.test(after) && /^\s*$/.test(line.slice(0, i))) {
        out += colorize(ident, colors.syntax.fn, 'foreground');
      } else if (/^\s*\(/.test(after)) {
        out += colorize(ident, colors.syntax.fn, 'foreground');
      } else if (PASCAL_RE.test(ident) && /[a-z]/.test(ident)) {
        out += colorize(ident, colors.syntax.type, 'foreground');
      } else {
        out += ident;
      }
      i += ident.length;
      continue;
    }

    // Operators and punctuation
    const opMatch = OP_RE.exec(rest);
    if (opMatch) {
      out += colorize(opMatch[0], colors.syntax.operator, 'foreground');
      i += opMatch[0].length;
      continue;
    }

    out += ch;
    i++;
  }

  return out;
}

export function highlightCode(
  code: string,
  lang: string | undefined,
  colors: ColorTheme,
): string[] {
  return code.split('\n').map((line) => highlightCodeLine(line, lang, colors));
}
