"use client";

import { useEffect, useLayoutEffect, useMemo, useRef, useState, type RefObject } from "react";
import { flushSync } from "react-dom";
import { useTranslation } from "@/lib/i18n";
import styles from "../files-panel.module.css";
import previewStyles from "./preview.module.css";
import { Check, Copy, WrapText } from "lucide-react";
import { platformKeys } from "@/lib/shortcut-keys";
import { FindBar, PreviewToolbar, SearchToggle, ToolbarButton, ToolbarSpacer } from "./toolbar/preview-toolbar";

/** Lines of one block. A file of more than `DRAWN_WHOLE` lines draws line by
 *  line only the blocks on screen and `AHEAD` around them. */
const BLOCK_LINES = 50;
const DRAWN_WHOLE = 300;
const AHEAD = "600px";

/** Where a point of the selection lies in a block, counted in lines and
 *  characters, which are the same in both forms the block is drawn in. */
function pointIn(block: HTMLElement, node: Node | null, offset: number): { line: number; column: number } | null {
  if (!node || !block.contains(node)) return null;
  const line = [...block.children].findIndex((child) => child.contains(node));
  const code = block.children[line]?.lastElementChild;
  if (!code?.contains(node)) return { line: Math.max(0, line), column: 0 };
  const before = document.createRange();
  before.setStart(code, 0);
  before.setEnd(node, offset);
  const lines = before.toString().split("\n");
  return { line: line + lines.length - 1, column: lines[lines.length - 1].length };
}

function pointAt(block: HTMLElement, { line, column }: { line: number; column: number }): [Node, number] {
  const whole = block.childElementCount === 1;
  const code = block.children[whole ? 0 : line]?.lastElementChild ?? block;
  let left = column;
  if (whole) left += (code.textContent ?? "").split("\n").slice(0, line).reduce((sum, text) => sum + text.length + 1, 0);
  const texts = document.createTreeWalker(code, NodeFilter.SHOW_TEXT);
  for (let node = texts.nextNode(); node; node = texts.nextNode()) {
    const { length } = node as Text;
    if (left <= length) return [node, left];
    left -= length;
  }
  return [code, code.childNodes.length];
}

/** Draw a block in its other form without moving a selection that starts or
 *  ends in it. */
function keepingSelection(block: HTMLElement, redraw: () => void): void {
  const selection = window.getSelection();
  const anchor = selection && pointIn(block, selection.anchorNode, selection.anchorOffset);
  const focus = selection && pointIn(block, selection.focusNode, selection.focusOffset);
  const { anchorNode, anchorOffset, focusNode, focusOffset } = selection ?? {};
  flushSync(redraw);
  if (!selection || !(anchor || focus) || !anchorNode || !focusNode) return;
  const [startNode, start] = anchor ? pointAt(block, anchor) : [anchorNode, anchorOffset ?? 0];
  const [endNode, end] = focus ? pointAt(block, focus) : [focusNode, focusOffset ?? 0];
  selection.setBaseAndExtent(startNode, start, endNode, end);
}

/** A run of lines. Off screen it is one element holding their text, so the
 *  page's own search, selection and copy reach every line of the file. */
function LineBlock({ lines, html, first, matches, held, lineRefs }: {
  lines: string[];
  html: string[] | null;
  first: number;
  matches: ReadonlySet<number>;
  /** Holds the match being shown, or the line the file was opened at. */
  held: boolean;
  lineRefs: RefObject<Array<HTMLDivElement | null>>;
}) {
  const whole = lines.length <= DRAWN_WHOLE;
  const ref = useRef<HTMLDivElement>(null);
  const [near, setNear] = useState(first === 0);
  useEffect(() => {
    const block = ref.current;
    if (whole || !block) return;
    const observer = new IntersectionObserver((entries) => {
      const entry = entries[entries.length - 1];
      // A hidden pane has no size; it keeps what it drew.
      if (entry.boundingClientRect.height) keepingSelection(block, () => setNear(entry.isIntersecting));
    }, { root: block.closest("[data-code-scroll]"), rootMargin: AHEAD });
    observer.observe(block);
    return () => observer.disconnect();
  }, [whole]);
  const shown = lines.slice(first, first + BLOCK_LINES);
  if (!whole && !near && !held) {
    return (
      <div ref={ref}>
        <div className={styles.codeLines} data-line={first + 1}>
          <span className={styles.lineNo}>{shown.map((_, at) => first + at + 1).join("\n")}</span>
          <span className={styles.lineText}>{shown.map((line) => line || " ").join("\n")}</span>
        </div>
      </div>
    );
  }
  return (
    <div ref={ref}>
      {shown.map((line, at) => {
        const index = first + at;
        return (
          <div
            key={index}
            data-line={index + 1}
            ref={(node) => { lineRefs.current[index] = node; }}
            className={`${styles.codeLine} ${matches.has(index) ? styles.codeLineMatch : ""}`}
          >
            <span className={styles.lineNo}>{index + 1}</span>
            {html && html[index] !== undefined ? (
              <span
                className={styles.lineText}
                dangerouslySetInnerHTML={{ __html: html[index] || " " }}
              />
            ) : (
              <span className={styles.lineText}>{line || " "}</span>
            )}
          </div>
        );
      })}
    </div>
  );
}

