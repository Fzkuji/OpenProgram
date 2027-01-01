"use client";

import { Eye, EyeOff } from "lucide-react";
import { PreviewToolbar, ToolbarButton, ToolbarSpacer } from "./toolbar/preview-toolbar";
import { memo, startTransition, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { Markdown } from "@/lib/format-utils/markdown";
import markdownStyles from "./markdown-preview.module.css";
import previewStyles from "./preview.module.css";

interface NotebookOutput {
  output_type?: string;
  text?: string | string[];
  data?: Record<string, string | string[]>;
  ename?: string;
  evalue?: string;
  traceback?: string[];
}

interface NotebookCell {
  cell_type?: string;
  source?: string | string[];
  execution_count?: number | null;
  outputs?: NotebookOutput[];
}

interface NotebookDoc {
  cells?: NotebookCell[];
  metadata?: { kernelspec?: { display_name?: string; language?: string } };
}

function joinLines(value?: string | string[]): string {
  if (Array.isArray(value)) return value.join("");
  return typeof value === "string" ? value : "";
}

function stripAnsi(value: string): string {
  return value.replace(/\x1b\[[0-9;]*m/g, "");
}

const CELL_VISIBILITY_STYLE = {
  contentVisibility: "auto",
  containIntrinsicSize: "auto 180px",
  contain: "layout style",
} as const;

const NotebookCodeBlock = memo(function NotebookCodeBlock({
  code,
  lang,
  shouldHighlight,
}: {
  code: string;
  lang: string;
  shouldHighlight: boolean;
}) {
  const codeKey = `${lang}:${code.length}:${code.slice(0, 64)}`;
  const [highlighted, setHighlighted] = useState<{ key: string; lines: string[] } | null>(null);
  useEffect(() => {
    let active = true;
    if (!shouldHighlight || !code || code.length > 50_000) return;
    const syntheticPath = `cell.${lang === "python" || !lang ? "py" : lang}`;
    void import("@/lib/documents/code-highlighter-core").then(async (mod) => {
      if (!active) return;
      const htmlLines = await mod.highlightCodeLinesAsync(code, syntheticPath);
      if (!active) return;
      startTransition(() => {
        setHighlighted(htmlLines ? { key: codeKey, lines: htmlLines } : null);
      });
    }).catch(() => {
      if (active) setHighlighted(null);
    });
    return () => { active = false; };
  }, [code, lang, codeKey, shouldHighlight]);

  const activeLines = code && code.length <= 50_000 && highlighted?.key === codeKey ? highlighted.lines : null;
  if (!activeLines) {
    return <pre className="min-w-0 flex-1 overflow-auto font-mono text-fs-xs text-(--text-primary)">{code}</pre>;
  }
  return (
    <pre className="min-w-0 flex-1 overflow-auto font-mono text-fs-xs text-(--text-primary)">
      {activeLines.map((lineHtml, idx) => (
        <div key={idx} dangerouslySetInnerHTML={{ __html: lineHtml || " " }} />
      ))}
    </pre>
  );
});

const NotebookOutputs = memo(function NotebookOutputs({ outputs }: { outputs: NotebookOutput[] }) {
  const { text } = useTranslation();
  return (
    <div className="space-y-2 border-t border-(--border-light) bg-(--bg-primary) p-3 pl-14">
      {outputs.map((out, outIdx) => {
        if (out.output_type === "error") {
          const tb = (out.traceback ?? []).map(stripAnsi).join("\n");
          return (
            <pre key={outIdx} className="overflow-auto font-mono text-fs-xs text-(--accent-red)">
              {tb || `${out.ename ?? text("Error", "错误")}: ${out.evalue ?? ""}`}
            </pre>
          );
        }
        const imgPng = joinLines(out.data?.["image/png"]);
        const imgJpg = joinLines(out.data?.["image/jpeg"]);
        const imgSvg = joinLines(out.data?.["image/svg+xml"]);
        const textOut = joinLines(out.text ?? out.data?.["text/plain"]);
        return (
          <div key={outIdx} className="space-y-2">
            {imgPng ? (
              <img
                src={`data:image/png;base64,${imgPng.trim()}`}
                alt={text("Notebook output", "Notebook 输出")}
                loading="lazy"
                decoding="async"
                className="max-w-full"
              />
            ) : null}
            {imgJpg ? (
              <img
                src={`data:image/jpeg;base64,${imgJpg.trim()}`}
                alt={text("Notebook output", "Notebook 输出")}
                loading="lazy"
                decoding="async"
                className="max-w-full"
              />
            ) : null}
            {imgSvg ? (
              <img
                src={`data:image/svg+xml;charset=utf-8,${encodeURIComponent(
                  /\bxmlns\s*=/i.test(imgSvg) ? imgSvg : imgSvg.replace(/<svg\b/i, '<svg xmlns="http://www.w3.org/2000/svg"'),
                )}`}
                alt={text("Notebook output", "Notebook 输出")}
                loading="lazy"
                decoding="async"
                className="max-w-full"
              />
            ) : null}
            {textOut ? (
              <pre className="overflow-auto font-mono text-fs-xs text-(--text-secondary)">{textOut}</pre>
            ) : null}
          </div>
        );
      })}
    </div>
  );
});

const NotebookCodeCell = memo(function NotebookCodeCell({
  index,
  execLabel,
  code,
  lang,
  shouldHighlight,
  outputs,
  showOutputs,
  registerCell,
}: {
  index: number;
  execLabel: string;
  code: string;
  lang: string;
  shouldHighlight: boolean;
  outputs?: NotebookOutput[];
  showOutputs: boolean;
  registerCell: (index: number, el: HTMLDivElement | null) => void;
}) {
  const { text } = useTranslation();
  const [copied, setCopied] = useState(false);

  const copyCode = () => {
    void navigator.clipboard?.writeText(code).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    }).catch(() => undefined);
  };

  return (
    <div
      ref={(el) => registerCell(index, el)}
      style={CELL_VISIBILITY_STYLE}
      className="group overflow-hidden rounded-md border border-(--border-light) bg-(--bg-secondary)"
    >
      <div className="flex items-start gap-2 p-3">
        <span className="w-10 shrink-0 font-mono text-fs-xs text-(--text-muted)">{execLabel}</span>
        <NotebookCodeBlock code={code} lang={lang} shouldHighlight={shouldHighlight} />
        <button
          type="button"
          className="shrink-0 rounded-sm border border-transparent px-1.5 py-0.5 text-fs-xs text-(--text-muted) opacity-0 transition-opacity hover:bg-(--bg-hover) hover:text-(--text-primary) group-hover:opacity-100 focus:opacity-100"
          onClick={copyCode}
        >
          {copied ? text("Copied", "已复制") : text("Copy", "复制")}
        </button>
      </div>
      {showOutputs && outputs?.length ? <NotebookOutputs outputs={outputs} /> : null}
    </div>
  );
});

