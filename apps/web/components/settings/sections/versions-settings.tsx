"use client";

/**
 * Settings > Versions and Updates. The app's own version and updates come
 * first (ApplicationSection); below them, one list of the versions kept here:
 * releases by their number (1.6.0), and, behind "Show local versions", the
 * ones made here on top of a release (1.6.0.001). Any of them can be switched to. Going back and undoing run in a conversation, so the page
 * only starts them and opens that conversation.
 */
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { settingsSend } from "@/lib/settings/settings-request";
import { openReportProblem } from "@/lib/support/report-problem";
import { openSession } from "@/lib/tabs/navigation/open-session";
import {
  listedVersions,
  savedEditsTitle,
  versionName,
  versionsQuery,
} from "@/lib/settings/versions";
import { SettingsPage, SettingsRow, SettingsSection } from "../settings-ui";
import { ApplicationSection } from "./application-section";

export function VersionsSettings() {
  const { t, text } = useTranslation();
  const client = useQueryClient();
  const versions = useQuery(versionsQuery);
  const [starting, setStarting] = useState(false);
  const [showLocal, setShowLocal] = useState(false);
  const page = versions.data;

  async function start(url: string, body: unknown) {
    setStarting(true);
    const started = await settingsSend<{ session_id: string }>(url, {
      body,
      failure: text("That could not be started.", "没能开始。"),
    });
    setStarting(false);
    void client.invalidateQueries({ queryKey: versionsQuery.queryKey });
    if (started?.session_id) openSession(started.session_id);
  }

  return (
    <SettingsPage
      title={t("settings.tab.versions")}
      description={text(
        "Which OpenProgram runs and its updates. Each change OpenProgram makes to itself is also kept as a version; come here when something stopped working after a change.",
        "正在运行的 OpenProgram 版本和更新。OpenProgram 对自己的每次修改也会保留成一个版本，修改之后有东西不正常了，就来这里。",
      )}
    >
      <ApplicationSection />
      {page && !page.managed ? (
        <SettingsSection>
          <SettingsRow
            label={text("This copy doesn't keep versions", "这个副本不保留版本")}
            description={text(
              "It runs from a fixed App or a source checkout, so there is nothing here to go back to. Installs that update themselves in place keep their versions on this page.",
              "它运行在固定的 App 或源码目录上，所以这里没有可以回去的版本。能原地更新自己的安装才会在这一页列出版本。",
            )}
          />
        </SettingsSection>
      ) : null}
      {page?.managed ? (
        <>
          <SettingsSection
            title={text("Versions on this computer", "这台电脑上的版本")}
            description={text(
              "If something stopped working, switch to an earlier version. Your conversations, settings and files stay as they are.",
              "有东西不正常了，就切换到之前的版本。对话、设置和文件都不受影响。",
            )}
          >
            {listedVersions(page.versions, showLocal).map((version) => (
              <div
                key={version.id}
                data-slot="version-row"
                className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 py-3 min-h-13 sm:grid sm:grid-cols-[6rem_4.5rem_1fr_auto]"
              >
                <span className="font-medium">{versionName(version, text)}</span>
                <span className="flex">
                  {version.current ? <Badge>{text("In use", "正在使用")}</Badge>
                    : version.local ? <Badge variant="secondary">{text("Local", "本地")}</Badge> : null}
                </span>
                <span className="text-fs-base text-text-muted">{dateText(text, version.built_at, "dayTime")}</span>
                {version.current ? <span /> : (
                  <Button
                    variant="elevated"
                    disabled={starting}
                    onClick={() => void start("/api/versions/undo", { version: version.id, how: "go_back" })}
                  >
                    {text("Switch to this version", "切换到这个版本")}
                  </Button>
                )}
              </div>
            ))}
            {page.versions.some((version) => version.local && !version.current) ? (
              <SettingsRow label={text("Show local versions", "显示本地版本")} htmlFor="show-local-versions">
                <Switch id="show-local-versions" checked={showLocal} onCheckedChange={setShowLocal} />
              </SettingsRow>
            ) : null}
          </SettingsSection>

          {page.unapplied.length ? (
            <SettingsSection
              title={text("Edits saved but not in use", "已保存但未生效的改动")}
              description={text(
                "Files changed by hand inside a running version are set aside so the version can start clean. Touch this only if you want those edits back.",
                "在运行中的版本里手动改过的文件会被放到一边，好让版本干净地启动。只有想要回这些改动时才用这里。",
              )}
            >
              {page.unapplied.map((edits) => (
                <SettingsRow
                  key={edits.stamp}
                  label={savedEditsTitle(edits, text)}
                  description={text(
                    "Apply edits asks the Agent to bring them into a new version, tested like any other change.",
                    "“应用改动”会让 Agent 把它们做进一个新版本，和其他修改一样经过测试。",
                  )}
                >
                  <Button
                    variant="elevated"
                    disabled={starting}
                    onClick={() => void start("/api/versions/edits/apply", { stamp: edits.stamp })}
                  >
                    {text("Apply edits", "应用改动")}
                  </Button>
                </SettingsRow>
              ))}
            </SettingsSection>
          ) : null}
        </>
      ) : null}
      <SettingsSection title={text("Help", "帮助")}>
        <SettingsRow
          label={text("Report a problem", "报告问题")}
          description={text(
            "Saves a diagnostic file without keys and opens a filled-in GitHub form. You submit it yourself.",
            "保存一份不含密钥的诊断文件，并打开已填好的 GitHub 表单，由你自己提交。",
          )}
        >
          <Button variant="elevated" onClick={openReportProblem}>{text("Report…", "报告…")}</Button>
        </SettingsRow>
      </SettingsSection>
    </SettingsPage>
  );
}
