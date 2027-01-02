"use client";

/** The snapshots of project folders on Settings > Backup: how changes of commands are kept, the space per project, and deleting one. */
import { useState } from "react";
import { Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Spinner } from "@/components/ui/spinner";
import { formatBytes } from "@/lib/files/archive";
import { projectLine, type ProjectSnapshotsReply, type SnapshotMode, type SnapshotProject } from "@/lib/files/project-snapshots";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { countText, dateText } from "@/lib/i18n/format";
import { errorDetailText } from "@/lib/net/error-text";
import { jsonFetch } from "@/lib/net/fetch-client";
import { refreshSettings, useSettingsData, useSettingsFailure } from "@/lib/prefs/settings-cache";
import { PROJECT_SNAPSHOTS_URL, SETTINGS_URL } from "@/lib/settings/settings-urls";
import { SettingsDropdown, type DropdownOption } from "./general-section";
import { ReadFailed } from "../read-failed";
import { SettingsRow, SettingsSection } from "../settings-ui";

const sizeText = (bytes: number) => (bytes >= 2 ** 30 ? `${Number((bytes / 2 ** 30).toFixed(1))} GB` : formatBytes(bytes));

export function ProjectSnapshotsSection() {
  const { text } = useTranslation();
  const page = useSettingsData<ProjectSnapshotsReply>(PROJECT_SNAPSHOTS_URL);
  const failure = useSettingsFailure(PROJECT_SNAPSHOTS_URL);
  const [question, setQuestion] = useState<SnapshotProject | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);

  const fail = (what: string, error: unknown) => {
    showToast(`${what}${text(": ", "：")}${error instanceof Error ? error.message : String(error)}`, { tone: "error", duration: 8000 });
  };

  async function choose(mode: SnapshotMode) {
    try {
      const result = await jsonFetch<{ error?: unknown }>(SETTINGS_URL, {
        method: "POST", body: JSON.stringify({ key: "execution.file_snapshots", value: mode }),
      });
      if (result.error) throw new Error(errorDetailText(result.error, "execution.file_snapshots"));
    } catch (error) {
      fail(text("Save failed", "保存失败"), error);
    }
    await refreshSettings(PROJECT_SNAPSHOTS_URL);
  }

  async function remove(project: SnapshotProject) {
    setDeleting(project.id);
    try {
      await jsonFetch(`${PROJECT_SNAPSHOTS_URL}/${encodeURIComponent(project.id)}`, { method: "DELETE" });
      showToast(text("Snapshots deleted", "已删除快照"), { tone: "info" });
    } catch (error) {
      fail(text("Could not delete the snapshots", "未能删除快照"), error);
    }
    await refreshSettings(PROJECT_SNAPSHOTS_URL);
    setDeleting(null);
  }

  const modes: DropdownOption<SnapshotMode>[] = [
    { value: "snapshots", label: text("Snapshots of the project", "项目快照") },
    { value: "scan", label: text("Scan for small files", "扫描小文件") },
    { value: "compare", label: text("Both, and log differences", "两种都做并记录差异") },
  ];
  const limits = page?.limits;
  return (
    <SettingsSection title={text("Project snapshots", "项目快照")}>
      <SettingsRow
        label={text("Record files around commands", "记录命令前后的文件")}
        description={limits ? text(
          `What Rewind restores after a command, a tool or an outside agent changed files. Snapshots keep a copy of projects up to ${countText(text, limits.files)} files and ${sizeText(limits.bytes)} for ${limits.days} days. The scan keeps only files up to 512 KB, 64 for each command.`,
          `命令、工具或外部 Agent 改动文件之后，回退从这里恢复。快照为不超过 ${countText(text, limits.files)} 个文件和 ${sizeText(limits.bytes)} 的项目保存副本，保留 ${limits.days} 天。扫描只保存 512 KB 以内的文件，每条命令最多 64 个。`,
        ) : undefined}
      >
        {page ? (
          <SettingsDropdown
            label={text("Record files around commands", "记录命令前后的文件")}
            value={page.mode}
            options={modes}
            className="w-auto min-w-48 max-w-64"
            onChange={(mode) => void choose(mode)}
          />
        ) : null}
      </SettingsRow>
      {!page && failure ? (
        <ReadFailed url={PROJECT_SNAPSHOTS_URL} reason={failure}>
          {text("The project snapshots could not be read.", "未能读取项目快照。")}
        </ReadFailed>
      ) : !page ? <DelayedLoading loading rows={2} /> : (
        <>
          <SettingsRow
            label={text("Space used", "占用空间")}
            description={text(
              `Above ${sizeText(page.limits.total_bytes)} for all projects the oldest changes are deleted.`,
              `所有项目合计超过 ${sizeText(page.limits.total_bytes)} 时，会删除最早的改动。`,
            )}
          >
            <span className="text-fs-base text-text-muted">{sizeText(page.bytes)}</span>
          </SettingsRow>
          {page.projects.length === 0 ? (
            <p className="py-3 text-fs-base text-text-muted">{text("No snapshots yet.", "还没有快照。")}</p>
          ) : page.projects.map((project) => (
            <SettingsRow
              key={project.id}
              label={<span className="break-all">{project.folder}</span>}
              description={projectLine(project, page.limits, { bytes: sizeText, date: (at) => dateText(text, at, "full") }, text)}
            >
              {project.bytes ? (
                <Button
                  variant="ghost"
                  size="icon-sm"
                  disabled={deleting !== null}
                  aria-label={text(`Delete the snapshots of ${project.folder}`, `删除 ${project.folder} 的快照`)}
                  onClick={() => setQuestion(project)}
                >
                  {deleting === project.id ? <Spinner /> : <Trash2 aria-hidden="true" />}
                </Button>
              ) : null}
            </SettingsRow>
          ))}
        </>
      )}
      {question ? (
        <ConfirmDialog
          title={text("Delete the snapshots of this project?", "删除这个项目的快照？")}
          description={text(
            `${question.folder}, ${sizeText(question.bytes)}. The files of the project stay. Rewind can no longer restore what commands and agents changed or deleted in it until now.`,
            `${question.folder}，${sizeText(question.bytes)}。项目里的文件不受影响，但回退将无法恢复命令和 Agent 到目前为止在其中改动或删除的内容。`,
          )}
          confirmLabel={text("Delete", "删除")}
          destructive
          onCancel={() => setQuestion(null)}
          onConfirm={() => { const project = question; setQuestion(null); void remove(project); }}
        />
      ) : null}
    </SettingsSection>
  );
}
