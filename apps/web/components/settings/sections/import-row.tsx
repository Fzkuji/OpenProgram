"use client";

/** One conversation of another agent in Settings → Import, and what the lists there share. */
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useTranslation } from "@/lib/i18n";
import { pushPath } from "@/lib/nav/shallow-nav";

/** `unchecked`: read before, by an agent that gives no time; only an import tells whether it went on. */
type State = "new" | "updated" | "imported" | "empty" | "unchecked";

export interface Candidate {
  /** `claude-code`, `codex`, or an ACP agent's harness id. */
  agent: string;
  agent_label: string;
  source_id: string;
  path: string;
  cwd: string | null;
  title: string;
  updated_at: number;
  state: State;
  session_id: string | null;
}

/** Rows shown per agent before "Show all". */
export const PREVIEW_ROWS = 8;

export const pending = (c: Candidate) => c.state === "new" || c.state === "updated";

function folderName(cwd: string | null): string {
  if (!cwd) return "";
  const parts = cwd.split(/[\\/]/).filter(Boolean);
  return parts[parts.length - 1] ?? "";
}

export function ImportRow({
  row,
  busy,
  when,
  onImport,
}: {
  row: Candidate;
  busy: boolean;
  when: string;
  onImport: () => void;
}) {
  const { text } = useTranslation();
  const folder = folderName(row.cwd);
  return (
    <div className="flex items-center gap-3 py-3">
      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className={"truncate text-fs-base " + (row.state === "empty" ? "text-text-muted" : "text-text-primary")}>
          {row.title || text("Untitled", "未命名")}
        </span>
        <span className="truncate text-fs-xs text-text-muted">
          {[when, folder].filter(Boolean).join(" · ")}
        </span>
      </div>
      {row.state === "updated" ? (
        <Badge variant="secondary">{text("New turns", "有新内容")}</Badge>
      ) : null}
      {row.state === "empty" ? (
        <span className="shrink-0 text-fs-xs text-text-muted">{text("No replies", "没有回复")}</span>
      ) : (
        <>
          {(row.state === "imported" || row.state === "unchecked") && row.session_id ? (
            <Button variant="ghost" onClick={() => pushPath(`/s/${encodeURIComponent(row.session_id!)}`)}>
              {text("Open", "打开")}
            </Button>
          ) : null}
          {row.state === "imported" && row.session_id ? null : (
            <Button variant="elevated" disabled={busy} onClick={onImport}>
              {busy
                ? text("Importing…", "正在导入…")
                : row.state === "updated" || row.state === "unchecked" ? text("Update", "更新") : text("Import", "导入")}
            </Button>
          )}
        </>
      )}
    </div>
  );
}
