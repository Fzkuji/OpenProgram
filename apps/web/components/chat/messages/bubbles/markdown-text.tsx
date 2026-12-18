"use client";

/** A reply's prose: rendered whole when it is opened finished, chunk by chunk
 *  when it was written before the reader's eyes. */
import { memo, useLayoutEffect, useRef, useState } from "react";

import { typesetMath } from "@/lib/runtime-bridge/dom/markdown-render";
import { renderMermaidLazily } from "@/lib/chat/markdown/mermaid-lazy";
import { mountVisualsIn } from "@/lib/chat/markdown/visual-frames";
import { partOpen, partWritten } from "@/lib/chat/markdown/written-parts";
import { MarkdownChunks } from "@/lib/chat/markdown/streaming-blocks";
import { renderMarkdown } from "./markdown";

const PROSE = "chat-text message-content";

const SettledMarkdown = memo(function SettledMarkdown({ text, className }: { text: string; className: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const html = renderMarkdown(text, { deferLocalImages: true });
  useLayoutEffect(() => {
    if (ref.current) {
      typesetMath(ref.current);
      renderMermaidLazily(ref.current);
      mountVisualsIn(ref.current);
    }
  }, [html]);
  return (
    <div
      ref={ref}
      className={className}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
});

interface DrawnMarkdown {
  host: HTMLElement;
  split: MarkdownChunks;
  /** The chunks in the DOM: where each lies in the text, its nodes, and the
   *  part of the column that holds them. */
  chunks: { start: number; end: number; nodes: ChildNode[]; part: HTMLElement }[];
}

/** Blocks of one part of the column. A long text is a row of parts, each a
 *  `.md-rendered` column like the one a settled reply draws. */
const PART_BLOCKS = 40;
/** Blocks with no margin of their own toward their neighbours: between two of
 *  them the gap is the column's, so a new part may start there unseen. */
const EVEN_BLOCK = "p, ul, ol, blockquote, .md-code";

function newPart(host: HTMLElement): HTMLElement {
  const part = document.createElement("span");
  part.className = "md-rendered";
  host.append(part);
  return part;
}

/** Where the next blocks go: the last part, or a new one once it is full.
 *  The text's first part is always there. */
function partFor(host: HTMLElement, next: Element | null): HTMLElement {
  const last = host.lastElementChild as HTMLElement;
  const before = last.previousElementSibling as HTMLElement | null;
  if (before && !last.childElementCount) {
    if (next?.matches(EVEN_BLOCK)) return last;
    // Its first block turned into one with margins (a table's first line is
    // a paragraph until its second comes): it belongs to the part before.
    last.remove();
    partOpen(before);
    return before;
  }
  if (last.childElementCount < PART_BLOCKS || !next?.matches(EVEN_BLOCK) || !last.lastElementChild?.matches(EVEN_BLOCK)) return last;
  partWritten(last);
  return newPart(host);
}

/** Text a reply writes, or has written while it was drawn here. Finished
 *  top-level chunks keep their DOM (typeset math included); each delta reads
 *  what it adds and re-renders the open last chunk. The reply's end adds
 *  nothing, so it draws nothing. */
function WrittenMarkdown({ text, className }: { text: string; className: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const drawn = useRef<DrawnMarkdown | null>(null);
  useLayoutEffect(() => {
    const host = ref.current;
    if (!host) return;
    if (drawn.current?.host !== host) {
      host.replaceChildren();
      newPart(host);
      drawn.current = { host, split: new MarkdownChunks(), chunks: [] };
    }
    const { split, chunks } = drawn.current;
    const { starts, grew } = split.of(text);
    const endOf = (at: number) => starts[at + 1] ?? text.length;
    // In a text that only grew, a chunk in the same place is the same chunk.
    let kept = grew ? Math.min(chunks.length, starts.length) : 0;
    while (kept > 0 && (chunks[kept - 1].start !== starts[kept - 1] || chunks[kept - 1].end !== endOf(kept - 1))) kept--;
    const open = chunks[kept]?.part;
    for (const chunk of chunks.splice(kept)) chunk.nodes.forEach((node) => node.remove());
    // What is written again goes on in the part it was in.
    if (open) {
      while (host.lastElementChild !== open) host.lastElementChild?.remove();
      partOpen(open);
    }
    for (let at = kept; at < starts.length; at += 1) {
      const start = starts[at], end = endOf(at);
      const box = document.createElement("div");
      box.innerHTML = renderMarkdown(text.slice(start, end), { cache: at < starts.length - 1, deferLocalImages: true });
      typesetMath(box);
      const hasDiagram = !!box.querySelector("code.language-mermaid"), hasVisual = !!box.querySelector(".op-visual");
      const rendered = box.firstElementChild?.classList.contains("md-rendered") ? box.firstElementChild : box;
      const nodes = Array.from(rendered.childNodes);
      const part = partFor(host, rendered.firstElementChild);
      part.append(...nodes);
      chunks.push({ start, end, nodes, part });
      if (hasDiagram) renderMermaidLazily(host);
      if (hasVisual) mountVisualsIn(host);
    }
  }, [text]);
  return <div ref={ref} className={className} />;
}

/** A finished text renders whole at once. One that was drawn while it was
 *  written stays as it was drawn: its chunks are what the whole text draws
 *  (streaming-blocks.ts). */
export function MarkdownText({ text, streaming = false, className = PROSE }: {
  text: string;
  streaming?: boolean;
  className?: string;
}) {
  const [written, setWritten] = useState(streaming);
  if (streaming && !written) setWritten(true);
  return written ? <WrittenMarkdown text={text} className={className} /> : <SettledMarkdown text={text} className={className} />;
}
