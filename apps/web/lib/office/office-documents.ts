/**
 * The ONLYOFFICE window's two jobs outside the editor itself: a new blank
 * document in the current project, and the Office documents already there.
 * A new file is one of the blank templates under /office-templates/,
 * written through the same upload route a dropped file uses, so it never
 * replaces an existing name.
 */
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { fileResponseMatchesOwner } from "@/lib/files/drafts/file-state-shared";
import type { SearchProblem } from "@/lib/files/search-problem";
import { FILE_SEARCH_WAIT_MS } from "@/lib/files/use-project-file-search";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { translateText } from "@/lib/i18n";

export type OfficeKind = "docx" | "xlsx" | "pptx";

const UNTITLED: Record<OfficeKind, [string, string]> = {
  docx: ["Untitled document", "未命名文档"],
  xlsx: ["Untitled spreadsheet", "未命名表格"],
  pptx: ["Untitled presentation", "未命名演示文稿"],
};

/** The n-th name tried for a new document: "Untitled document.docx",
 *  then "Untitled document 2.docx", and so on. */
export function untitledName(kind: OfficeKind, attempt: number): string {
  return `${translateText(...UNTITLED[kind])}${attempt > 1 ? ` ${attempt}` : ""}.${kind}`;
}

/** Writes a blank document at the project root; returns its relative path. */
export async function createOfficeDocument(projectId: string, kind: OfficeKind): Promise<string> {
  const blank = await fetch(`/office-templates/blank.${kind}`);
  if (!blank.ok) throw new Error(`blank ${kind} template is missing (${blank.status})`);
  const body = await blank.blob();
  for (let attempt = 1; attempt <= 50; attempt += 1) {
    const path = untitledName(kind, attempt);
    const query = new URLSearchParams({ project_id: projectId, path });
    try {
      await jsonFetch(`/api/files/upload?${query}`, {
        method: "POST",
        headers: { "Content-Type": "application/octet-stream" },
        body,
      });
      return path;
    } catch (error) {
      if (!(error instanceof HttpError && error.code === "EXISTS")) throw error;
    }
  }
  throw new Error("too many untitled documents; rename some first");
}

const ENDINGS = ".docx .xlsx .pptx .odt .ods .odp .doc .xls .ppt";

interface SearchPage { results?: { path?: string; name: string; type: string }[]; total?: number; error_code?: string | null; error?: string | null }

export interface OfficeDocumentList {
  paths: string[];
  /** How many the project has; `paths` are the last changed of them. */
  total: number;
  /** Why documents may be missing: more files than the search reads (the home-folder default project), a machine out of reach. */
  problem: SearchProblem | null;
}

/** Office documents anywhere in a project (relative paths), the last changed
 *  first, by one search of the kind the Files panel uses. A search that did
 *  not cover the project is reported as such, not as empty. */
export async function listOfficeDocuments(projectId: string): Promise<OfficeDocumentList> {
  const payload = { project_id: projectId, path: "", query: ENDINGS, mode: "suffix", type: "file", sort: "recent", page_size: 100 };
  const page = await wsRequest<SearchPage>("project_file_search", payload, "project_file_search_result",
    data => fileResponseMatchesOwner(data as unknown as Record<string, unknown>, payload), FILE_SEARCH_WAIT_MS).catch(() => null);
  const code = page ? page.error_code : "NO_REPLY";
  const paths = (page?.results ?? []).map(row => row.path ?? row.name);
  return { paths, total: page?.total ?? paths.length, problem: code ? { code, detail: page?.error } : null };
}
