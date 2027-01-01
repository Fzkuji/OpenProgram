"use client";
import { lazy, Suspense, useEffect, useState } from "react";
import type { DocumentController } from "@/lib/files/document/document-controller";
import type { DocumentRequests } from "../preview/place-request";

let pdfPreviewModule: Promise<typeof import("../preview/pdf-preview")> | null = null;
function loadPdfPreviewModule() {
  return pdfPreviewModule ??= import("../preview/pdf-preview").catch((error) => {
    pdfPreviewModule = null;
    throw error;
  });
}

const PdfPreview = lazy(loadPdfPreviewModule);

/** Warm the PDF preview chunk and PDF.js libraries in parallel with document bytes. */
export function prefetchPdfSurface(): void {
  void loadPdfPreviewModule().then((module) => {
    module.prefetchPdfLibraries?.();
  }).catch(() => undefined);
}

/** The owner remounts on editorRevision; autosaved draft bytes retain the editor. */
export function PdfSurface({ bytes, path, controller, readOnly, saveStatus, hideDownload, page, pageSequence, requests, asking, before }: { bytes: Blob; path: string; controller: DocumentController; readOnly: boolean; saveStatus: string; hideDownload?: boolean;
  /** The page to show, asked for again when `pageSequence` changes. */
  page?: number; pageSequence?: number;
  /** What is selected on the pages can be asked to change. */
  requests?: DocumentRequests; asking?: boolean;
  /** The PDF before a change: the lines that differ are marked. */
  before?: Blob }) {
  const [openingBytes] = useState(() => bytes);
  const [sourceUrl] = useState(() => URL.createObjectURL(openingBytes));
  useEffect(() => () => URL.revokeObjectURL(sourceUrl), [sourceUrl]);
  return <Suspense fallback={null}><PdfPreview bytes={openingBytes} sourceUrl={sourceUrl} path={path} controller={readOnly ? undefined : controller} saveStatus={saveStatus} hideDownload={hideDownload} page={page} pageSequence={pageSequence} requests={requests} asking={asking} before={before} /></Suspense>;
}
