"use client";

import { useMemo, useRef, useState } from "react";
import { fileExtension } from "@/lib/documents/file-formats";
import { useTranslation } from "@/lib/i18n";
import styles from "../files-panel.module.css";
import previewStyles from "./preview.module.css";

/**
 * EditorArea — plain-text editor with line-number gutter, Tab indent,
 * Word Wrap toggle, and inline Cmd/Ctrl+F Find & Replace bar.
 */
export function EditorArea({
  value,
  onChange,
  path,
}: {
  value: string;
  onChange: (value: string) => void;
  path?: string;
}) {
  const { text } = useTranslation();
  const gutterRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const findInputRef = useRef<HTMLInputElement>(null);
  const [wordWrap, setWordWrap] = useState(false);
  const [findOpen, setFindOpen] = useState(false);
  const [findQuery, setFindQuery] = useState("");
  const [replaceQuery, setReplaceQuery] = useState("");
  const [matchCase, setMatchCase] = useState(false);
  const [cursorInfo, setCursorInfo] = useState("Ln 1, Col 1");

  const lineCount = value.split("\n").length;
  const gutter = useMemo(
    () => Array.from({ length: lineCount }, (_, i) => i + 1).join("\n"),
    [lineCount],
  );

  const matchCount = useMemo(() => {
    if (!findOpen || !findQuery) return 0;
    const hay = matchCase ? value : value.toLowerCase();
    const needle = matchCase ? findQuery : findQuery.toLowerCase();
    let count = 0;
    let pos = 0;
    while ((pos = hay.indexOf(needle, pos)) !== -1) {
      count += 1;
      pos += Math.max(1, needle.length);
    }
    return count;
  }, [findOpen, findQuery, matchCase, value]);

  const updateCursor = (el: HTMLTextAreaElement) => {
    const pos = el.selectionStart ?? 0;
    const before = el.value.slice(0, pos);
    const lines = before.split("\n");
    setCursorInfo(`Ln ${lines.length}, Col ${lines[lines.length - 1].length + 1}`);
  };

  const closeFind = () => {
    setFindOpen(false);
    requestAnimationFrame(() => textareaRef.current?.focus());
  };

  const findNext = (backwards = false) => {
    const el = textareaRef.current;
    if (!el || !findQuery) return;
    const hay = matchCase ? el.value : el.value.toLowerCase();
    const needle = matchCase ? findQuery : findQuery.toLowerCase();
    const start = backwards
      ? Math.max(0, (el.selectionStart ?? 0) - 1)
      : (el.selectionEnd ?? 0);
    let idx = backwards ? hay.lastIndexOf(needle, start) : hay.indexOf(needle, start);
    if (idx < 0) idx = backwards ? hay.lastIndexOf(needle) : hay.indexOf(needle);
    if (idx < 0) return;
    el.focus();
    el.setSelectionRange(idx, idx + findQuery.length);
    updateCursor(el);
  };

  const replaceOne = () => {
    const el = textareaRef.current;
    if (!el || !findQuery) return;
    const selected = el.value.slice(el.selectionStart ?? 0, el.selectionEnd ?? 0);
    const matches = matchCase ? selected === findQuery : selected.toLowerCase() === findQuery.toLowerCase();
    if (!matches) {
      findNext(false);
      return;
    }
    const start = el.selectionStart ?? 0;
    const end = el.selectionEnd ?? start;
    const next = el.value.slice(0, start) + replaceQuery + el.value.slice(end);
    onChange(next);
    requestAnimationFrame(() => {
      if (!textareaRef.current) return;
      textareaRef.current.focus();
      textareaRef.current.setSelectionRange(start, start + replaceQuery.length);
      findNext(false);
    });
  };

  const replaceAll = () => {
    if (!findQuery) return;
    if (matchCase) {
      onChange(value.split(findQuery).join(replaceQuery));
    } else {
      const escaped = findQuery.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      onChange(value.replace(new RegExp(escaped, "gi"), () => replaceQuery));
    }
  };

  const applyIndent = (el: HTMLTextAreaElement, unindent: boolean) => {
    const start = el.selectionStart ?? 0;
    const end = el.selectionEnd ?? 0;
    if (!unindent && start === end) {
      if (typeof document.execCommand === "function" && document.execCommand("insertText", false, "  ")) return;
      const next = el.value.slice(0, start) + "  " + el.value.slice(end);
      onChange(next);
      requestAnimationFrame(() => el.setSelectionRange(start + 2, start + 2));
      return;
    }
    const lineStart = el.value.lastIndexOf("\n", Math.max(0, start - 1)) + 1;
    const blockEndIdx = el.value.indexOf("\n", end);
    const lineEnd = blockEndIdx < 0 ? el.value.length : blockEndIdx;
    const block = el.value.slice(lineStart, lineEnd);
    const lines = block.split("\n");
    const nextLines = lines.map((line) => (unindent ? line.replace(/^ {1,2}|^\t/, "") : `  ${line}`));
    const replaced = nextLines.join("\n");
    const next = el.value.slice(0, lineStart) + replaced + el.value.slice(lineEnd);
    onChange(next);
    requestAnimationFrame(() => el.setSelectionRange(lineStart, lineStart + replaced.length));
  };

  return (
    <div
      className="flex h-full min-h-0 flex-col"
      onKeyDown={(event) => {
        if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "f") {
          event.preventDefault();
          if (findOpen) {
            findInputRef.current?.focus();
            findInputRef.current?.select();
          } else {
            setFindOpen(true);
            requestAnimationFrame(() => {
              findInputRef.current?.focus();
              findInputRef.current?.select();
            });
          }
        }
      }}
    >
      {findOpen ? (
        <div className={`${previewStyles.controls} flex`}>
          <div className={`${previewStyles.subtoolbar} w-full`}>
            <input
              ref={findInputRef}
              autoFocus
              value={findQuery}
              onChange={(event) => setFindQuery(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") { event.preventDefault(); findNext(event.shiftKey); }
                if (event.key === "Escape") { event.preventDefault(); closeFind(); }
              }}
              placeholder={text("Find…", "查找…")}
              aria-label={text("Find in file", "在文件中查找")}
              className="w-36"
            />
            {findQuery ? (
              <span className={previewStyles.meta}>
                {text(`${matchCount} matches`, `${matchCount} 处`)}
              </span>
            ) : null}
            <div className="inline-flex shrink-0 items-center gap-0.5">
              <button type="button" onClick={() => findNext(true)}>{text("Prev", "上一个")}</button>
              <button type="button" onClick={() => findNext(false)}>{text("Next", "下一个")}</button>
            </div>
            <span className={previewStyles.sep} aria-hidden="true" />
            <input
              value={replaceQuery}
              onChange={(event) => setReplaceQuery(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Escape") { event.preventDefault(); closeFind(); }
              }}
              placeholder={text("Replace…", "替换…")}
              aria-label={text("Replace with", "替换为")}
              className="w-32"
            />
            <div className="inline-flex shrink-0 items-center gap-0.5">
              <button type="button" onClick={replaceOne}>{text("Replace", "替换")}</button>
              <button type="button" onClick={replaceAll}>{text("All", "全部")}</button>
            </div>
            <span className="flex-1" />
            <button type="button" aria-pressed={matchCase} onClick={() => setMatchCase((v) => !v)}>Aa</button>
            <button type="button" aria-label={text("Close find", "关闭查找")} onClick={closeFind}>×</button>
          </div>
        </div>
      ) : null}
      <div className={styles.editorWrap}>
        <div ref={gutterRef} className={styles.editorGutter} aria-hidden="true">
          {gutter}
        </div>
        <textarea
          ref={textareaRef}
          className={styles.editorTextarea}
          value={value}
          onChange={(e) => { onChange(e.target.value); updateCursor(e.currentTarget); }}
          onClick={(e) => updateCursor(e.currentTarget)}
          onKeyUp={(e) => updateCursor(e.currentTarget)}
          onKeyDown={(e) => {
            if (e.key === "Tab") {
              e.preventDefault();
              applyIndent(e.currentTarget, e.shiftKey);
            }
          }}
          onScroll={(e) => {
            if (gutterRef.current)
              gutterRef.current.scrollTop = e.currentTarget.scrollTop;
          }}
          wrap={wordWrap ? "soft" : "off"}
          spellCheck={false}
          style={wordWrap ? { whiteSpace: "pre-wrap" } : undefined}
        />
      </div>
      <div className={`${previewStyles.controls} flex`}>
        <div className={`${previewStyles.subtoolbar} w-full justify-end border-t border-b-0`}>
          {path ? <span className={previewStyles.meta}>{fileExtension(path).toUpperCase() || "TXT"}</span> : null}
          <span className={previewStyles.meta}>{cursorInfo}</span>
          <span className="flex-1" />
          <div className="inline-flex shrink-0 items-center gap-0.5">
            <button type="button" aria-pressed={wordWrap} onClick={() => setWordWrap((v) => !v)}>
              {text("Wrap", "自动换行")}
            </button>
            <button
              type="button"
              aria-pressed={findOpen}
              onClick={() => {
                if (findOpen) closeFind();
                else setFindOpen(true);
              }}
            >
              {text("Find", "查找")}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
