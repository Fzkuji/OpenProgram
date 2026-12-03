/** Lightweight pure converter from common LaTeX document constructs to
 *  Markdown + KaTeX math (`$...$` / `$$...$$`) for safe rendered preview. */

function stripLatexComments(source: string): string {
  return source
    .split(/\r?\n/)
    .map((line) => {
      for (let i = 0; i < line.length; i++) {
        if (line[i] === "%") {
          let backslashes = 0;
          for (let j = i - 1; j >= 0 && line[j] === "\\"; j--) backslashes++;
          if (backslashes % 2 === 0) return line.slice(0, i);
        }
      }
      return line;
    })
    .join("\n");
}

function readBracedArg(text: string, startAfterCmd: number): { value: string; end: number } | null {
  let i = startAfterCmd;
  while (i < text.length && /\s/.test(text[i])) i++;
  if (text[i] === "[") {
    let bracketDepth = 1;
    i++;
    while (i < text.length && bracketDepth > 0) {
      if (text[i] === "[") bracketDepth++;
      else if (text[i] === "]") bracketDepth--;
      i++;
    }
    while (i < text.length && /\s/.test(text[i])) i++;
  }
  if (text[i] !== "{") return null;
  let depth = 0;
  const contentStart = i + 1;
  while (i < text.length) {
    const ch = text[i];
    if (ch === "\\" && i + 1 < text.length) {
      i += 2;
      continue;
    }
    if (ch === "{") depth++;
    else if (ch === "}") {
      depth--;
      if (depth === 0) return { value: text.slice(contentStart, i), end: i + 1 };
    }
    i++;
  }
  return null;
}

function replaceCommandWithArg(
  input: string,
  commandRegex: RegExp,
  render: (inner: string) => string,
): string {
  let result = "";
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  const re = new RegExp(commandRegex.source, commandRegex.flags.includes("g") ? commandRegex.flags : `${commandRegex.flags}g`);
  while ((match = re.exec(input)) !== null) {
    const afterCmd = match.index + match[0].length;
    const arg = readBracedArg(input, afterCmd);
    if (!arg) continue;
    result += input.slice(lastIndex, match.index) + render(arg.value);
    lastIndex = arg.end;
    re.lastIndex = arg.end;
  }
  return result + input.slice(lastIndex);
}

function convertInlineCommands(text: string): string {
  let out = text;
  // Convert \href{url}{label}
  let hrefResult = "";
  let idx = 0;
  const hrefRe = /\\href\b/g;
  let m: RegExpExecArray | null;
  while ((m = hrefRe.exec(out)) !== null) {
    const first = readBracedArg(out, m.index + m[0].length);
    const second = first ? readBracedArg(out, first.end) : null;
    if (!first || !second) continue;
    hrefResult += `${out.slice(idx, m.index)}[${second.value}](${first.value})`;
    idx = second.end;
    hrefRe.lastIndex = second.end;
  }
  out = hrefResult + out.slice(idx);

  for (let pass = 0; pass < 3; pass++) {
    out = replaceCommandWithArg(out, /\\textbf\b/g, (s) => `**${s.trim()}**`);
    out = replaceCommandWithArg(out, /\\(?:textit|emph)\b/g, (s) => `*${s.trim()}*`);
    out = replaceCommandWithArg(out, /\\texttt\b/g, (s) => `\`${s.trim()}\``);
    out = replaceCommandWithArg(out, /\\url\b/g, (s) => `<${s.trim()}>`);
  }
  return out
    .replace(/\\(?:cite|ref|eqref)\{([^}]*)\}/g, "`$1`")
    .replace(/\\label\{[^}]*\}/g, "")
    .replace(/\\(?:maketitle|noindent|centering|clearpage|newpage|tableofcontents)\b/g, "")
    .replace(/\\(?:vspace|hspace)\*?\{[^}]*\}/g, "");
}

function convertLists(text: string): string {
  const convertEnv = (src: string, env: "itemize" | "enumerate"): string => {
    const re = new RegExp(`\\\\begin\\{${env}\\}([\\s\\S]*?)\\\\end\\{${env}\\}`, "g");
    return src.replace(re, (_full, inner: string) => {
      const items = inner
        .split(/\\item\b(?:\[[^\]]*\])?/)
        .map((s) => s.trim())
        .filter(Boolean);
      const rendered = items.map((item, index) =>
        env === "itemize" ? `- ${item}` : `${index + 1}. ${item}`,
      );
      return `\n${rendered.join("\n")}\n`;
    });
  };
  return convertEnv(convertEnv(text, "itemize"), "enumerate");
}

