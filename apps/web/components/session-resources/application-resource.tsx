"use client";
import { useMemo, useState } from "react";
import { ApplicationTabPane } from "@/components/center-tabs/pages/application-tab-pane";
import { applicationRows, type ApplicationRow } from "@/components/applications/application-rows";
import { ExportDialog, exportable } from "@/components/applications/export-dialog";
import { useFolderPicker } from "@/components/ui/folder-picker";
import { getApplicationList, refreshApplications, useApplicationList } from "@/lib/net/application-list";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import type { SessionResource } from "@/lib/chat/resources/session-resources";
import { useTranslation } from "@/lib/i18n";
import { Button } from "@/components/ui/button";

export function ApplicationResourceView({
  resource,
  onHide,
  exportableRow,
  onInstall,
}: {
  resource: SessionResource;
  onHide: () => void;
  exportableRow?: ApplicationRow | null;
  onInstall?: (row: ApplicationRow) => void;
}) {
  const { text, locale } = useTranslation();
  const appList = useApplicationList(Boolean(resource.applicationId) && exportableRow === undefined);
  const [localExportRow, setLocalExportRow] = useState<ApplicationRow | null>(null);
  const { pickFolder, folderPickerDialog } = useFolderPicker();

  const listedApps = appList?.applications, builtinApps = appList?.builtin;
  const resolvedRow = useMemo(() => {
    if (exportableRow !== undefined) return exportableRow;
    if (!resource.applicationId) return null;
    const listed = Array.isArray(listedApps) ? listedApps : [];
    const builtin = Array.isArray(builtinApps) ? builtinApps : [];
    const match = applicationRows(listed, builtin, locale === "zh")
      .find(row => row.id === resource.applicationId);
    return match && exportable(match) ? match : null;
  }, [exportableRow, resource.applicationId, listedApps, builtinApps, locale]);

  const showInstall = Boolean(resource.applicationId) && (resolvedRow !== null || (!appList?.loaded && exportableRow === undefined));

  async function handleInstallClick() {
    if (resolvedRow) {
      if (onInstall) onInstall(resolvedRow);
      else setLocalExportRow(resolvedRow);
      return;
    }
    if (!resource.applicationId) return;
    try {
      const listed = await refreshApplications({ fresh: true });
      const builtin = getApplicationList().builtin;
      const match = applicationRows(Array.isArray(listed) ? listed : [], Array.isArray(builtin) ? builtin : [], locale === "zh")
        .find(row => row.id === resource.applicationId);
      if (match && exportable(match)) {
        if (onInstall) onInstall(match);
        else setLocalExportRow(match);
      }
    } catch {
      /* server unreachable */
    }
  }

  if (!resource.applicationInstanceId || !resource.applicationId) return null;
  return <section aria-label={text("Application resource", "应用资源")} className="flex min-h-70 flex-1 flex-col">
    <header className="flex flex-wrap items-center gap-2 p-2">
      <strong className="flex-1" style={{ fontWeight: "var(--right-panel-font-weight, 700)" }}>{resource.title}</strong>
      {showInstall && (
        <Button type="button" variant="elevated" size="sm" onClick={() => void handleInstallClick()}>
          {text("Install as App", "安装为桌面应用")}
        </Button>
      )}
      <Button type="button" variant="elevated" size="sm" onClick={() => useCenterTabs.getState().openApplicationTab(resource.applicationId!, resource.applicationInstanceId!, resource.title)}>{text("Open in tab", "在标签页打开")}</Button>
      <Button type="button" variant="elevated" size="sm" onClick={onHide}>{text("Hide view", "隐藏视图")}</Button>
    </header>
    <div className="min-h-70 flex-1"><ApplicationTabPane instanceId={resource.applicationInstanceId} /></div>
    {!onInstall && <>
      <ExportDialog row={localExportRow} onClose={() => setLocalExportRow(null)} pickFolder={pickFolder} />
      {folderPickerDialog}
    </>}
  </section>;
}
