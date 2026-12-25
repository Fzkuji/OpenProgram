"use client";

/**
 * Import settings — the setup of other agents first (`ImportSetupSection`),
 * then Claude Code and Codex conversations as sessions, then those the ACP
 * agents keep (`ImportAgentSection`). Lists what
 * /api/sessions/import/candidates finds on this
 * machine, one section per agent, and imports through
 * /api/sessions/import (store/session/external_import on the server).
 * Re-importing is safe server-side, so "Import new" just sends every
 * new or updated transcript.
 */
import { jsonFetch } from "@/lib/net/fetch-client";
import { refreshSettings, revalidateSettings, useSettingsData, useSettingsFailure } from "@/lib/prefs/settings-cache";
import { IMPORT_CANDIDATES_URL } from "@/lib/settings/settings-urls";
import { useQuery } from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { agoText } from "@/lib/i18n/format";
import { harnessQueryKey, listHarnesses } from "@/lib/models/harness-listing";
import { countResults, type ImportResult } from "@/lib/settings/session-import";
import { ReadFailed } from "../read-failed";
import { SettingsPage, SettingsSection } from "../settings-ui";
import { ImportAgentSection } from "./import-agent-section";
import { ImportRow, PREVIEW_ROWS, pending, type Candidate } from "./import-row";
import { ImportSetupSection } from "./import-setup-section";

type Agent = "claude-code" | "codex";

const AGENTS: { id: Agent; label: string }[] = [
  { id: "claude-code", label: "Claude Code" }, // one language: a product's name
  { id: "codex", label: "Codex" }, // one language: a product's name
];

