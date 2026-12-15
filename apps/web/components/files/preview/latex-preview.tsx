"use client";

import { BookOpen, Code } from "lucide-react";
import { PreviewToolbar, ToolbarChoice, ToolbarSpacer } from "./toolbar/preview-toolbar";
import { useMemo, useRef, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { Markdown } from "@/lib/format-utils/markdown";
import { latexToMarkdown } from "@/lib/documents/latex-to-markdown";
import { DocumentOutlineBar, estimateReadingMinutes, extractMarkdownHeadings } from "./document-outline";
import markdownStyles from "./markdown-preview.module.css";
import previewStyles from "./preview.module.css";

/** Rendered preview for `.tex` documents via structured Markdown + KaTeX math
 *  conversion, sharing the reading-view typography and outline bar with Markdown. */
export function LatexPreview({
  source,
  fallback,
  inDocumentWindow = false,
  readOnly = false,
}: {
  source: string;
  fallback: React.ReactNode;
  inDocumentWindow?: boolean;
  readOnly?: boolean;
}) {
  const { text } = useTranslation();
  const [showSource, setShowSource] = useState(false);
  const articleRef = useRef<HTMLElement>(null);
  const renderedMd = useMemo(() => latexToMarkdown(source), [source]);
  const headings = useMemo(() => (renderedMd ? extractMarkdownHeadings(renderedMd) : []), [renderedMd]);
  const readMinutes = useMemo(() => (renderedMd ? estimateReadingMinutes(renderedMd) : 1), [renderedMd]);
  const showModeToggle = !(inDocumentWindow && !readOnly);

  const navigate = (key: string) => {
    const target = Array.from(articleRef.current?.querySelectorAll<HTMLElement>("[data-section-key]") ?? [])
      .find((el) => el.getAttribute("data-section-key") === key);
    target?.scrollIntoView({ block: "start" });
  };

  if (showSource || !renderedMd) {
    return (
      <div className="flex h-full min-h-0 flex-col">
        {showModeToggle ? (
          <PreviewToolbar label={text("LaTeX controls", "LaTeX 控制")}>
            {renderedMd ? <LatexModes source onChange={setShowSource} /> : null}
            <ToolbarSpacer />
            <span className={previewStyles.meta}>LaTeX</span>
          </PreviewToolbar>
        ) : null}
        <div className="min-h-0 flex-1 overflow-auto">{fallback}</div>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <DocumentOutlineBar
        headings={headings}
        readMinutes={readMinutes}
        onSelect={navigate}
        extraLeft={
          showModeToggle ? (
            <LatexModes source={false} onChange={setShowSource} />
          ) : undefined
        }
        extraRight={<span className={previewStyles.meta}>LaTeX</span>}
      />
      <div className={`${markdownStyles.scroll} min-h-0 flex-1`}>
        <article ref={articleRef} className={markdownStyles.document}>
          <Markdown source={renderedMd} escapeRawHtml />
        </article>
      </div>
    </div>
  );
}

export default LatexPreview;

function LatexModes({ source, onChange }: { source: boolean; onChange: (source: boolean) => void }) {
  const { text } = useTranslation();
  return (
    <ToolbarChoice showLabels label={text("View", "视图")} value={source ? "source" : "rendered"} onChange={(value) => onChange(value === "source")}
      options={[{ value: "rendered", label: text("Rendered", "排版预览"), icon: BookOpen }, { value: "source", label: text("Source", "源码"), icon: Code }]} />
  );
}
