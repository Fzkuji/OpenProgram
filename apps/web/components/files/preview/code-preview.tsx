"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import styles from "../files-panel.module.css";
import previewStyles from "./preview.module.css";
import { Check, Copy, WrapText } from "lucide-react";
import { platformKeys } from "@/lib/shortcut-keys";
import { FindBar, PreviewToolbar, SearchToggle, ToolbarButton, ToolbarSpacer } from "./toolbar/preview-toolbar";

/** Read-only code/text viewer with line numbers, lazy syntax highlighting,
 *  word-wrap toggle, copy button, and Cmd/Ctrl+F search. */
export function NumberedCode({ content, path }: { content: string; path?: string }) {
  const { text } = useTranslation();
  const [wordWrap, setWordWrap] = useState(false);
  const [query, setQuery] = useState("");
  const [findOpen, setFindOpen] = useState(false);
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