/** Read-only code/text viewer with line numbers, lazy syntax highlighting,
 *  word-wrap toggle, copy button, and Cmd/Ctrl+F search. With `line` it
 *  opens at that line and marks it until a search begins. */
export function NumberedCode({ content, path, line }: { content: string; path?: string; line?: number }) {
  const { text } = useTranslation();
  const [wordWrap, setWordWrap] = useState(false);
  const [query, setQuery] = useState("");
  const [findOpen, setFindOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  const [highlighted, setHighlighted] = useState<{ key: string; lines: string[] | null; lang: string | null } | null>(null);
  const lineRefs = useRef<Array<HTMLDivElement | null>>([]);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const [matchCursor, setMatchCursor] = useState(0);

  // Without the carriage returns of a file with Windows line ends: a line
  // would wrap differently in the two forms of its block.
  const source = useMemo(() => content.replace(/\r\n/g, "\n"), [content]);
  const lines = useMemo(() => {
    const split = source.split("\n");
    if (split.length > 1 && split[split.length - 1] === "") split.pop();
    return split;
  }, [source]);

  const key = `${path ?? ""}\n${content.length}\n${content.slice(0, 64)}`;
  useEffect(() => {
    let active = true;
    if (!path || content.length > 120_000) return;
    void import("@/lib/documents/code-highlighter").then((mod) => {
      if (!active) return;
      const lang = mod.extToHljsLang(path);
      const htmlLines = mod.highlightCodeLines(source, path);
      setHighlighted({ key, lines: htmlLines, lang });
    }).catch(() => {
      if (active) setHighlighted(null);
    });
    return () => { active = false; };
  }, [content, source, path, key]);

  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return [];
    const hitLines: number[] = [];
    lines.forEach((line, index) => {
      if (line.toLowerCase().includes(q)) hitLines.push(index);
    });
    return hitLines;
  }, [lines, query]);

  const opened = line ? Math.min(line, lines.length) - 1 : -1;
  useLayoutEffect(() => {
    lineRefs.current[opened]?.scrollIntoView({ block: "center" });
  }, [opened]);

  const jumpToMatch = (delta: number) => {
    if (!matches.length) return;
    const next = (matchCursor + delta + matches.length) % matches.length;
    // The match's lines may be off screen and not drawn yet.
    flushSync(() => setMatchCursor(next));
    lineRefs.current[matches[next]]?.scrollIntoView({ block: "center" });
  };

  const copySource = () => {
    void navigator.clipboard?.writeText(content).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    }).catch(() => undefined);
  };

  const activeHighlight = path && content.length <= 120_000 && highlighted?.key === key ? highlighted : null;
  const activeHtml = activeHighlight?.lines ?? null;
  const langLabel = activeHighlight?.lang ?? null;
  const matchSet = useMemo(() => new Set(matches.length || opened < 0 ? matches : [opened]), [matches, opened]);

  return (
    <div
      tabIndex={0}
      className="flex h-full min-h-0 flex-1 flex-col outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-(--focus-ring)"
      onKeyDown={(event) => {
        if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "f") {
          event.preventDefault();
          if (findOpen) {
            searchInputRef.current?.focus();
            searchInputRef.current?.select();
          } else {
            setFindOpen(true);
            requestAnimationFrame(() => {
              searchInputRef.current?.focus();
              searchInputRef.current?.select();
            });
          }
        }
      }}
    >
      <PreviewToolbar label={text("Code controls", "代码控制")}>
        {langLabel ? <span className={previewStyles.meta}>{langLabel}</span> : null}
        <span className={previewStyles.meta}>{text(`${lines.length} lines`, `${lines.length} 行`)}</span>
        <ToolbarSpacer />
        <SearchToggle open={findOpen} keys={platformKeys("⌘F")} onToggle={() => { setFindOpen(!findOpen); if (findOpen) setQuery(""); }} />
        <ToolbarButton icon={WrapText} label={text("Wrap lines", "自动换行")} pressed={wordWrap} onClick={() => setWordWrap((v) => !v)} />
        <ToolbarButton icon={copied ? Check : Copy} label={copied ? text("Copied", "已复制") : text("Copy", "复制")} onClick={copySource} />
      </PreviewToolbar>
      {findOpen ? (
        <FindBar inputRef={searchInputRef} value={query} placeholder={text("Find in file", "在文件中查找")}
          count={{ current: matches.length ? (matchCursor % matches.length) + 1 : 0, total: matches.length }}
          onChange={(value) => { setQuery(value); setMatchCursor(0); }}
          onNext={() => jumpToMatch(1)} onPrevious={() => jumpToMatch(-1)}
          onClose={() => { setFindOpen(false); setQuery(""); }} />
      ) : null}
      <div data-code-scroll="" className="min-h-0 flex-1 overflow-auto p-[12px_14px]">
        <pre className={`${styles.code} ${wordWrap ? styles.codeWrap : ""}`}>
          {Array.from({ length: Math.ceil(lines.length / BLOCK_LINES) }, (_, block) => (
            <LineBlock
              key={block}
              lines={lines}
              html={activeHtml}
              first={block * BLOCK_LINES}
              matches={matchSet}
              held={Math.floor(matches[matchCursor] / BLOCK_LINES) === block || (opened >= 0 && Math.floor(opened / BLOCK_LINES) === block)}
              lineRefs={lineRefs}
            />
          ))}
        </pre>
      </div>
    </div>
  );
}
