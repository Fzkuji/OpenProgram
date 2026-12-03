/**
 * Lazy syntax highlighting for file preview (`NumberedCode`).
 * Imported on demand when opening text/code files so chat startup stays small.
 */
import hljs from "highlight.js/lib/core";
import bash from "highlight.js/lib/languages/bash";
import c from "highlight.js/lib/languages/c";
import cpp from "highlight.js/lib/languages/cpp";
import css from "highlight.js/lib/languages/css";
import diff from "highlight.js/lib/languages/diff";
import dockerfile from "highlight.js/lib/languages/dockerfile";
import go from "highlight.js/lib/languages/go";
import ini from "highlight.js/lib/languages/ini";
import java from "highlight.js/lib/languages/java";
import javascript from "highlight.js/lib/languages/javascript";
import json from "highlight.js/lib/languages/json";
import kotlin from "highlight.js/lib/languages/kotlin";
import latex from "highlight.js/lib/languages/latex";
import less from "highlight.js/lib/languages/less";
import lua from "highlight.js/lib/languages/lua";
import makefile from "highlight.js/lib/languages/makefile";
import markdown from "highlight.js/lib/languages/markdown";
import php from "highlight.js/lib/languages/php";
import python from "highlight.js/lib/languages/python";
import r from "highlight.js/lib/languages/r";
import ruby from "highlight.js/lib/languages/ruby";
import rust from "highlight.js/lib/languages/rust";
import scss from "highlight.js/lib/languages/scss";
import shell from "highlight.js/lib/languages/shell";
import sql from "highlight.js/lib/languages/sql";
import swift from "highlight.js/lib/languages/swift";
import typescript from "highlight.js/lib/languages/typescript";
import xml from "highlight.js/lib/languages/xml";
import yaml from "highlight.js/lib/languages/yaml";

const LANGUAGES = {
  bash, c, cpp, css, diff, dockerfile, go, ini, java, javascript, json,
  kotlin, latex, less, lua, makefile, markdown, php, python, r, ruby,
  rust, scss, shell, sql, swift, typescript, xml, yaml,
};

let registered = false;
function ensureRegistered() {
  if (registered) return;
  registered = true;
  for (const [name, def] of Object.entries(LANGUAGES)) {
    hljs.registerLanguage(name, def);
  }
}

const EXT_TO_LANG: Record<string, string> = {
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

const BASENAME_TO_LANG: Record<string, string> = {
  Dockerfile: "dockerfile",
  Makefile: "makefile",
  Gemfile: "ruby",
  Rakefile: "ruby",
};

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
function splitHighlightedLines(html: string): string[] {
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

const MAX_HIGHLIGHT_CHARS = 120_000;

/** Highlight source text into per-line HTML strings, or null when unsupported/too large. */
export function highlightCodeLines(content: string, path: string): string[] | null {
  if (content.length > MAX_HIGHLIGHT_CHARS) return null;
  const language = extToHljsLang(path);
  if (!language) return null;
  ensureRegistered();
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
