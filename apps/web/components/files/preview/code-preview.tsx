"use client";

import { memo, startTransition, useEffect, useLayoutEffect, useMemo, useRef, useState, type RefObject } from "react";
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
/** Threshold above which syntax highlighting paints the initial viewport slice
 *  first and defers the remaining full-file pass to avoid blocking open frames. */
const INITIAL_HIGHLIGHT_SLICE_LINES = 150;
const EMPTY_MATCHES: ReadonlySet<number> = new Set();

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

/** Draw one or more blocks in their other form without moving an active,
 *  non-collapsed selection that starts or ends inside any of them.
 *  When no selection touches those blocks, runs `redraw` normally without
 *  `flushSync` so opens and 120Hz scrolling incur zero forced layouts. */
function keepingSelectionAcross(blocks: HTMLElement[], redraw: () => void): void {
  const selection = typeof window !== "undefined" ? window.getSelection() : null;
  if (!selection || selection.isCollapsed || (!selection.anchorNode && !selection.focusNode)) {
    redraw();
    return;
  }
  const { anchorNode, anchorOffset, focusNode, focusOffset } = selection;
  let anchorBlock: HTMLElement | null = null;
  let anchorPoint: { line: number; column: number } | null = null;
  let focusBlock: HTMLElement | null = null;
  let focusPoint: { line: number; column: number } | null = null;
  for (const block of blocks) {
    if (!anchorPoint && anchorNode && block.contains(anchorNode)) {
      anchorPoint = pointIn(block, anchorNode, anchorOffset);
      if (anchorPoint) anchorBlock = block;
    }
    if (!focusPoint && focusNode && block.contains(focusNode)) {
      focusPoint = pointIn(block, focusNode, focusOffset);
      if (focusPoint) focusBlock = block;
    }
    if (anchorPoint && focusPoint) break;
  }
  if (!anchorPoint && !focusPoint) {
    redraw();
    return;
  }
  flushSync(redraw);
  if (!anchorNode || !focusNode) return;
  const [startNode, start] = anchorBlock && anchorPoint ? pointAt(anchorBlock, anchorPoint) : [anchorNode, anchorOffset];
  const [endNode, end] = focusBlock && focusPoint ? pointAt(focusBlock, focusPoint) : [focusNode, focusOffset];
  selection.setBaseAndExtent(startNode, start, endNode, end);
}

/** A run of lines. Off screen it is one element holding their text, so the
 *  page's own search, selection and copy reach every line of the file. */
const LineBlock = memo(function LineBlock({
  lines,
  html,
  htmlOffset,
  first,
  whole,
  near,
  held,
  matches,
  registerBlock,
  lineRefs,
}: {
  lines: string[];
  html: string[] | null;
  htmlOffset: number;
  first: number;
  whole: boolean;
  near: boolean;
  /** Holds the match being shown, or the line the file was opened at. */
  held: boolean;
  matches: ReadonlySet<number>;
  registerBlock: (blockIndex: number, el: HTMLDivElement | null) => void;
  lineRefs: RefObject<Array<HTMLDivElement | null>>;
}) {
  const blockIndex = first / BLOCK_LINES;
  const shown = lines.slice(first, first + BLOCK_LINES);
  const drawn = whole || near || held;

  if (!drawn) {
    return (
      <div
        ref={(el) => registerBlock(blockIndex, el)}
        data-block-index={blockIndex}
        style={{ contain: "layout style" }}
      >
        <div className={styles.codeLines} data-line={first + 1}>
          <span className={styles.lineNo}>{shown.map((_, at) => first + at + 1).join("\n")}</span>
          <span className={styles.lineText}>{shown.map((line) => line || " ").join("\n")}</span>
        </div>
      </div>
    );
  }
  return (
    <div
      ref={(el) => registerBlock(blockIndex, el)}
      data-block-index={blockIndex}
      style={{ contain: "layout style" }}
    >
      {shown.map((line, at) => {
        const index = first + at;
        const htmlIndex = index - htmlOffset;
        const lineHtml = html && htmlIndex >= 0 && htmlIndex < html.length ? html[htmlIndex] : undefined;
        return (
          <div
            key={index}
            data-line={index + 1}
            ref={(node) => { lineRefs.current[index] = node; }}
            className={`${styles.codeLine} ${matches.has(index) ? styles.codeLineMatch : ""}`}
          >
            <span className={styles.lineNo}>{index + 1}</span>
            {lineHtml !== undefined ? (
              <span
                className={styles.lineText}
                dangerouslySetInnerHTML={{ __html: lineHtml || " " }}
              />
            ) : (
              <span className={styles.lineText}>{line || " "}</span>
            )}
          </div>
        );
      })}
    </div>
  );
});

