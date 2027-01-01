/**
 * Lightweight, per-language lazy syntax highlighter core for file preview
 * (`NumberedCode`, `NotebookPreview`).
 *
 * Imports ONLY `highlight.js/lib/core` statically (~7 KB) and dynamically
 * loads the single grammar matching the opened file's extension so opening
 * a `.tsx` or `.py` file never evaluates all 29 language grammars upfront.
 */
import hljs from "highlight.js/lib/core";

type LanguageFn = Parameters<typeof hljs.registerLanguage>[1];

export const MAX_HIGHLIGHT_CHARS = 120_000;

export const EXT_TO_LANG: Record<string, string> = {
  sh: "bash", bash: "bash", zsh: "bash", fish: "bash",
  c: "c", h: "c",
  cc: "cpp", cpp: "cpp", cxx: "cpp", hpp: "cpp", hxx: "cpp",
  css: "css", scss: "scss", less: "less",
  diff: "diff", patch: "diff",
  go: "go",
  ini: "ini", cfg: "ini", conf: "ini", toml: "ini", properties: "ini", env: "ini",
  java: "java",
  js: "javascript", jsx: "javascript", mjs: "javascript", cjs: "javascript",
  json: "json", jsonl: "json", ndjson: "json", ipynb: "json",
  kt: "kotlin", kts: "kotlin",
  tex: "latex", bib: "latex", sty: "latex", cls: "latex",
  lua: "lua",
  md: "markdown", markdown: "markdown", mdx: "markdown",
  php: "php",
  py: "python",
  r: "r", rmd: "markdown",
  rb: "ruby",
  rs: "rust",
  sql: "sql",
  swift: "swift",
  ts: "typescript", tsx: "typescript",
  html: "xml", htm: "xml", xml: "xml", svg: "xml", vue: "xml", svelte: "xml", astro: "xml",
  yaml: "yaml", yml: "yaml",
};

export const BASENAME_TO_LANG: Record<string, string> = {
  Dockerfile: "dockerfile",
  Makefile: "makefile",
  Gemfile: "ruby",
  Rakefile: "ruby",
};

type LanguageModule = { default?: LanguageFn } | LanguageFn;

const LANGUAGE_LOADERS: Record<string, () => Promise<LanguageModule>> = {
  bash: () => import("highlight.js/lib/languages/bash"),
  c: () => import("highlight.js/lib/languages/c"),
  cpp: () => import("highlight.js/lib/languages/cpp"),
  css: () => import("highlight.js/lib/languages/css"),
  diff: () => import("highlight.js/lib/languages/diff"),
  dockerfile: () => import("highlight.js/lib/languages/dockerfile"),
  go: () => import("highlight.js/lib/languages/go"),
  ini: () => import("highlight.js/lib/languages/ini"),
  java: () => import("highlight.js/lib/languages/java"),
  javascript: () => import("highlight.js/lib/languages/javascript"),
  json: () => import("highlight.js/lib/languages/json"),
  kotlin: () => import("highlight.js/lib/languages/kotlin"),
  latex: () => import("highlight.js/lib/languages/latex"),
  less: () => import("highlight.js/lib/languages/less"),
  lua: () => import("highlight.js/lib/languages/lua"),
  makefile: () => import("highlight.js/lib/languages/makefile"),
  markdown: () => import("highlight.js/lib/languages/markdown"),
  php: () => import("highlight.js/lib/languages/php"),
  python: () => import("highlight.js/lib/languages/python"),
  r: () => import("highlight.js/lib/languages/r"),
  ruby: () => import("highlight.js/lib/languages/ruby"),
  rust: () => import("highlight.js/lib/languages/rust"),
  scss: () => import("highlight.js/lib/languages/scss"),
  shell: () => import("highlight.js/lib/languages/shell"),
  sql: () => import("highlight.js/lib/languages/sql"),
  swift: () => import("highlight.js/lib/languages/swift"),
  typescript: () => import("highlight.js/lib/languages/typescript"),
  xml: () => import("highlight.js/lib/languages/xml"),
  yaml: () => import("highlight.js/lib/languages/yaml"),
};

