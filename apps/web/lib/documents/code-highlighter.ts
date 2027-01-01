/**
 * Synchronous syntax highlighting bundle for callers that require immediate
 * multi-language registration (e.g. `useDiffHighlights`).
 *
 * File and notebook previews import `./code-highlighter-core` directly so
 * opening a code file only loads the single detected language grammar.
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
import {
  extToHljsLang,
  highlightLoadedLines,
  MAX_HIGHLIGHT_CHARS,
} from "./code-highlighter-core.ts";

export {
  ensureHljsLanguage,
  extToHljsLang,
  highlightCodeLinesAsync,
  highlightLoadedLines,
  splitHighlightedLines,
} from "./code-highlighter-core.ts";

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
    if (!hljs.getLanguage(name)) hljs.registerLanguage(name, def);
  }
}

/** Highlight source text into per-line HTML strings, or null when unsupported/too large. */
export function highlightCodeLines(content: string, path: string): string[] | null {
  if (content.length > MAX_HIGHLIGHT_CHARS) return null;
  const language = extToHljsLang(path);
  if (!language) return null;
  ensureRegistered();
  return highlightLoadedLines(content, language);
}
