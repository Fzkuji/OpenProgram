"use client";
import { useState } from "react";
import { applicationRequest, type ApplicationDefinition } from "@/lib/net/applications";
import { useFolderPicker } from "@/components/ui/folder-picker";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { useCurrentProject } from "@/lib/files/files-shared";
import { useTranslation } from "@/lib/i18n";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { useSessionStore } from "@/lib/session-store";
import { SimpleSelect } from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { showToast } from "@/lib/format-utils/toast";
import { projectToOpenOn, type LaunchContext, type LaunchProject } from "@/lib/applications/launch-project";

export function useApplicationLauncher(onOpened?: () => void) {
  const { text } = useTranslation();
  /** A failure is a passing notice, wherever it was opened from: nothing on the page is an error. */
  const failed = (application: ApplicationDefinition, reason: unknown) => {
    const name = application.display_title || application.title;
    const why = reason instanceof Error ? reason.message : String(reason);
    showToast(text(`${name} did not open: ${why}`, `${name} 没有打开：${why}`));
  };
  const project = useCurrentProject();
  const { pickFolder, folderPickerDialog } = useFolderPicker();
  const [choice, setChoice] = useState<{ application: ApplicationDefinition; projects: LaunchProject[]; elsewhere: string } | null>(null);
  const [projectId, setProjectId] = useState("");
  async function launch(application: ApplicationDefinition, selectedProject?: string) {
    try {
      let binding = selectedProject ?? "";
      if (application.scope === "project" && !binding) {
        const context = await applicationRequest<LaunchContext>(`/api/applications/${encodeURIComponent(application.id)}/launch-context`);
        const found = projectToOpenOn(project?.id, context);
        if (!found) {
          setChoice({ application, projects: context.projects, elsewhere: project?.name ?? "" });
          setProjectId(context.bindings[0] ?? "");
          return;
        }
        binding = found;
      }
      // The window belongs to the current chat, or to the one that was
      // current before the New tab page: while it is open, the
      // application's entries are resident for that chat (program-model §5).
      const sessions = useSessionStore.getState();
      const sessionId = sessions.currentSessionId || sessions.lastSessionId || "";
      const opened = await applicationRequest<{ instance_id: string }>(`/api/applications/${encodeURIComponent(application.id)}/open`, "POST", {
        project_id: application.scope === "project" ? binding : "",
        session_id: sessionId,
      });
      setChoice(null);
      useCenterTabs.getState().openApplicationTab(application.id, opened.instance_id, application.display_title || application.title, sessionId);
      onOpened?.();
    } catch (reason) { failed(application, reason); }
  }

  async function chooseFolder() {
    if (!choice) return;
    const application = choice.application;
    try {
      const path = await pickFolder();
      if (!path) return;
      const response = await wsRequest<{ ok: boolean; project?: { id: string }; error?: string }>("create_project", { path, session_id: "" }, "project_created");
      if (!response?.ok || !response.project) throw new Error(response?.error || text("Could not add project", "无法添加项目"));
      await launch(application, response.project.id);
    } catch (reason) { failed(application, reason); }
  }

  const name = choice?.application.display_title || choice?.application.title;
  return { launch, dialog: <>
    {choice ? (
      <Dialog open onOpenChange={(open) => { if (!open) setChoice(null); }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{text(`Choose a project for ${name}`, `选择用 ${name} 打开的项目`)}</DialogTitle>
            <DialogDescription>
              {choice.elsewhere ? text(`This chat's project “${choice.elsewhere}” has no folder on this computer. `, `这个会话的项目“${choice.elsewhere}”在这台电脑上没有文件夹。`) : ""}
              {text("Applications open folders on this computer.", "应用只能打开这台电脑上的文件夹。")}
            </DialogDescription>
          </DialogHeader>
          <SimpleSelect label={text("Project", "项目")} id="application-project" value={projectId} onValueChange={setProjectId} className="w-full max-w-none min-w-0" placeholder={text("Choose a project…", "选择项目…")} options={choice.projects.map(item => ({ value: item.id, label: `${item.name} — ${item.path}` }))} />
          <DialogFooter>
            <Button variant="ghost" onClick={() => void chooseFolder()}>{text("Choose folder…", "选择文件夹…")}</Button>
            <Button disabled={!projectId} onClick={() => void launch(choice.application, projectId)}>{text("Open", "打开")}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    ) : null}
    {folderPickerDialog}
  </> };
}
