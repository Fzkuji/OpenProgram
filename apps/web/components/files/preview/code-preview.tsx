"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import styles from "../files-panel.module.css";
import previewStyles from "./preview.module.css";

/** Read-only code/text viewer with line numbers, lazy syntax highlighting,
 *  word-wrap toggle, copy button, and Cmd/Ctrl+F search. */
export function NumberedCode({ content, path }: { content: string; path?: string }) {
  const { text } = useTranslation();
  const [wordWrap, setWordWrap] = useState(false);
  const [query, setQuery] = useState("");
  const [copied, setCopied] = useState(false);
  const [highlighted, setHighlighted] = useState<{ key: string; lines: string[] | null; lang: string | null } | null>(null);
  const lineRefs = useRef<Array<HTMLDivElement | null>>([]);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const [matchCursor, setMatchCursor] = useState(0);

  const lines = useMemo(() => {
    const split = content.split("\n");
    if (split.length > 1 && split[split.length - 1] === "") split.pop();
    return split;
  }, [content]);

  const key = `${path ?? ""}\n${content.length}\n${content.slice(0, 64)}`;
  useEffect(() => {
    let active = true;
    if (!path || content.length > 120_000) return;
    void import("@/lib/documents/code-highlighter").then((mod) => {
      if (!active) return;
      const lang = mod.extToHljsLang(path);
      const htmlLines = mod.highlightCodeLines(content, path);
      setHighlighted({ key, lines: htmlLines, lang });
    }).catch(() => {
      if (active) setHighlighted(null);
    });
    return () => { active = false; };
  }, [content, path, key]);

  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return [];
    const hitLines: number[] = [];
    lines.forEach((line, index) => {
      if (line.toLowerCase().includes(q)) hitLines.push(index);
    });
    return hitLines;
  }, [lines, query]);

  const jumpToMatch = (delta: number) => {
    if (!matches.length) return;
    const next = (matchCursor + delta + matches.length) % matches.length;
    setMatchCursor(next);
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
  const matchSet = useMemo(() => new Set(matches), [matches]);

  return (
    <div
      className="flex h-full min-h-0 flex-1 flex-col"
      onKeyDown={(event) => {
        if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "f") {
          event.preventDefault();
          searchInputRef.current?.focus();
          searchInputRef.current?.select();
        }
      }}
    >
      <div className={`${previewStyles.controls} flex`}>
        <div className={`${previewStyles.subtoolbar} w-full`}>
          <input
            ref={searchInputRef}
            type="search"
            value={query}
            onChange={(event) => { setQuery(event.target.value); setMatchCursor(0); }}
            onKeyDown={(event) => {
              if (event.key === "Enter") { event.preventDefault(); jumpToMatch(event.shiftKey ? -1 : 1); }
            }}
            placeholder={text("Find in file…", "在文件中查找…")}
            aria-label={text("Find in code", "在代码中查找")}
            className="w-36"
          />
          {query.trim() ? (
            <div className="inline-flex shrink-0 items-center gap-0.5">
              <span className={previewStyles.meta}>
                {matches.length ? `${(matchCursor % matches.length) + 1} / ${matches.length}` : "0 / 0"}
              </span>
              <button type="button" disabled={!matches.length} onClick={() => jumpToMatch(-1)}>↑</button>
              <button type="button" disabled={!matches.length} onClick={() => jumpToMatch(1)}>↓</button>
            </div>
          ) : null}
          <span className="flex-1" />
          {langLabel ? <span className={previewStyles.meta}>{langLabel}</span> : null}
          <span className={previewStyles.meta}>{text(`${lines.length} lines`, `${lines.length} 行`)}</span>
          <span className={previewStyles.sep} aria-hidden="true" />
          <div className="inline-flex shrink-0 items-center gap-0.5">
            <button type="button" aria-pressed={wordWrap} onClick={() => setWordWrap((v) => !v)}>
              {text("Wrap", "自动换行")}
            </button>
            <button type="button" onClick={copySource}>
              {copied ? text("Copied", "已复制") : text("Copy", "复制")}
            </button>
          </div>
        </div>
      </div>
      <div className="min-h-0 flex-1 overflow-auto p-[12px_14px]">
        <pre className={`${styles.code} ${wordWrap ? styles.codeWrap : ""}`}>
          {lines.map((line, index) => (
            <div
              key={index}
              ref={(node) => { lineRefs.current[index] = node; }}
              className={`${styles.codeLine} ${matchSet.has(index) ? styles.codeLineMatch : ""}`}
            >
              <span className={styles.lineNo}>{index + 1}</span>
              {activeHtml && activeHtml[index] !== undefined ? (
                <span
                  className={styles.lineText}
                  dangerouslySetInnerHTML={{ __html: activeHtml[index] || " " }}
                />
              ) : (
                <span className={styles.lineText}>{line || " "}</span>
              )}
            </div>
          ))}
        </pre>
      </div>
    </div>
  );
}
