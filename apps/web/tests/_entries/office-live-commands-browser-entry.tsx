import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { closeDocumentController } from "../../lib/files/document/document-controller";
import { DocumentWindow } from "../../components/files/surfaces/lazy-document-window";
import { ToastHost } from "../../components/ui/toast-host";
import {
  executeOfficeLiveCommand,
  getLiveOfficeEditor,
  listLiveOfficeEditors,
  type OfficeLiveCommand,
} from "../../lib/documents/office-live-commands";

declare global {
  interface Window {
    __officeLive?: {
      listEditors: () => Array<{ identityKey: string; kind: string; editable: boolean; fileName: string }>;
      runCommand: (
        identityKey: string,
        command: OfficeLiveCommand | { op: string; params?: Record<string, unknown> },
        options?: { save?: boolean; timeoutMs?: number },
      ) => Promise<unknown>;
    };
  }
}

window.__officeLive = {
  listEditors: () =>
    listLiveOfficeEditors().map((h) => ({
      identityKey: h.identityKey,
      kind: h.kind,
      editable: h.isEditable(),
      fileName: h.fileName,
    })),
  runCommand: async (identityKey, command, options) => {
    const handle = getLiveOfficeEditor(identityKey);
    if (!handle) return { ok: false, reason_code: "document_not_open", error: `No editor for ${identityKey}` };
    return executeOfficeLiveCommand(handle, command, options);
  },
};

function Fixture() {
  const [closed, setClosed] = useState(false);
  const path = new URLSearchParams(location.search).get("file") ?? "baseline.docx";
  return (
    <div style={{ height: "100%", display: "flex", flexDirection: "column" }}>
      <button
        onClick={async () => {
          await closeDocumentController({ kind: "project", projectId: "p", path });
          setClosed(true);
        }}
      >
        Close file
      </button>
      {closed ? (
        <span>File closed</span>
      ) : (
        <div style={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
          <DocumentWindow projectId="p" path={path} />
        </div>
      )}
    </div>
  );
}

createRoot(document.getElementById("root")!).render(
  <>
    <Fixture />
    <ToastHost />
  </>,
);