function convertDisplayMath(text: string): string {
  let out = text.replace(/\\\[([\s\S]*?)\\\]/g, (_m, body: string) => `\n$$\n${body.trim()}\n$$\n`);
  out = out.replace(/\\\(([\s\S]*?)\\\)/g, (_m, body: string) => `$${body.trim()}$`);
  out = out.replace(
    /\\begin\{(equation|gather|multline)\*?\}([\s\S]*?)\\end\{\1\*?\}/g,
    (_m, _env: string, body: string) => `\n$$\n${body.trim()}\n$$\n`,
  );
  out = out.replace(
    /\\begin\{(align|aligned|flalign)\*?\}([\s\S]*?)\\end\{\1\*?\}/g,
    (_m, _env: string, body: string) => `\n$$\n\\begin{aligned}\n${body.trim()}\n\\end{aligned}\n$$\n`,
  );
  return out;
}

/** Extract heading titles from LaTeX sectioning commands for outline/summary display. */
export function extractLatexSections(source: string): string[] {
  const clean = stripLatexComments(source);
  const sections: string[] = [];
  const re = /\\(?:section|subsection|subsubsection)\*?\s*\{/g;
  let match: RegExpExecArray | null;
  while ((match = re.exec(clean)) !== null) {
    const arg = readBracedArg(clean, match.index + match[0].length - 1);
    if (arg && arg.value.trim()) sections.push(arg.value.trim());
  }
  return sections;
}

/** Convert a LaTeX `.tex` document into Markdown + KaTeX math ready for `<Markdown>`. */
export function latexToMarkdown(source: string): string {
  const stripped = stripLatexComments(source);
  const titleArg = /\\title\b/.exec(stripped);
  const authorArg = /\\author\b/.exec(stripped);
  const dateArg = /\\date\b/.exec(stripped);

  const title = titleArg ? readBracedArg(stripped, titleArg.index + titleArg[0].length)?.value.trim() : "";
  const author = authorArg ? readBracedArg(stripped, authorArg.index + authorArg[0].length)?.value.trim() : "";
  const date = dateArg ? readBracedArg(stripped, dateArg.index + dateArg[0].length)?.value.trim() : "";

  const docStart = /\\begin\{document\}/.exec(stripped);
  const docEnd = /\\end\{document\}/.exec(stripped);
  let body = stripped;
  if (docStart) {
    const startIdx = docStart.index + docStart[0].length;
    const endIdx = docEnd && docEnd.index > startIdx ? docEnd.index : stripped.length;
    body = stripped.slice(startIdx, endIdx);
  }

  const headerParts: string[] = [];
  if (title) headerParts.push(`# ${convertInlineCommands(title)}`);
  const byline = [author, date && date !== "\\today" ? date : ""]
    .filter((v): v is string => Boolean(v))
    .map(convertInlineCommands)
    .join(" · ");
  if (byline) headerParts.push(`*${byline}*`);

  body = body.replace(
    /\\begin\{abstract\}([\s\S]*?)\\end\{abstract\}/g,
    (_m, inner: string) => `\n> **Abstract.** ${inner.trim().replace(/\n+/g, " ")}\n`,
  );

  body = replaceCommandWithArg(body, /\\(?:part|chapter)\*?/g, (s) => `\n## ${s.trim()}\n`);
  body = replaceCommandWithArg(body, /\\section\*?/g, (s) => `\n## ${s.trim()}\n`);
  body = replaceCommandWithArg(body, /\\subsection\*?/g, (s) => `\n### ${s.trim()}\n`);
  body = replaceCommandWithArg(body, /\\subsubsection\*?/g, (s) => `\n#### ${s.trim()}\n`);
  body = replaceCommandWithArg(body, /\\paragraph\*?/g, (s) => `\n**${s.trim()}** `);

  body = convertDisplayMath(body);
  body = convertLists(body);
  body = convertInlineCommands(body);

  const combined = [...headerParts, body.trim()].filter(Boolean).join("\n\n");
  return combined.replace(/\n{3,}/g, "\n\n").trim();
}
