"use client";

import { useEffect, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import type { DocumentIdentity } from "@/lib/files/document/document-types";
import previewStyles from "./preview.module.css";

type DocxBlock =
  | { type: "heading" | "paragraph"; text: string }
  | { type: "table"; rows: string[][] };

type OfficePreviewPayload =
  | { kind: "docx"; blocks: DocxBlock[] }
  | { kind: "xlsx"; sheets: { name: string; rows: string[][] }[] }
  | { kind: "pptx"; slides: { index: number; title: string; texts: string[] }[] };

/** Lightweight read-only Office/ODF fallback preview rendered when ONLYOFFICE is unavailable. */
export function OfficeFallbackPreview({ identity }: { identity: DocumentIdentity }) {
  const { text } = useTranslation();
  const query = identity.kind === "project"
    ? `project_id=${encodeURIComponent(identity.projectId)}&path=${encodeURIComponent(identity.path)}`
    : `path=${encodeURIComponent(identity.path)}${identity.sessionId ? `&session_id=${encodeURIComponent(identity.sessionId)}` : ""}`;
  const [result, setResult] = useState<{ query: string; data?: OfficePreviewPayload; error?: string } | null>(null);
  const [sheetSelection, setSheetSelection] = useState<{ query: string; index: number }>({ query, index: 0 });

  useEffect(() => {
    const abort = new AbortController();
    fetch(`/api/documents/office-preview?${query}`, { signal: abort.signal, cache: "no-store" })
      .then(async (response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return (await response.json()) as OfficePreviewPayload;
      })
      .then((payload) => { if (!abort.signal.aborted) setResult({ query, data: payload }); })
      .catch((failure) => {
        if (!abort.signal.aborted) setResult({ query, error: failure instanceof Error ? failure.message : String(failure) });
      });
    return () => abort.abort();
  }, [query]);

  const activeResult = result?.query === query ? result : null;
  const error = activeResult?.error ?? null;
  const data = activeResult?.data ?? null;
  const sheetIndex = sheetSelection.query === query ? sheetSelection.index : 0;

  if (error) {
    return (
      <div className="p-4 text-center text-fs-xs text-(--text-muted)">
        {text("Lightweight preview unavailable for this file.", "此文件暂不支持轻量预览。")}
      </div>
    );
  }
  if (!data) return null;

  if (data.kind === "docx") {
    return (
      <div className="mx-auto w-full max-w-3xl space-y-3 p-5 text-fs-sm text-(--text-primary)">
        {data.blocks.length === 0 ? (
          <p className="text-(--text-muted)">{text("Empty document.", "空文档。")}</p>
        ) : data.blocks.map((block, idx) => {
          if (block.type !== "table") {
            return block.type === "heading"
              ? <h3 key={idx} className="text-fs-md font-semibold text-(--text-bright)">{block.text}</h3>
              : <p key={idx} className="leading-relaxed">{block.text}</p>;
          }
          return (
            <div key={idx} className="overflow-auto rounded-md border border-(--border-light)">
              <table className="w-full border-collapse text-left text-fs-xs">
                <tbody>
                  {block.rows.map((row, rIdx) => (
                    <tr key={rIdx}>
                      {row.map((cell, cIdx) => (
                        <td key={cIdx} className="border-b border-r border-(--border-light) px-2 py-1">{cell}</td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        })}
      </div>
    );
  }

  if (data.kind === "xlsx") {
    const sheet = data.sheets[sheetIndex];
    return (
      <div className="flex min-h-0 flex-1 flex-col">
        {data.sheets.length > 1 ? (
          <div className={previewStyles.subtoolbar} role="tablist" aria-label={text("Sheets", "工作表")}>
            {data.sheets.map((item, idx) => (
              <button
                key={item.name + idx}
                type="button"
                role="tab"
                className={previewStyles.subtoolbarButton}
                aria-selected={idx === sheetIndex}
                aria-pressed={idx === sheetIndex}
                onClick={() => setSheetSelection({ query, index: idx })}
              >
                {item.name}
              </button>
            ))}
          </div>
        ) : null}
        <div className="min-h-0 flex-1 overflow-auto p-3">
          {!sheet || sheet.rows.length === 0 ? (
            <p className="text-fs-xs text-(--text-muted)">{text("Empty sheet.", "空工作表。")}</p>
          ) : (
            <table className="w-full border-collapse text-left font-mono text-fs-xs">
              <tbody>
                {sheet.rows.map((row, rIdx) => (
                  <tr key={rIdx} className={rIdx === 0 ? "bg-(--bg-secondary) font-medium" : undefined}>
                    {row.map((cell, cIdx) => (
                      <td key={cIdx} className="border border-(--border-light) px-2 py-1">{cell}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>
    );
  }

  return (
    <div className="mx-auto w-full max-w-3xl space-y-3 p-4">
      {data.slides.length === 0 ? (
        <p className="text-fs-xs text-(--text-muted)">{text("No slide text found.", "未检测到幻灯片文本。")}</p>
      ) : data.slides.map((slide) => (
        <section key={slide.index} className="rounded-md border border-(--border-light) bg-(--bg-secondary) p-4">
          <div className="mb-1 text-fs-xs text-(--text-muted)">
            {text(`Slide ${slide.index}`, `第 ${slide.index} 页`)}
          </div>
          <h4 className="mb-2 text-fs-sm font-semibold text-(--text-bright)">{slide.title}</h4>
          {slide.texts.length ? (
            <ul className="list-disc space-y-1 pl-4 text-fs-xs text-(--text-primary)">
              {slide.texts.map((line, i) => <li key={i}>{line}</li>)}
            </ul>
          ) : null}
        </section>
      ))}
    </div>
  );
}

export default OfficeFallbackPreview;
