"use client";

/**
 * Features — the parts of OpenProgram no installer carries, downloaded here
 * when wanted and uninstalled again (/api/features). Rows are grouped by where
 * each is used, in the order of the Settings sidebar. The user's own browsers,
 * in the same report, are listed on Settings > Browser.
 *
 * A download runs on the worker and outlives this page: its state comes back
 * with the list, which is read again each time the worker says it changed.
 */
import { useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { setCachedSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import {
  downloadLabel,
  featureDescription,
  groupedFeatures,
  installedLabel,
  totalLabel,
  type FeaturesReport,
  type OptionalFeature,
} from "@/lib/settings/optional-features";
import { FEATURES_URL } from "@/lib/settings/settings-urls";
import { SettingsPage, SettingsRow, SettingsSection } from "../settings-ui";

export function FeaturesSettings() {
  const { text } = useTranslation();
  // Kept across visits and read as Settings opens: the page shows at once.
  const report = useSettingsData<FeaturesReport>(FEATURES_URL);
  const [message, setMessage] = useState("");
  // The row waiting for the worker's answer: its button is not pressed twice.
  const [waiting, setWaiting] = useState("");

  async function change(row: OptionalFeature, action: "install" | "cancel" | "uninstall") {
    setMessage("");
    setWaiting(row.id);
    try {
      const next = await jsonFetch<FeaturesReport>(
        `${FEATURES_URL}/${encodeURIComponent(row.id)}/${action}`, { method: "POST" });
      setCachedSettings<FeaturesReport>(FEATURES_URL, next);
    } catch (error) {
      setMessage((error as Error).message);
    } finally {
      setWaiting("");
    }
  }

  async function uninstall(row: OptionalFeature) {
    const name = text(row.label, row.label_zh);
    if (!(await confirmAction({
      title: text(`Uninstall "${name}"?`, `卸载“${name}”？`),
      description: text(
        "Its files are deleted from this computer. It can be downloaded again here.",
        "它的文件会从这台电脑上删除，之后可以在这里重新下载。",
      ),
      confirmLabel: text("Uninstall", "卸载"),
      destructive: true,
    }))) return;
    await change(row, "uninstall");
  }

  const total = report ? totalLabel(report.features, text, report.shared_used ?? 0) : "";
  return (
    <SettingsPage
      title={text("Features", "功能")}
      description={text(
        "These do not come with the installer: download them here when you need them, and uninstall them when you don't.",
        "这些功能不随安装包附带，需要时在这里下载，不用了可以卸载。",
      ) + (total ? text(" ", "") + total : "")}
    >
      {report ? groupedFeatures(report).map(({ group, rows }) => (
        <SettingsSection key={group.id} title={text(group.label, group.label_zh)}>
          {rows.map((row) => (
            <SettingsRow key={row.id} label={text(row.label, row.label_zh)} description={featureDescription(row, text)}>
              {row.state === "installed" ? <>
                <Badge variant="success" dot>{installedLabel(row, text)}</Badge>
                <Button variant="elevated" type="button" disabled={waiting === row.id} onClick={() => void uninstall(row)}>
                  {text("Uninstall", "卸载")}
                </Button>
              </> : row.unavailable ? (
                <Badge variant="secondary">{text("Not available", "不可用")}</Badge>
              ) : row.covered && row.state === "not_installed" ? (
                <Badge variant="success" dot>{text(row.detail, row.detail_zh)}</Badge>
              ) : <>
                {row.detail && row.state === "not_installed" ? (
                  <Badge variant="secondary">{text(row.detail, row.detail_zh)}</Badge>
                ) : null}
                <Button
                  variant="elevated"
                  type="button"
                  disabled={row.state === "installing" || waiting === row.id}
                  onClick={() => void change(row, "install")}
                >
                  {downloadLabel(row, text)}
                </Button>
                {row.state === "installing" && row.cancellable ? (
                  <Button variant="elevated" type="button" disabled={waiting === row.id} onClick={() => void change(row, "cancel")}>
                    {text("Cancel", "取消")}
                  </Button>
                ) : null}
              </>}
            </SettingsRow>
          ))}
        </SettingsSection>
      )) : null}

      {message ? <p className="text-fs-xs text-danger-soft">{message}</p> : null}
    </SettingsPage>
  );
}