/** Some highlight.js grammars embed sub-languages (e.g. `xml` in JSX/Markdown
 *  or `css`/`javascript` inside HTML). Loading them lazily only for those
 *  composite grammars keeps single-language loads minimal while preserving
 *  full highlighting fidelity. */
const LANGUAGE_SUBDEPS: Partial<Record<string, readonly string[]>> = {
  markdown: ["xml"],
  xml: ["css", "javascript"],
  php: ["xml"],
};

const inFlight = new Map<string, Promise<boolean>>();

export function extToHljsLang(path: string): string | null {
  const base = path.replace(/\\/g, "/").split("/").pop() ?? "";
  if (BASENAME_TO_LANG[base]) return BASENAME_TO_LANG[base];
  const dot = base.lastIndexOf(".");
  if (dot <= 0) return null;
  const ext = base.slice(dot + 1).toLowerCase();
  return EXT_TO_LANG[ext] ?? null;
}

/** Split highlight.js HTML across newlines while balancing open `<span>` tags
 *  on every line so each line renders safely as standalone HTML. */
export function splitHighlightedLines(html: string): string[] {
  const rawLines = html.split("\n");
  const openTags: string[] = [];
  return rawLines.map((rawLine) => {
    const prefix = openTags.join("");
    const tagRe = /<\/?span\b[^>]*>/g;
    let match: RegExpExecArray | null;
    while ((match = tagRe.exec(rawLine)) !== null) {
      if (match[0].startsWith("</")) openTags.pop();
      else openTags.push(match[0]);
    }
    const suffix = "</span>".repeat(openTags.length);
    return prefix + rawLine + suffix;
  });
}

function resolveLanguageFn(mod: LanguageModule): LanguageFn | null {
  if (typeof mod === "function") return mod;
  if (mod && typeof mod.default === "function") return mod.default;
  return null;
}

async function loadSingleLanguage(language: string): Promise<boolean> {
  if (hljs.getLanguage(language)) return true;
  const loader = LANGUAGE_LOADERS[language];
  if (!loader) return false;
  const pending = inFlight.get(language);
  if (pending) return pending;
  const task = loader()
    .then((mod) => {
      const fn = resolveLanguageFn(mod);
      if (!fn) return false;
      if (!hljs.getLanguage(language)) hljs.registerLanguage(language, fn);
      return true;
    })
    .catch(() => false)
    .finally(() => {
      inFlight.delete(language);
    });
  inFlight.set(language, task);
  return task;
}

/** Lazily load and register ONLY the requested language grammar (plus any
 *  required embedded sub-grammars). Deduplicates concurrent calls. */
export async function ensureHljsLanguage(language: string): Promise<boolean> {
  const deps = LANGUAGE_SUBDEPS[language];
  if (deps?.length) {
    await Promise.all(deps.map((dep) => loadSingleLanguage(dep)));
  }
  return loadSingleLanguage(language);
}

/** Synchronously highlight `content` using an already-registered language. */
export function highlightLoadedLines(content: string, language: string): string[] | null {
  if (content.length > MAX_HIGHLIGHT_CHARS) return null;
  if (!hljs.getLanguage(language)) return null;
  try {
    const highlighted = hljs.highlight(content, { language, ignoreIllegals: true }).value;
    const lines = splitHighlightedLines(highlighted);
    if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
    return lines;
  } catch {
    return null;
  }
}

/** Lazily load the single detected language for `path` and highlight `content`
 *  into balanced per-line HTML strings, or null when unsupported/too large. */
export async function highlightCodeLinesAsync(content: string, path: string): Promise<string[] | null> {
  if (content.length > MAX_HIGHLIGHT_CHARS) return null;
  const language = extToHljsLang(path);
  if (!language) return null;
  const ready = await ensureHljsLanguage(language);
  if (!ready) return null;
  return highlightLoadedLines(content, language);
}
