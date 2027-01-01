"use client";
import { memo } from "react";
import type { FileSectionNavigation } from "@/lib/tabs/panes/file-section-requests";
import { DocumentWindow } from "@/components/files/surfaces/lazy-document-window";

export const FileTabPane = memo(function FileTabPane({ projectId, path, sessionId, readOnly, paneVisible = true, sectionNavigation, previewSessionId, line, lineSequence }: { projectId: string; path: string; sessionId?: string; readOnly?: boolean; paneVisible?: boolean; sectionNavigation?: FileSectionNavigation; previewSessionId?: string; line?: number; lineSequence?: number }) {
  return <DocumentWindow projectId={projectId} path={path} sessionId={sessionId} readOnly={readOnly} paneVisible={paneVisible} sectionNavigation={sectionNavigation} previewSessionId={previewSessionId} line={line} lineSequence={lineSequence} />;
});