export function ImportSettings() {
  const { t, text } = useTranslation();
  // Kept across visits: a revisit shows the last scan at once and scans again
  // behind it; a scan that fails keeps the last list and is retried quietly.
  const rows = useSettingsData<{ candidates?: Candidate[] }>(IMPORT_CANDIDATES_URL)?.candidates;
  const failure = useSettingsFailure(IMPORT_CANDIDATES_URL);
  const [busy, setBusy] = useState<Set<string>>(new Set());
  const [expanded, setExpanded] = useState<Set<Agent>>(new Set());

  const listed = useQuery({ queryKey: harnessQueryKey(null), queryFn: () => listHarnesses(null), staleTime: 60_000 }).data;

  const load = useCallback(() => refreshSettings(IMPORT_CANDIDATES_URL), []);
  // Conversations change on disk outside OpenProgram: scan on every visit
  // (joining the scan the page's own mount just started, not a second one).
  useEffect(() => { void revalidateSettings(IMPORT_CANDIDATES_URL); }, []);

  /** Imports the transcripts and answers with the sessions it made. */
  async function runImport(paths: string[]): Promise<string[]> {
    if (!paths.length) return [];
    setBusy((b) => new Set([...b, ...paths]));
    try {
      const { results } = await jsonFetch<{ results: ImportResult[] }>("/api/sessions/import", {
        method: "POST",
        body: JSON.stringify({ paths }),
      });
      const { done, failed: errors } = countResults(results);
      if (errors) {
        showToast(text(
          `Imported ${done}. ${errors} couldn't be read.`,
          `已导入 ${done} 个，${errors} 个无法读取。`,
        ), { tone: "warn" });
      } else {
        showToast(done
          ? text(`Imported ${done} conversation${done === 1 ? "" : "s"}`, `已导入 ${done} 个对话`)
          : text("Already up to date", "已是最新"));
      }
      return results.flatMap((r) => (r.status === "created" && r.session_id ? [r.session_id] : []));
    } catch {
      showToast(text("Couldn't import. Try again.", "导入失败，请重试。"), { tone: "error" });
      return [];
    } finally {
      setBusy((b) => new Set([...b].filter((p) => !paths.includes(p))));
      await load();
    }
  }

  const describe = (list: Candidate[]) => {
    if (!list.length) return text("No conversations found on this computer.", "这台电脑上没有找到对话。");
    const imported = list.filter((c) => c.state === "imported" || c.state === "updated").length;
    const updated = list.filter((c) => c.state === "updated").length;
    const parts = [text(`${list.length} conversations`, `${list.length} 个对话`)];
    parts.push(imported ? text(`${imported} imported`, `已导入 ${imported}`) : text("none imported", "尚未导入"));
    if (updated) parts.push(text(`${updated} with new turns`, `${updated} 个有新内容`));
    return parts.join(" · ");
  };

  return (
    <SettingsPage
      title={t("settings.tab.import")}
      description={text(
        "Bring your setup and conversations from other apps into OpenProgram. Importing again adds only what is new.",
        "把其他应用的配置和对话导入 OpenProgram。再次导入只补充新内容。",
      )}
    >
      <ImportSetupSection
        conversations={AGENTS.map(({ id, label }) => ({
          app: id, label, paths: (rows ?? []).filter((c) => c.agent === id && pending(c)).map((c) => c.path),
        }))}
        importConversations={runImport}
        refreshConversations={async () => { await load(); }}
      />
      {!rows ? (failure ? (
        <SettingsSection title={text("Conversations", "对话")}>
          <ReadFailed url={IMPORT_CANDIDATES_URL} reason={failure}>
            {text("Couldn't look for the conversations of Claude Code and Codex.", "无法查找 Claude Code 和 Codex 的对话。")}
          </ReadFailed>
        </SettingsSection>
      ) : <DelayedLoading delayMs={180} rows={4} />) : (
        AGENTS.map(({ id, label }) => {
          const list = rows.filter((c) => c.agent === id);
          const todo = list.filter(pending).map((c) => c.path);
          const showAll = expanded.has(id);
          const shown = showAll ? list : list.slice(0, PREVIEW_ROWS);
          const importingAll = todo.length > 0 && todo.every((p) => busy.has(p));
          return (
            <SettingsSection
              key={id}
              title={text(`${label} conversations`, `${label} 对话`)}
              description={describe(list)}
              action={todo.length ? (
                <Button variant="elevated" disabled={importingAll} onClick={() => void runImport(todo)}>
                  {importingAll
                    ? text("Importing…", "正在导入…")
                    : text(`Import new (${todo.length})`, `导入新对话（${todo.length}）`)}
                </Button>
              ) : list.length ? (
                <span className="text-fs-base text-text-muted">{text("Up to date", "已是最新")}</span>
              ) : null}
            >
              {list.length ? (
                <>
                  {shown.map((c) => (
                    <ImportRow
                      key={c.path}
                      row={c}
                      busy={busy.has(c.path)}
                      when={agoText(text, c.updated_at)}
                      onImport={() => void runImport([c.path])}
                    />
                  ))}
                  {list.length > PREVIEW_ROWS ? (
                    <div className="py-2">
                      <Button
                        variant="ghost"
                        onClick={() => setExpanded((e) => {
                          const next = new Set(e);
                          if (showAll) next.delete(id); else next.add(id);
                          return next;
                        })}
                      >
                        {showAll ? text("Show fewer", "收起") : text(`Show all ${list.length}`, `显示全部 ${list.length} 个`)}
                      </Button>
                    </div>
                  ) : null}
                </>
              ) : (
                <p className="py-4 text-fs-base text-text-muted">
                  {id === "claude-code"
                    ? text("Claude Code keeps conversations in ~/.claude/projects.", "Claude Code 的对话保存在 ~/.claude/projects。")
                    : text("Codex keeps conversations in ~/.codex/sessions.", "Codex 的对话保存在 ~/.codex/sessions。")}
                </p>
              )}
            </SettingsSection>
          );
        })
      )}
      {(listed ?? []).filter((h) => h.signIn && h.installed && h.listsSessions !== false).map((h) => <ImportAgentSection key={h.id} agent={h} />)}
      {rows?.length ? (
        <p className="text-fs-base text-text-muted">
          {text(
            "Each conversation joins the project of the folder it ran in, which is added when it has none; conversations from your home folder go to your default project.",
            "每条对话归入它所在文件夹的项目，文件夹还不是项目时会自动添加；在主目录里的对话放进默认项目。",
          )}
        </p>
      ) : null}
    </SettingsPage>
  );
}