const NotebookMarkdownCell = memo(function NotebookMarkdownCell({ body }: { body: string }) {
  return (
    <div
      style={CELL_VISIBILITY_STYLE}
      className={`${markdownStyles.document} ${markdownStyles.compact} rounded-md px-2 py-1`}
    >
      <Markdown source={body} escapeRawHtml />
    </div>
  );
});

/** Safe Jupyter Notebook (`.ipynb`) renderer: Markdown cells use `escapeRawHtml`
 *  with shared document typography, code cells show execution counts + lazy
 *  near-viewport syntax highlighting + copy, and image outputs render via
 *  lazy-decoded data URI `<img>`. */
export function NotebookPreview({ source, fallback, cell: asked }: {
  source: string; fallback: React.ReactNode;
  /** The cell a link names, counted from 1; each request is an object of its own. */
  cell?: { at: number };
}) {
  const { text } = useTranslation();
  const scrollRef = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const [showOutputs, setShowOutputs] = useState(true);
  const cellNodesRef = useRef<Map<number, HTMLDivElement>>(new Map());
  const cellIndexByElRef = useRef<WeakMap<Element, number>>(new WeakMap());
  const observerRef = useRef<IntersectionObserver | null>(null);
  // Highlight the first 12 cells eagerly on open and defer distant cells until
  // they enter the 400px rootMargin around the viewport.
  const [seenCells, setSeenCells] = useState<ReadonlySet<number>>(() => new Set(Array.from({ length: 12 }, (_, i) => i)));

  const parsed = useMemo(() => {
    try {
      const doc = JSON.parse(source) as NotebookDoc;
      if (!doc || !Array.isArray(doc.cells)) return null;
      return doc;
    } catch {
      return null;
    }
  }, [source]);

  const registerCell = useMemo(() => {
    return (index: number, el: HTMLDivElement | null) => {
      const prev = cellNodesRef.current.get(index);
      if (prev && prev !== el) {
        observerRef.current?.unobserve(prev);
        cellNodesRef.current.delete(index);
      }
      if (el) {
        cellNodesRef.current.set(index, el);
        cellIndexByElRef.current.set(el, index);
        observerRef.current?.observe(el);
      }
    };
  }, []);

  useEffect(() => {
    if (!parsed || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((entries) => {
      const newlySeen: number[] = [];
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const idx = cellIndexByElRef.current.get(entry.target);
        if (idx !== undefined) {
          newlySeen.push(idx);
          observer.unobserve(entry.target);
        }
      }
      if (newlySeen.length === 0) return;
      startTransition(() => {
        setSeenCells((prev) => {
          let changed = false;
          for (const idx of newlySeen) if (!prev.has(idx)) { changed = true; break; }
          if (!changed) return prev;
          const next = new Set(prev);
          for (const idx of newlySeen) next.add(idx);
          return next;
        });
      });
    }, { root: scrollRef.current, rootMargin: "400px" });

    observerRef.current = observer;
    for (const el of cellNodesRef.current.values()) {
      observer.observe(el);
    }
    return () => {
      observer.disconnect();
      if (observerRef.current === observer) observerRef.current = null;
    };
  }, [parsed]);

  useEffect(() => {
    if (asked && parsed) list.current?.children[asked.at - 1]?.scrollIntoView({ block: "start" });
  }, [asked, parsed]);

  if (!parsed) {
    return (
      <div className="flex h-full min-h-0 flex-col">
        <div role="alert" className="border-b border-(--border-light) bg-(--bg-secondary) px-3 py-1.5 text-fs-xs">
          {text("Invalid Jupyter Notebook JSON.", "无效的 Jupyter Notebook JSON。")}
        </div>
        <div className="min-h-0 flex-1 overflow-auto">{fallback}</div>
      </div>
    );
  }

  const kernel = parsed.metadata?.kernelspec?.display_name || parsed.metadata?.kernelspec?.language;
  const codeLang = parsed.metadata?.kernelspec?.language || "py";
  const cells = parsed.cells ?? [];

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PreviewToolbar label={text("Notebook controls", "Notebook 控制")}>
        <span className={previewStyles.meta}>{text(`${cells.length} cells`, `${cells.length} 个单元`)}</span>
        {kernel ? (
          <>
            <span className={previewStyles.sep} aria-hidden="true" />
            <span className={previewStyles.meta}>{kernel}</span>
          </>
        ) : null}
        <ToolbarSpacer />
        <ToolbarButton icon={showOutputs ? EyeOff : Eye} label={showOutputs ? text("Hide outputs", "隐藏输出") : text("Show outputs", "显示输出")} showLabel
          pressed={!showOutputs} onClick={() => setShowOutputs((v) => !v)} />
      </PreviewToolbar>
      <div ref={scrollRef} className="min-h-0 flex-1 overflow-auto p-4">
        <div ref={list} className="mx-auto flex w-full max-w-4xl flex-col gap-3">
          {cells.map((cell, index) => {
            const body = joinLines(cell.source);
            if (cell.cell_type === "markdown") {
              return <NotebookMarkdownCell key={index} body={body} />;
            }
            if (cell.cell_type !== "code") {
              return (
                <pre
                  key={index}
                  style={CELL_VISIBILITY_STYLE}
                  className="overflow-auto rounded-md border border-(--border-light) bg-(--bg-secondary) p-3 font-mono text-fs-xs text-(--text-secondary)"
                >
                  {body}
                </pre>
              );
            }
            const execLabel = cell.execution_count != null ? `[${cell.execution_count}]` : "[ ]";
            return (
              <NotebookCodeCell
                key={index}
                index={index}
                execLabel={execLabel}
                code={body}
                lang={codeLang}
                shouldHighlight={seenCells.has(index)}
                outputs={cell.outputs}
                showOutputs={showOutputs}
                registerCell={registerCell}
              />
            );
          })}
        </div>
      </div>
    </div>
  );
}

export default NotebookPreview;