/** Read-only code/text viewer with line numbers, lazy single-language syntax
 *  highlighting, word-wrap toggle, copy button, and Cmd/Ctrl+F search. With
 *  `line` it opens at that line and marks it until a search begins. */
export function NumberedCode({ content, path, line }: { content: string; path?: string; line?: number }) {
  const { text } = useTranslation();
  const [wordWrap, setWordWrap] = useState(false);
  const [query, setQuery] = useState("");
  const [findOpen, setFindOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  const [highlighted, setHighlighted] = useState<{
    key: string;
    lines: string[] | null;
    offset: number;
    lang: string | null;
  } | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const lineRefs = useRef<Array<HTMLDivElement | null>>([]);
  const blockNodesRef = useRef<Map<number, HTMLDivElement>>(new Map());
  const blockIndexByElRef = useRef<WeakMap<Element, number>>(new WeakMap());
  const observerRef = useRef<IntersectionObserver | null>(null);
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

  const whole = lines.length <= DRAWN_WHOLE;
  const blockCount = Math.ceil(lines.length / BLOCK_LINES);
  const opened = line ? Math.min(line, lines.length) - 1 : -1;

  // Track which blocks are near the viewport via ONE shared IntersectionObserver
  // instead of N per-block observers.
  const [nearState, setNearState] = useState<{ key: string; blocks: ReadonlySet<number> }>(() => ({
    key: "",
    blocks: new Set([0]),
  }));
  const key = `${path ?? ""}\n${content.length}\n${content.slice(0, 64)}`;
  const nearBlocks = nearState.key === key ? nearState.blocks : new Set<number>([0]);

  const registerBlock = useMemo(() => {
    return (blockIndex: number, el: HTMLDivElement | null) => {
      const prev = blockNodesRef.current.get(blockIndex);
      if (prev && prev !== el) {
        observerRef.current?.unobserve(prev);
        blockNodesRef.current.delete(blockIndex);
      }
      if (el) {
        blockNodesRef.current.set(blockIndex, el);
        blockIndexByElRef.current.set(el, blockIndex);
        observerRef.current?.observe(el);
      }
    };
  }, []);

  useEffect(() => {
    if (whole || typeof IntersectionObserver === "undefined") {
      observerRef.current?.disconnect();
      observerRef.current = null;
      return;
    }
    const root = scrollRef.current;
    const observer = new IntersectionObserver((entries) => {
      // Collapse duplicate entries per target (keep latest).
      const latest = new Map<Element, IntersectionObserverEntry>();
      for (const entry of entries) latest.set(entry.target, entry);

      const toggles: Array<{ idx: number; intersecting: boolean; el: HTMLElement }> = [];
      for (const [target, entry] of latest) {
        // A hidden pane has no size; it keeps what it drew.
        if (!entry.boundingClientRect.height) continue;
        const idx = blockIndexByElRef.current.get(target);
        if (idx === undefined) continue;
        toggles.push({ idx, intersecting: entry.isIntersecting, el: target as HTMLElement });
      }
      if (toggles.length === 0) return;

      keepingSelectionAcross(
        toggles.map((item) => item.el),
        () => {
          setNearState((prev) => {
            const base = prev.key === key ? prev.blocks : new Set<number>([0]);
            let changed = prev.key !== key;
            const next = new Set(base);
            for (const { idx, intersecting } of toggles) {
              if (intersecting) {
                if (!next.has(idx)) { next.add(idx); changed = true; }
              } else if (next.has(idx)) {
                next.delete(idx);
                changed = true;
              }
            }
            return changed ? { key, blocks: next } : prev;
          });
        },
      );
    }, { root, rootMargin: AHEAD });

    observerRef.current = observer;
    for (const el of blockNodesRef.current.values()) {
      observer.observe(el);
    }
    return () => {
      observer.disconnect();
      if (observerRef.current === observer) observerRef.current = null;
    };
  }, [whole, key, blockCount]);

  useEffect(() => {
    let active = true;
    let deferredTimer: ReturnType<typeof setTimeout> | undefined;
    if (!path || content.length > 120_000) return;

    void import("@/lib/documents/code-highlighter-core").then(async (mod) => {
      if (!active) return;
      const lang = mod.extToHljsLang(path);
      if (!lang) return;
      const loaded = await mod.ensureHljsLanguage(lang);
      if (!active || !loaded) return;

      // For larger files, paint the initial visible window immediately (~2ms)
      // and yield before running the full balanced highlight pass so opening a
      // large TSX/Python file never produces a >50ms LoAF.
      if (lines.length > INITIAL_HIGHLIGHT_SLICE_LINES) {
        const sliceStart = opened >= 0 ? Math.max(0, opened - Math.floor(INITIAL_HIGHLIGHT_SLICE_LINES / 2)) : 0;
        const sliceEnd = Math.min(lines.length, sliceStart + INITIAL_HIGHLIGHT_SLICE_LINES);
        const initialHtml = mod.highlightLoadedLines(lines.slice(sliceStart, sliceEnd).join("\n"), lang);
        if (active && initialHtml) {
          startTransition(() => {
            setHighlighted({ key, lines: initialHtml, offset: sliceStart, lang });
          });
        }
        deferredTimer = setTimeout(() => {
          if (!active) return;
          const fullHtml = mod.highlightLoadedLines(source, lang);
          if (!active) return;
          startTransition(() => {
            setHighlighted({ key, lines: fullHtml, offset: 0, lang });
          });
        }, 16);
      } else {
        const htmlLines = mod.highlightLoadedLines(source, lang);
        if (!active) return;
        startTransition(() => {
          setHighlighted({ key, lines: htmlLines, offset: 0, lang });
        });
      }
    }).catch(() => {
      if (active) setHighlighted(null);
    });

    return () => {
      active = false;
      if (deferredTimer !== undefined) clearTimeout(deferredTimer);
    };
  }, [content, source, lines, path, key, opened]);

  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return [];
    const hitLines: number[] = [];
    lines.forEach((line, index) => {
      if (line.toLowerCase().includes(q)) hitLines.push(index);
    });
    return hitLines;
  }, [lines, query]);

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
  const activeHtmlOffset = activeHighlight?.offset ?? 0;
  const langLabel = activeHighlight?.lang ?? null;
  const matchSet = useMemo(() => {
    if (!matches.length && opened < 0) return EMPTY_MATCHES;
    return new Set(matches.length ? matches : [opened]);
  }, [matches, opened]);

  const activeMatchBlock = matches.length ? Math.floor(matches[matchCursor] / BLOCK_LINES) : -1;
  const openedBlock = opened >= 0 ? Math.floor(opened / BLOCK_LINES) : -1;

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
      <div ref={scrollRef} data-code-scroll="" className="min-h-0 flex-1 overflow-auto p-[12px_14px]">
        <pre className={`${styles.code} ${wordWrap ? styles.codeWrap : ""}`}>
          {Array.from({ length: blockCount }, (_, block) => (
            <LineBlock
              key={block}
              lines={lines}
              html={activeHtml}
              htmlOffset={activeHtmlOffset}
              first={block * BLOCK_LINES}
              whole={whole}
              near={nearBlocks.has(block)}
              held={activeMatchBlock === block || openedBlock === block}
              matches={matchSet}
              registerBlock={registerBlock}
              lineRefs={lineRefs}
            />
          ))}
        </pre>
      </div>
    </div>
  );
}
