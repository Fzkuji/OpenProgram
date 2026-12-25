"use client";
import { lazy, Suspense, useEffect, useState } from "react";
import type { DocumentController } from "@/lib/files/document/document-controller";
import type { DocumentRequests } from "../preview/place-request";
const PdfPreview = lazy(() => import("../preview/pdf-preview"));

/** The owner remounts on editorRevision; autosaved draft bytes retain the editor. */
export function PdfSurface({ bytes, path, controller, readOnly, saveStatus, hideDownload, page, pageSequence, requests, asking, before }: { bytes: Blob; path: string; controller: DocumentController; readOnly: boolean; saveStatus: string; hideDownload?: boolean;
  /** The page to show, asked for again when `pageSequence` changes. */
  page?: number; pageSequence?: number;
  /** What is selected on the pages can be asked to change. */
  requests?: DocumentRequests; asking?: boolean;
  /** The PDF before a change: the lines that differ are marked. */
  before?: Blob }) {
  const [sourceUrl] = useState(() => URL.createObjectURL(bytes));
  useEffect(() => () => URL.revokeObjectURL(sourceUrl), [sourceUrl]);
  return <Suspense fallback={null}><PdfPreview sourceUrl={sourceUrl} path={path} controller={readOnly ? undefined : controller} saveStatus={saveStatus} hideDownload={hideDownload} page={page} pageSequence={pageSequence} requests={requests} asking={asking} before={before} /></Suspense>;
}
